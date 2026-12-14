"""Preview and fence work in the episode task center."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.application.audit import audit
from app.application.commands import cancel_run, require_episode
from app.application.gateway_accounting import release_cleared_probe
from app.application.generation_imports import ACTIVE_IMPORTS, cancel_imports
from app.application.generation_scheduling import release_cleared_generation
from app.application.generation_state import request_cancel
from app.application.model_gateway import lock_gate
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.generation import ACTIVE_STATUSES
from app.domain.producer_interaction import ProducerCancelCommand
from app.domain.versions import digest
from app.persistence.base import utcnow
from app.persistence.generation import GenerationAttempt, GenerationJob
from app.persistence.generation_candidates import GenerationMediaImport
from app.persistence.models import WorkflowRun

ACTIVE_RUNS = ("RUNNING", "QUEUED", "WAITING_REVIEW")


@dataclass(frozen=True)
class CleanupPreview:
    runs: int
    media: int
    submitted_media_count: int
    token: str


def pending_work(db: Session, episode_id: UUID, project_id: UUID, *, lock: bool = False):
    runs = (
        select(WorkflowRun)
        .where(WorkflowRun.episode_id == episode_id, WorkflowRun.status.in_(ACTIVE_RUNS))
        .order_by(WorkflowRun.id)
    )
    jobs = (
        select(GenerationJob)
        .where(
            GenerationJob.project_id == project_id,
            or_(
                GenerationJob.status.in_(ACTIVE_STATUSES),
                select(GenerationMediaImport.attempt_id)
                .join(GenerationAttempt, GenerationAttempt.id == GenerationMediaImport.attempt_id)
                .where(
                    GenerationAttempt.job_id == GenerationJob.id,
                    GenerationMediaImport.state.in_(ACTIVE_IMPORTS),
                )
                .exists(),
            ),
            GenerationJob.locally_cleared_at.is_(None),
        )
        .order_by(GenerationJob.id)
    )
    if lock:
        runs = runs.with_for_update(key_share=True)
        jobs = jobs.with_for_update(key_share=True)
    workflows = db.scalars(runs).all()
    media = db.scalars(jobs).all()
    submitted = [str(job.id) for job in media if job.attempt_count > 0]
    token = digest(
        {
            "episode": str(episode_id),
            "project": str(project_id),
            "runs": [str(run.id) for run in workflows],
            "media": [str(job.id) for job in media],
            "submitted_media": submitted,
        }
    )
    return CleanupPreview(len(workflows), len(media), len(submitted), token), workflows, media


def clear_tasks(
    db: Session, episode_id: UUID, actor: str, settings: Settings, token: str, cancel_pending: bool
) -> datetime:
    connection = db.connection()
    if connection.dialect.name == "postgresql":
        # A workflow may already hold its run lock while waiting for the project.
        connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
    try:
        return _clear_tasks(db, episode_id, actor, settings, token, cancel_pending)
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"55P03", "40P01"}:
            raise
        raise DomainError("TASK_CLEANUP_BUSY", "任务状态正在更新，请稍后重新清理。", 409) from exc


def _clear_tasks(
    db: Session, episode_id: UUID, actor: str, settings: Settings, token: str, cancel_pending: bool
) -> datetime:
    from app.application.producer_interaction import queue_command

    lock_gate(db)
    episode = require_episode(db, episode_id, actor, write=True)
    cutoff = utcnow()
    preview, runs, jobs = pending_work(db, episode_id, episode.project_id, lock=True)
    if token != preview.token or ((runs or jobs) and not cancel_pending):
        raise DomainError("TASK_LIST_CHANGED", "未完成任务有变化，请重新确认清理范围。", 409)
    # A producer may also stop linked specialists and media in this transaction.
    for run in runs:
        if run.workflow_type == "producer" and run.status == "RUNNING":
            queue_command(
                db,
                settings,
                run.id,
                actor,
                ProducerCancelCommand(action="CANCEL", expected_revision=run.revision),
                f"clear-{token}",
                allow_completed_render=True,
            )
    db.flush()
    for run in runs:
        if run.status in ACTIVE_RUNS:
            cancel_run(db, run, stop_running=True)
    db.flush()
    for job in jobs:
        if job.cancel_requested_at is None and job.status in ACTIVE_STATUSES:
            request_cancel(db, job.id, job.revision, actor)
        job.locally_cleared_at = cutoff
        cancel_imports(db, job.id)
        may_have_submitted = job.attempt_count > 0
        if may_have_submitted:
            release_cleared_generation(db, job, cutoff)
            release_cleared_probe(db, job.id)
        audit(
            db,
            episode.project_id,
            actor,
            "generation.locally_cleared",
            job.id,
            {"status": job.status, "may_have_submitted": may_have_submitted},
        )
    db.flush()
    return cutoff
