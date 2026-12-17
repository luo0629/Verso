"""Project-scoped, reversible media removal with exact restoration receipts."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from sqlalchemy import select

from app.api.dependencies import Actor, Database
from app.api.routes import Limit, Offset
from app.application.audit import audit
from app.application.commands import require_episode, require_project, require_project_write_access
from app.application.dependencies import exact_version, lock_dependency_graph
from app.application.media_trash import require_in_catalogue
from app.application.media_trash_purge import (
    TrashPurgePreview,
    TrashPurgeResult,
    preview_trash_purge,
    purge_project_trash,
)
from app.application.render_results import utc
from app.core.errors import DomainError
from app.persistence.models import (
    AssetVersion,
    GenerationCandidate,
    GenerationJob,
    MediaTrash,
    RenderArtifact,
    RenderManifest,
    Timeline,
    VisualAsset,
)

router = APIRouter(prefix="/api/v1/projects/{project_id}/media-trash", tags=["media-trash"])
DIRECTORIES = {"CHARACTER", "SCENE", "PROP", "STYLE", "MUSIC"}
MEDIA = DIRECTORIES | {
    "IMAGE",
    "SHOT_IMAGE",
    "VIDEO",
    "AUDIO",
    "SUBTITLE",
    "RENDER",
    "SHOT_PREVIEW",
}


def describe(entry: MediaTrash, asset: VisualAsset, version: AssetVersion | None) -> dict:
    return {
        "id": entry.id,
        "name": asset.name,
        "asset_type": asset.asset_type,
        "asset_id": asset.id,
        "version_id": entry.version_id,
        "version_no": version.version_no if version else None,
        "created_at": utc(entry.created_at),
    }


@router.get("")
def list_trash(
    project_id: UUID, db: Database, actor: Actor, limit: Limit = 30, offset: Offset = 0
) -> list[dict]:
    require_project_write_access(db, project_id, actor)
    rows = db.execute(
        select(MediaTrash, VisualAsset, AssetVersion)
        .select_from(MediaTrash)
        .outerjoin(AssetVersion, AssetVersion.id == MediaTrash.version_id)
        .join(
            VisualAsset,
            (VisualAsset.id == MediaTrash.asset_id) | (VisualAsset.id == AssetVersion.asset_id),
        )
        .where(
            MediaTrash.project_id == project_id,
            VisualAsset.project_id == project_id,
            MediaTrash.purged_at.is_(None),
        )
        .order_by(MediaTrash.created_at.desc(), MediaTrash.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [describe(row, asset, version) for row, asset, version in rows]


def check_scope(db: Database, actor: str, asset: VisualAsset, version: AssetVersion | None) -> None:
    if version is None:
        return
    if asset.asset_type == "RENDER":
        episode_id = db.scalar(
            select(Timeline.episode_id)
            .join(RenderManifest, RenderManifest.timeline_id == Timeline.id)
            .join(RenderArtifact, RenderArtifact.manifest_id == RenderManifest.id)
            .where(RenderArtifact.asset_version_id == version.id)
        )
        if episode_id is None:
            raise DomainError("NOT_FOUND", "未找到对应的成片", 404)
    else:
        episode_id = db.scalar(
            select(GenerationJob.episode_id)
            .join(GenerationCandidate, GenerationCandidate.job_id == GenerationJob.id)
            .where(GenerationCandidate.asset_version_id == version.id)
        )
        if episode_id is None and asset.asset_type not in DIRECTORIES:
            source = version.metadata_json.get("episode_id") or asset.metadata_json.get(
                "episode_id"
            )
            if source:
                episode_id = UUID(str(source))
    if episode_id:
        scope = require_episode(
            db, episode_id, actor, write=True, owner=asset.asset_type == "RENDER"
        )
        if scope.project_id != asset.project_id:
            raise DomainError("NOT_FOUND", "素材不属于当前项目", 404)


@router.get("/purge")
def preview_purge(project_id: UUID, db: Database, actor: Actor) -> TrashPurgePreview:
    require_project(db, project_id, actor, write=True)
    return preview_trash_purge(db, project_id)


@router.post("/purge")
def purge(project_id: UUID, request: Request, db: Database, actor: Actor) -> TrashPurgeResult:
    require_project(db, project_id, actor, write=True, owner=True)
    return purge_project_trash(db, request.app.state.settings, project_id, actor)


@router.post("/{kind}/{target_id}")
def move_to_trash(
    project_id: UUID, kind: Literal["asset", "version"], target_id: UUID, db: Database, actor: Actor
) -> dict:
    lock_dependency_graph(db, project_id)
    require_project(db, project_id, actor, write=True)
    version = None
    if kind == "asset":
        asset = db.get(VisualAsset, target_id)
        if asset is None or asset.project_id != project_id or asset.asset_type not in DIRECTORIES:
            raise DomainError("NOT_FOUND", "未找到可删除的素材目录", 404)
        condition = MediaTrash.asset_id == asset.id
    else:
        version, asset = exact_version(db, project_id, target_id)
        if asset.asset_type not in MEDIA:
            raise DomainError("NOT_FOUND", "未找到可删除的媒体版本", 404)
        require_in_catalogue(db, asset.id)
        condition = MediaTrash.version_id == target_id
    check_scope(db, actor, asset, version)
    existing = db.scalar(select(MediaTrash).where(condition, MediaTrash.project_id == project_id))
    if existing:
        return describe(existing, asset, version)
    if asset.status == "LOCKED" or (version and version.status == "LOCKED"):
        raise DomainError("MEDIA_LOCKED", "这项素材已锁定，请先解锁", 409)
    if asset.current_version_id and (not version or asset.current_version_id == version.id):
        raise DomainError("MEDIA_SELECTED", "正在选用这项素材，请先更换选用版本", 409)
    entry = MediaTrash(
        project_id=project_id,
        asset_id=None if version else asset.id,
        version_id=version.id if version else None,
        removed_by=actor,
    )
    db.add(entry)
    db.flush()
    audit(
        db, project_id, actor, "media.trashed", target_id, {"trash_id": str(entry.id), "kind": kind}
    )
    return describe(entry, asset, version)


@router.delete("/{entry_id}", status_code=204)
def restore(project_id: UUID, entry_id: UUID, db: Database, actor: Actor):
    lock_dependency_graph(db, project_id)
    require_project(db, project_id, actor, write=True)
    entry = db.get(MediaTrash, entry_id)
    if not entry or entry.project_id != project_id:
        raise DomainError("NOT_FOUND", "回收站记录已不存在", 404)
    if entry.purged_at is not None:
        raise DomainError("MEDIA_PURGED", "该回收站项目已彻底清理，无法恢复", 409)
    if entry.version_id:
        version, asset = exact_version(db, project_id, entry.version_id)
        require_in_catalogue(db, asset.id)
    else:
        directory = db.get(VisualAsset, entry.asset_id)
        if directory is None or directory.project_id != project_id:
            raise DomainError("NOT_FOUND", "素材目录不存在", 404)
        asset = directory
        version = None
    check_scope(db, actor, asset, version)
    audit(
        db,
        project_id,
        actor,
        "media.restored",
        entry.version_id or asset.id,
        {"trash_id": str(entry.id)},
    )
    db.delete(entry)
