"""Durable, fenced execution of local imports for already generated media."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.application.generation_leases import utc
from app.application.generation_queues import lock_gate
from app.core.errors import DomainError
from app.persistence.audio_tts import AudioTTSRequest
from app.persistence.base import utcnow
from app.persistence.generation import GenerationAttempt, GenerationJob
from app.persistence.generation_candidates import (
    GenerationCandidate,
    GenerationImageImport,
    GenerationMediaImport,
)
from app.persistence.models import DependencyManifest, Project, Shot
from app.persistence.service_bindings import GenerationMediaArtifact

logger = logging.getLogger(__name__)
RETRY_DELAYS = (5, 15, 30)
LEASE = timedelta(seconds=75)
DELIVERY_LEASE = timedelta(seconds=20)
ACTIVE_IMPORTS = ("QUEUED", "VALIDATING", "RETRY_WAIT")


def _release(row: GenerationMediaImport) -> None:
    row.token = row.lease_until = None


def _fail(row: GenerationMediaImport, code: str, *, retryable: bool) -> None:
    row.error_code = code
    if retryable and row.executions <= len(RETRY_DELAYS):
        row.state = "RETRY_WAIT"
        row.ready_at = utcnow() + timedelta(seconds=RETRY_DELAYS[row.executions - 1])
    else:
        row.state = "FAILED"
    _release(row)


def cancel_imports(db: Session, job_id: UUID) -> None:
    db.execute(
        update(GenerationMediaImport)
        .where(
            GenerationMediaImport.attempt_id.in_(
                select(GenerationAttempt.id).where(GenerationAttempt.job_id == job_id)
            ),
            GenerationMediaImport.state.in_(ACTIVE_IMPORTS),
        )
        .values(state="CANCELLED", token=None, lease_until=None)
    )


def import_for_job(db: Session, job: GenerationJob) -> GenerationMediaImport | None:
    return db.scalar(
        select(GenerationMediaImport)
        .join(GenerationAttempt, GenerationAttempt.id == GenerationMediaImport.attempt_id)
        .where(
            GenerationAttempt.job_id == job.id, GenerationAttempt.attempt_no == job.attempt_count
        )
    )


def target_facts(db: Session, job: GenerationJob) -> dict[str, str | int]:
    if job.task_type == "AUDIO":
        line = db.scalar(select(AudioTTSRequest.line_id).where(AudioTTSRequest.job_id == job.id))
        return {"line_id": line} if line else {}
    manifest = db.get(DependencyManifest, job.input_manifest_id)
    context = manifest.snapshot_json.get("context", {}) if manifest else {}
    target = context.get("continuity_review") or context.get("shot_target") or {}
    shot_id = target.get("shot_id")
    if not isinstance(shot_id, str):
        return {}
    try:
        shot = db.get(Shot, UUID(shot_id))
    except ValueError:
        return {}
    return {"shot_id": str(shot.id), "shot_no": shot.shot_no} if shot is not None else {}


def item_label(db: Session, job: GenerationJob) -> str | None:
    if job.target_type == "CHARACTER":
        from app.application.production_versions import find_binding
        from app.domain.versions import SHORT_DRAMA_PORTRAIT_JOB

        origin = find_binding(db, job.project_id, SHORT_DRAMA_PORTRAIT_JOB, job.id)
        if origin:
            return f"{origin.snapshot_json['character']} 定妆图"
    facts = target_facts(db, job)
    if line := facts.get("line_id"):
        return f"台词 {line}"
    if shot := facts.get("shot_no"):
        return f"镜头 {shot}"
    return None


def publish_import(factory: sessionmaker[Session], publish: Callable[[UUID, UUID], None]) -> None:
    with factory.begin() as db:
        lock_gate(db)
        busy = db.scalar(
            select(GenerationMediaImport)
            .where(GenerationMediaImport.token.is_not(None))
            .with_for_update()
            .limit(1)
        )
        now = utcnow()
        if busy is not None:
            assert busy.lease_until is not None
            if utc(busy.lease_until) > now:
                return
            if busy.state == "VALIDATING":
                _fail(busy, "MEDIA_IMPORT_INTERRUPTED", retryable=True)
            else:
                _release(busy)
            db.flush()
        row = db.scalar(
            select(GenerationMediaImport)
            .join(GenerationAttempt, GenerationAttempt.id == GenerationMediaImport.attempt_id)
            .join(GenerationJob, GenerationJob.id == GenerationAttempt.job_id)
            .join(Project, Project.id == GenerationJob.project_id)
            .where(
                GenerationMediaImport.state.in_(("QUEUED", "RETRY_WAIT")),
                GenerationMediaImport.ready_at <= now,
                GenerationJob.locally_cleared_at.is_(None),
                GenerationJob.cancel_requested_at.is_(None),
                Project.deleted_at.is_(None),
                Project.archived.is_(False),
            )
            .order_by(GenerationMediaImport.ready_at, GenerationMediaImport.attempt_id)
            .limit(1)
            .with_for_update(of=GenerationMediaImport)
        )
        if row is None:
            return
        attempt_id, token = row.attempt_id, uuid4()
        row.state, row.token, row.lease_until = "QUEUED", token, utcnow() + DELIVERY_LEASE
    try:
        publish(attempt_id, token)
    except Exception:
        with factory.begin() as db:
            row = db.get(GenerationMediaImport, attempt_id, with_for_update=True)
            if row is not None and row.state == "QUEUED" and row.token == token:
                _release(row)
        logger.exception("generation.media_import_publish_failed attempt_id=%s", attempt_id)


@dataclass
class ImportExecution:
    factory: sessionmaker[Session]
    attempt_id: UUID
    token: UUID
    facts: dict[str, str | int | float | None]
    next_check: float = 0
    stopped: bool = False

    def cancelled(self) -> bool:
        # The isolated parser polls this callback. Keep database traffic independent
        # of its subprocess poll interval.
        now = monotonic()
        if not self.stopped and now >= self.next_check:
            self.next_check = now + 1
            with self.factory.begin() as db:
                matched = db.execute(
                    update(GenerationMediaImport)
                    .where(
                        GenerationMediaImport.attempt_id == self.attempt_id,
                        GenerationMediaImport.token == self.token,
                        GenerationMediaImport.state == "VALIDATING",
                        GenerationMediaImport.lease_until > utcnow(),
                    )
                    .values(lease_until=utcnow() + LEASE)
                    .returning(GenerationMediaImport.attempt_id)
                ).scalar_one_or_none()
                self.stopped = matched is None
        return self.stopped

    def owns(self, db: Session) -> bool:
        row = db.get(GenerationMediaImport, self.attempt_id, with_for_update=True)
        return bool(
            row is not None
            and row.token == self.token
            and row.lease_until is not None
            and utc(row.lease_until) > utcnow()
        )

    @contextmanager
    def measure(self, step: str) -> Iterator[None]:
        started = monotonic()
        self.facts["step"] = step
        try:
            yield
        finally:
            self.facts[f"{step}_ms"] = round((monotonic() - started) * 1000)


def _recorded_outcome(db: Session, attempt_id: UUID, media_kind: str) -> tuple[str | None, bool]:
    attempt = db.get(GenerationAttempt, attempt_id)
    assert attempt is not None
    if media_kind == "IMAGE":
        expected = db.scalar(
            select(GenerationImageImport.output_count).where(
                GenerationImageImport.attempt_id == attempt_id
            )
        )
        count = db.scalar(
            select(func.count(GenerationCandidate.id)).where(
                GenerationCandidate.attempt_id == attempt_id,
                GenerationCandidate.source == "GENERATED",
            )
        )
        if expected is None or count != expected:
            return "MEDIA_OUTPUT_UNAVAILABLE", True
    else:
        artifact = db.scalar(
            select(GenerationMediaArtifact).where(
                GenerationMediaArtifact.attempt_id == attempt_id,
                GenerationMediaArtifact.ordinal == 0,
            )
        )
        if artifact is None:
            return "MEDIA_OUTPUT_UNAVAILABLE", True
        if artifact.error_code is not None:
            return artifact.error_code, False
        if media_kind != "VIDEO" or not attempt.input_snapshot_json.get("context", {}).get(
            "continuity_review"
        ):
            return None, False
        candidate = db.scalar(
            select(GenerationCandidate).where(
                GenerationCandidate.attempt_id == attempt_id,
                GenerationCandidate.ordinal == artifact.ordinal,
            )
        )
        return (candidate.error_code, False) if candidate else ("MEDIA_OUTPUT_UNAVAILABLE", True)
    error = db.scalar(
        select(GenerationCandidate.error_code)
        .where(
            GenerationCandidate.attempt_id == attempt_id,
            GenerationCandidate.ordinal.is_not(None),
            GenerationCandidate.error_code.is_not(None),
        )
        .order_by(GenerationCandidate.ordinal)
        .limit(1)
    )
    return error, False


def run_import(
    factory: sessionmaker[Session],
    attempt_id: UUID,
    token: UUID,
    execute: Callable[[ImportExecution], int],
) -> int:
    with factory.begin() as db:
        lock_gate(db)
        row = db.get(GenerationMediaImport, attempt_id, with_for_update=True)
        now = utcnow()
        if (
            row is None
            or row.state != "QUEUED"
            or row.token != token
            or row.lease_until is None
            or utc(row.lease_until) <= now
        ):
            return 0
        attempt = db.get(GenerationAttempt, attempt_id)
        assert attempt is not None
        job = db.get(GenerationJob, attempt.job_id)
        if job is None or job.locally_cleared_at is not None or job.cancel_requested_at is not None:
            row.state = "CANCELLED"
            _release(row)
            return 0
        row.executions += 1
        row.state = "VALIDATING"
        row.lease_until = now + LEASE
        media_kind = job.task_type
        facts: dict[str, str | int | float | None] = {
            "job_id": str(job.id),
            "attempt_id": str(attempt.id),
            "project_id": str(job.project_id),
            "episode_id": str(job.episode_id) if job.episode_id else None,
            "media_kind": media_kind,
            "model": attempt.model,
            "generated": 1,
            "retry_count": row.executions - 1,
            "queue_ms": max(0, round((now - utc(row.ready_at)).total_seconds() * 1000)),
            **target_facts(db, job),
        }
    execution = ImportExecution(factory, attempt_id, token, facts)
    count, error, retryable = 0, None, False
    try:
        if not execution.cancelled():
            count = execute(execution)
    except DomainError as exc:
        error, retryable = exc.code, exc.status_code >= 500
        if error in {"STORAGE_UNAVAILABLE", "ASSET_STORAGE_UNAVAILABLE"}:
            error = "MEDIA_STORAGE_FAILED"
    except (TimeoutError, ConnectionError, OSError):
        step = execution.facts.get("step")
        error = {
            "download": "MEDIA_DOWNLOAD_FAILED",
            "validation": "MEDIA_VALIDATION_UNAVAILABLE",
        }.get(str(step), "MEDIA_STORAGE_FAILED")
        retryable = True
    with factory.begin() as db:
        if not execution.owns(db):
            return count
        row = db.get(GenerationMediaImport, attempt_id)
        assert row is not None
        if error is None:
            error, retryable = _recorded_outcome(db, attempt_id, media_kind)
        if error == "MEDIA_IMPORT_CANCELLED":
            row.state = "CANCELLED"
            _release(row)
        elif error:
            _fail(row, error, retryable=retryable)
        else:
            row.state, row.error_code = "SUCCEEDED", None
            _release(row)
        facts.update(state=row.state, error_code=row.error_code)
    logger.info("generation.media_import %s", facts)
    return count
