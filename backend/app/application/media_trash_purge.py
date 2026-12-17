"""Reclaim private blobs without removing catalogue tombstones or file receipts."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.application.audit import audit
from app.application.dependencies import lock_dependency_graph
from app.application.media_trash import visible_version
from app.application.render_inputs import file_storage
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.generation import ACTIVE_STATUSES
from app.persistence.base import utcnow
from app.persistence.models import (
    AssetVersion,
    Episode,
    GenerationJob,
    MediaTrash,
    Project,
    RenderArtifact,
    RenderExecution,
    RenderManifest,
    StoredFile,
    Timeline,
    TimelineClip,
    VisualAsset,
    WorkflowRun,
)

TRASH_RETENTION = timedelta(days=7)


class TrashPurgePreview(BaseModel):
    entry_count: int
    file_count: int
    reclaimable_bytes: int
    retained_file_count: int


class TrashPurgeResult(BaseModel):
    purged_entries: int
    purged_files: int
    reclaimed_bytes: int
    retained_files: int


def has_active_project_work(db: Session, project_id: UUID) -> bool:
    active = ("QUEUED", "RUNNING")
    workflow = (
        select(WorkflowRun.id)
        .join(Episode, Episode.id == WorkflowRun.episode_id)
        .where(Episode.project_id == project_id, WorkflowRun.status.in_(active))
    )
    render = select(RenderExecution.id).where(
        RenderExecution.project_id == project_id, RenderExecution.status.in_(active)
    )
    generation = select(GenerationJob.id).where(
        GenerationJob.project_id == project_id,
        GenerationJob.status.in_(ACTIVE_STATUSES),
        GenerationJob.locally_cleared_at.is_(None),
    )
    return bool(db.scalar(select(or_(workflow.exists(), render.exists(), generation.exists()))))


def protected_version_ids(db: Session, project_id: UUID) -> set[UUID]:
    locked = (
        select(AssetVersion.id)
        .join(VisualAsset, VisualAsset.id == AssetVersion.asset_id)
        .where(
            VisualAsset.project_id == project_id,
            or_(VisualAsset.status == "LOCKED", AssetVersion.status == "LOCKED"),
        )
    )
    protected = set(db.scalars(locked))
    clips = (
        select(TimelineClip.source_asset_version_id, TimelineClip.audio_version_id)
        .join(Timeline, Timeline.id == TimelineClip.timeline_id)
        .join(Episode, Episode.id == Timeline.episode_id)
        .where(Episode.project_id == project_id)
    )
    for source, audio in db.execute(clips):
        protected.add(source)
        if audio is not None:
            protected.add(audio)
    # Manual deliveries may have only a file receipt, not their own version.
    renders = (
        select(RenderArtifact.asset_version_id, StoredFile.asset_version_id)
        .join(RenderManifest, RenderManifest.id == RenderArtifact.manifest_id)
        .join(StoredFile, StoredFile.id == RenderArtifact.file_id)
        .where(
            RenderManifest.project_id == project_id,
            visible_version(RenderArtifact.asset_version_id),
        )
    )
    for version, file_version in db.execute(renders):
        protected.update(item for item in (version, file_version) if item is not None)
    return protected


def shared_live_object_keys(
    db: Session, project_id: UUID, candidate_file_ids: set[UUID]
) -> set[str]:
    if not candidate_file_ids:
        return set()
    keys = select(StoredFile.object_key).where(
        StoredFile.project_id == project_id, StoredFile.id.in_(candidate_file_ids)
    )
    # A live reference in another project also prevents physical deletion.
    return set(
        db.scalars(
            select(StoredFile.object_key).where(
                StoredFile.object_key.in_(keys),
                StoredFile.id.not_in(candidate_file_ids),
                StoredFile.purged_at.is_(None),
            )
        )
    )


@dataclass
class _PurgePlan:
    entries: list[MediaTrash]
    files: list[StoredFile]
    retained: int


def _plan(db: Session, project_id: UUID, older_than: timedelta | None) -> _PurgePlan:
    query = select(MediaTrash).where(
        MediaTrash.project_id == project_id, MediaTrash.purged_at.is_(None)
    )
    if older_than is not None:
        query = query.where(MediaTrash.created_at <= utcnow() - older_than)
    entries = list(db.scalars(query))
    if not entries:
        return _PurgePlan([], [], 0)
    # An individually trashed version can also be covered by its directory.
    versions = select(AssetVersion.id).where(
        or_(
            AssetVersion.id.in_([e.version_id for e in entries if e.version_id]),
            AssetVersion.asset_id.in_([e.asset_id for e in entries if e.asset_id]),
        )
    )
    files = list(
        db.scalars(
            select(StoredFile).where(
                StoredFile.project_id == project_id,
                StoredFile.asset_version_id.in_(versions),
                StoredFile.purged_at.is_(None),
            )
        )
    )
    protected = protected_version_ids(db, project_id)
    candidates = [file for file in files if file.asset_version_id not in protected]
    shared = shared_live_object_keys(db, project_id, {file.id for file in candidates})
    eligible = [file for file in candidates if file.object_key not in shared]
    return _PurgePlan(entries, eligible, len(files) - len(eligible))


def preview_trash_purge(
    db: Session, project_id: UUID, *, older_than: timedelta | None = None
) -> TrashPurgePreview:
    plan = _plan(db, project_id, older_than)
    return TrashPurgePreview(
        entry_count=len(plan.entries),
        file_count=len(plan.files),
        reclaimable_bytes=sum(file.byte_size for file in plan.files),
        retained_file_count=plan.retained,
    )


def purge_project_trash(
    db: Session,
    settings: Settings,
    project_id: UUID,
    actor: str,
    *,
    older_than: timedelta | None = None,
) -> TrashPurgeResult:
    lock_dependency_graph(db, project_id)
    if has_active_project_work(db, project_id):
        raise DomainError(
            "MEDIA_PURGE_BUSY",
            "项目有正在执行的任务，请等待完成或清理历史任务后再彻底清空回收站",
            409,
        )
    plan = _plan(db, project_id, older_than)
    now = utcnow()
    for file in plan.files:
        file_storage(settings, file).purge(file.object_key)
        file.purged_at = now
    for entry in plan.entries:
        entry.purged_at = now
    result = TrashPurgeResult(
        purged_entries=len(plan.entries),
        purged_files=len(plan.files),
        reclaimed_bytes=sum(file.byte_size for file in plan.files),
        retained_files=plan.retained,
    )
    if plan.entries:
        audit(db, project_id, actor, "media_trash.purged", project_id, result.model_dump())
    return result


def purge_expired_trash(
    factory: sessionmaker[Session], settings: Settings, *, older_than: timedelta = TRASH_RETENTION
) -> int:
    with factory() as db:
        projects = db.scalars(
            select(MediaTrash.project_id)
            .join(Project, Project.id == MediaTrash.project_id)
            .where(
                Project.archived.is_(False),
                Project.deleted_at.is_(None),
                MediaTrash.purged_at.is_(None),
                MediaTrash.created_at <= utcnow() - older_than,
            )
            .distinct()
        ).all()
    total = 0
    for project_id in projects:
        try:
            with factory.begin() as db:
                result = purge_project_trash(
                    db, settings, project_id, "system:media-trash-retention", older_than=older_than
                )
            total += result.purged_files
        except DomainError as exc:
            if exc.code not in {
                "MEDIA_PURGE_BUSY",
                "PROJECT_ARCHIVED",
                "NOT_FOUND",
                "STORAGE_UNAVAILABLE",
            }:
                raise
    return total
