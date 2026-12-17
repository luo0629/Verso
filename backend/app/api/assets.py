"""Project visual asset directory; media versions and selection are independent."""

from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.api.collaboration import audit
from app.api.dependencies import Actor, Database
from app.api.routes import Limit, Offset
from app.api.schemas import Input, Resource
from app.application.asset_mutations import change_asset as change_asset
from app.application.asset_profiles import (
    validate_character_profile,
    validate_prop_profile,
    validate_scene_profile,
)
from app.application.commands import require_project
from app.application.content_dependencies import register_content
from app.application.dependencies import lock_dependency_graph
from app.application.media_trash import require_in_catalogue, visible_asset, visible_version
from app.core.errors import DomainError
from app.domain.asset_metadata import AssetMetadata, AssetOrigin
from app.domain.asset_profiles import CharacterProfile, PropProfile, SceneProfile
from app.domain.audio_production import AudioAssetMetadata
from app.domain.subtitles import LegacySubtitleAssetMetadata, SubtitleAssetMetadata
from app.persistence.models import (
    AssetVersion,
    Episode,
    MediaTrash,
    Storyboard,
    VisualAsset,
    WorkflowRun,
)

router = APIRouter(prefix="/api/v1", tags=["visual-assets"])
DirectoryType = Literal["CHARACTER", "SCENE", "PROP", "STYLE"]
AssetType = Literal[DirectoryType, "MUSIC"]
DIRECTORY_TYPES: tuple[DirectoryType, ...] = ("CHARACTER", "SCENE", "PROP", "STYLE")
ClearableAssetType = Literal[DirectoryType, "SHOT_IMAGE", "IMAGE", "VIDEO", "AUDIO", "SUBTITLE"]
BulkClearType = Literal[ClearableAssetType, "STORYBOARD"]
CLEARABLE_ASSET_TYPES: tuple[ClearableAssetType, ...] = (
    *DIRECTORY_TYPES,
    "SHOT_IMAGE",
    "IMAGE",
    "VIDEO",
    "AUDIO",
    "SUBTITLE",
)


class AssetCreate(Input):
    asset_type: AssetType
    name: str = Field(min_length=1, max_length=160)
    metadata: AssetMetadata = Field(default_factory=AssetMetadata)
    creation_source: AssetOrigin = Field(default_factory=AssetOrigin)


class AssetMetadataUpdate(Input):
    metadata: AssetMetadata
    expected_revision: int = Field(strict=True, ge=0)


class CharacterProfileUpdate(Input):
    profile: CharacterProfile
    expected_revision: int = Field(strict=True, ge=0)


class SceneProfileUpdate(Input):
    profile: SceneProfile
    expected_revision: int = Field(strict=True, ge=0)


class PropProfileUpdate(Input):
    profile: PropProfile
    expected_revision: int = Field(strict=True, ge=0)


class ReferenceImageRead(Resource):
    asset_id: UUID
    asset_name: str
    asset_type: str
    version_no: int
    status: str
    stale: bool


class AssetRename(Input):
    name: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(strict=True, ge=0)


class AssetArchive(Input):
    archived: bool = Field(strict=True)
    expected_revision: int = Field(strict=True, ge=0)


class AssetBulkArchivePreview(BaseModel):
    archivable_count: int
    locked_count: int
    by_type: dict[BulkClearType, int]


class AssetBulkArchiveResult(BaseModel):
    archived_count: int
    locked_count: int


class AssetRead(Resource):
    project_id: UUID
    asset_type: AssetType | Literal["IMAGE", "SHOT_IMAGE", "AUDIO", "SUBTITLE", "VIDEO"]
    name: str
    status: str
    current_version_id: UUID | None
    lock_version: int
    revision: int
    metadata: (
        AssetMetadata | AudioAssetMetadata | SubtitleAssetMetadata | LegacySubtitleAssetMetadata
    ) = Field(validation_alias="metadata_json")
    creation_source: AssetOrigin | None
    created_by: str | None
    character_profile: CharacterProfile | None
    scene_profile: SceneProfile | None
    prop_profile: PropProfile | None


def validate_scope(db: Session, project_id: UUID, metadata: AssetMetadata) -> None:
    for episode_id in metadata.usage_scope.episode_ids:
        episode = db.get(Episode, episode_id)
        if episode is None or episode.project_id != project_id:
            raise DomainError("INVALID_ASSET_SCOPE", "使用范围只能包含本项目剧集", 422)


def find_asset(
    db: Session,
    project_id: UUID,
    asset_id: UUID,
    *,
    include_media: bool = False,
    include_audio: bool = False,
    include_subtitle: bool = False,
    include_music: bool = False,
    include_video: bool = False,
) -> VisualAsset:
    row = db.get(VisualAsset, asset_id, populate_existing=True)
    kinds = (*DIRECTORY_TYPES, "IMAGE", "SHOT_IMAGE") if include_media else DIRECTORY_TYPES
    if include_audio:
        kinds = (*kinds, "AUDIO")
    if include_subtitle:
        kinds = (*kinds, "SUBTITLE")
    if include_music:
        kinds = (*kinds, "MUSIC")
    if include_video:
        kinds = (*kinds, "VIDEO")
    if row is None or row.project_id != project_id or row.asset_type not in kinds:
        raise DomainError("NOT_FOUND", "视觉资产不存在", 404)
    return row


@router.get("/projects/{project_id}/assets")
def list_assets(
    project_id: UUID,
    db: Database,
    actor: Actor,
    limit: Limit = 20,
    offset: Offset = 0,
    asset_type: AssetType | None = None,
) -> list[AssetRead]:
    require_project(db, project_id, actor)
    kinds = (asset_type,) if asset_type is not None else DIRECTORY_TYPES
    rows = db.scalars(
        select(VisualAsset)
        .where(
            VisualAsset.project_id == project_id,
            VisualAsset.asset_type.in_(kinds),
            visible_asset(VisualAsset.id),
        )
        .order_by(VisualAsset.created_at, VisualAsset.id)
        .limit(limit)
        .offset(offset)
    )
    return [AssetRead.model_validate(row) for row in rows]


def _clearable_assets(project_id: UUID) -> Select[tuple[VisualAsset, bool]]:
    locked = (VisualAsset.status == "LOCKED") | select(AssetVersion.id).where(
        AssetVersion.asset_id == VisualAsset.id, AssetVersion.status == "LOCKED"
    ).exists()
    return select(VisualAsset, locked.label("locked")).where(
        VisualAsset.project_id == project_id,
        VisualAsset.asset_type.in_(CLEARABLE_ASSET_TYPES),
        visible_asset(VisualAsset.id),
    )


def _superseded_storyboards(db: Session, project_id: UUID) -> tuple[list[Storyboard], int]:
    from app.application.short_drama import progress_for

    episodes: dict[UUID, list[Storyboard]] = {}
    for board in db.scalars(
        select(Storyboard)
        .join(Episode, Episode.id == Storyboard.episode_id)
        .where(Episode.project_id == project_id, visible_version(Storyboard.id))
        .order_by(Storyboard.episode_id, Storyboard.version_no, Storyboard.id)
    ):
        episodes.setdefault(board.episode_id, []).append(board)

    superseded: list[Storyboard] = []
    for boards in episodes.values():
        if len(boards) > 1:
            # Match canvasHistoricalIds: an approved board outranks a newer draft.
            latest = max(boards, key=lambda b: (b.status == "APPROVED", b.version_no))
            superseded.extend(board for board in boards if board.id != latest.id)
    if not superseded:
        return [], 0

    active_run_ids: set[UUID] = set()
    active_board_ids: set[UUID] = set()
    for run in db.scalars(
        select(WorkflowRun)
        .join(Episode, Episode.id == WorkflowRun.episode_id)
        .where(
            Episode.project_id == project_id,
            WorkflowRun.status.in_(("QUEUED", "RUNNING", "WAITING_REVIEW")),
        )
    ):
        active_run_ids.add(run.id)
        review = run.pending_review
        references = []
        if isinstance(review, dict) and review.get("resource_type") == "storyboard":
            references.append(review.get("version_id"))
        if run.workflow_type == "producer":
            references.append(progress_for(db, run).get("storyboard_id"))
        for reference in references:
            if reference:
                try:
                    active_board_ids.add(UUID(str(reference)))
                except ValueError:
                    continue

    locked_version_ids = set(
        db.scalars(
            select(AssetVersion.id).where(
                AssetVersion.id.in_([board.id for board in superseded]),
                AssetVersion.status == "LOCKED",
            )
        )
    )
    clearable = []
    locked_count = 0
    for board in superseded:
        if board.status == "LOCKED" or board.id in locked_version_ids:
            locked_count += 1
        elif board.id not in active_board_ids and board.run_id not in active_run_ids:
            clearable.append(board)
    return clearable, locked_count


@router.get("/projects/{project_id}/assets/archive-all")
def preview_bulk_archive(project_id: UUID, db: Database, actor: Actor) -> AssetBulkArchivePreview:
    require_project(db, project_id, actor)
    candidates = _clearable_assets(project_id).subquery()
    query = select(candidates.c.asset_type, candidates.c.locked)
    superseded_boards, locked_count = _superseded_storyboards(db, project_id)
    by_type: dict[BulkClearType, int] = {kind: 0 for kind in CLEARABLE_ASSET_TYPES}
    by_type["STORYBOARD"] = len(superseded_boards)
    for kind, locked in db.execute(query):
        if locked:
            locked_count += 1
        else:
            by_type[cast(ClearableAssetType, kind)] += 1
    return AssetBulkArchivePreview(
        archivable_count=sum(by_type.values()), locked_count=locked_count, by_type=by_type
    )


@router.post("/projects/{project_id}/assets/archive-all")
def bulk_archive_assets(project_id: UUID, db: Database, actor: Actor) -> AssetBulkArchiveResult:
    require_project(db, project_id, actor, write=True)
    lock_dependency_graph(db, project_id)
    rows = db.execute(_clearable_assets(project_id).order_by(VisualAsset.id)).all()
    archivable = [row for row, locked in rows if not locked]
    superseded_boards, locked_boards = _superseded_storyboards(db, project_id)
    result = AssetBulkArchiveResult(
        archived_count=len(archivable) + len(superseded_boards),
        locked_count=len(rows) - len(archivable) + locked_boards,
    )
    for row in archivable:
        if row.asset_type in DIRECTORY_TYPES and row.status != "ARCHIVED":
            change_asset(db, row, row.revision, status="ARCHIVED", archived_from_status=row.status)
            audit(
                db,
                project_id,
                actor,
                "asset.archived",
                row.id,
                {"revision": row.revision, "bulk": True},
            )
        db.add(
            MediaTrash(project_id=project_id, asset_id=row.id, version_id=None, removed_by=actor)
        )
        audit(db, project_id, actor, "media.trashed", row.id, {"kind": "asset", "bulk": True})
    # The shared storyboard asset also contains the episode's current board.
    for board in superseded_boards:
        if db.get(AssetVersion, board.id) is None:
            register_content(db, board, actor)
        db.add(
            MediaTrash(project_id=project_id, asset_id=None, version_id=board.id, removed_by=actor)
        )
        audit(db, project_id, actor, "media.trashed", board.id, {"kind": "version", "bulk": True})
    if archivable or superseded_boards:
        audit(db, project_id, actor, "asset.bulk_archived", project_id, result.model_dump())
    return result


@router.get("/projects/{project_id}/assets/{asset_id}")
def get_asset(project_id: UUID, asset_id: UUID, db: Database, actor: Actor) -> AssetRead:
    require_project(db, project_id, actor)
    return AssetRead.model_validate(
        find_asset(
            db,
            project_id,
            asset_id,
            include_media=True,
            include_audio=True,
            include_subtitle=True,
            include_music=True,
            include_video=True,
        )
    )


@router.get("/projects/{project_id}/reference-images")
def list_reference_images(
    project_id: UUID, db: Database, actor: Actor, limit: Limit = 20, offset: Offset = 0
) -> list[ReferenceImageRead]:
    require_project(db, project_id, actor)
    rows = db.execute(
        select(AssetVersion, VisualAsset)
        .join(VisualAsset, AssetVersion.asset_id == VisualAsset.id)
        .where(
            visible_version(AssetVersion.id),
            VisualAsset.project_id == project_id,
            VisualAsset.asset_type.in_(
                ("CHARACTER", "SCENE", "PROP", "STYLE", "IMAGE", "SHOT_IMAGE")
            ),
        )
        .order_by(AssetVersion.created_at, AssetVersion.id)
        .limit(limit)
        .offset(offset)
    )
    return [
        ReferenceImageRead(
            id=v.id,
            created_at=v.created_at,
            updated_at=v.updated_at,
            asset_id=a.id,
            asset_name=a.name,
            asset_type=a.asset_type,
            version_no=v.version_no,
            status=v.status,
            stale=v.stale,
        )
        for v, a in rows
    ]


@router.put("/projects/{project_id}/assets/{asset_id}/character-profile")
def update_character_profile(
    project_id: UUID, asset_id: UUID, payload: CharacterProfileUpdate, db: Database, actor: Actor
) -> AssetRead:
    require_project(db, project_id, actor, write=True)
    row = find_asset(db, project_id, asset_id, include_music=True)
    require_in_catalogue(db, row.id)
    if row.asset_type != "CHARACTER":
        raise DomainError("INVALID_ASSET_TYPE", "只有角色资产可以维护角色特征", 422)
    if row.status in {"ARCHIVED", "LOCKED"}:
        raise DomainError("ASSET_READ_ONLY", "已归档或锁定的资产不可编辑", 409)
    validate_character_profile(db, project_id, row, payload.profile)
    change_asset(
        db,
        row,
        payload.expected_revision,
        character_profile=payload.profile.model_dump(mode="json"),
    )
    audit(
        db, project_id, actor, "asset.character_profile_updated", row.id, {"revision": row.revision}
    )
    return AssetRead.model_validate(row)


def editable_profile_asset(db: Session, project_id: UUID, asset_id: UUID, kind: str) -> VisualAsset:
    row = find_asset(db, project_id, asset_id, include_music=True)
    require_in_catalogue(db, row.id)
    if row.asset_type != kind:
        raise DomainError("INVALID_ASSET_TYPE", "资产类型与设定类型不匹配", 422)
    if row.status in {"ARCHIVED", "LOCKED"}:
        raise DomainError("ASSET_READ_ONLY", "已归档或锁定的资产不可编辑", 409)
    return row


@router.put("/projects/{project_id}/assets/{asset_id}/scene-profile")
def update_scene_profile(
    project_id: UUID, asset_id: UUID, payload: SceneProfileUpdate, db: Database, actor: Actor
) -> AssetRead:
    require_project(db, project_id, actor, write=True)
    row = editable_profile_asset(db, project_id, asset_id, "SCENE")
    validate_scene_profile(db, project_id, row, payload.profile)
    change_asset(
        db, row, payload.expected_revision, scene_profile=payload.profile.model_dump(mode="json")
    )
    audit(db, project_id, actor, "asset.scene_profile_updated", row.id, {"revision": row.revision})
    return AssetRead.model_validate(row)


@router.put("/projects/{project_id}/assets/{asset_id}/prop-profile")
def update_prop_profile(
    project_id: UUID, asset_id: UUID, payload: PropProfileUpdate, db: Database, actor: Actor
) -> AssetRead:
    require_project(db, project_id, actor, write=True)
    row = editable_profile_asset(db, project_id, asset_id, "PROP")
    validate_prop_profile(db, project_id, payload.profile)
    change_asset(
        db, row, payload.expected_revision, prop_profile=payload.profile.model_dump(mode="json")
    )
    audit(db, project_id, actor, "asset.prop_profile_updated", row.id, {"revision": row.revision})
    return AssetRead.model_validate(row)


@router.post("/projects/{project_id}/assets", status_code=201)
def create_asset(project_id: UUID, payload: AssetCreate, db: Database, actor: Actor) -> AssetRead:
    require_project(db, project_id, actor, write=True)
    validate_scope(db, project_id, payload.metadata)
    row = VisualAsset(
        project_id=project_id,
        asset_type=payload.asset_type,
        name=payload.name,
        metadata_json=payload.metadata.model_dump(mode="json"),
        creation_source=payload.creation_source.model_dump(mode="json"),
        created_by=actor,
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    audit(db, project_id, actor, "asset.created", row.id, {"asset_type": row.asset_type})
    return AssetRead.model_validate(row)


@router.put("/projects/{project_id}/assets/{asset_id}")
def rename_asset(
    project_id: UUID, asset_id: UUID, payload: AssetRename, db: Database, actor: Actor
) -> AssetRead:
    require_project(db, project_id, actor, write=True)
    row = find_asset(db, project_id, asset_id, include_music=True)
    require_in_catalogue(db, row.id)
    if row.status in {"ARCHIVED", "LOCKED"}:
        raise DomainError("ASSET_READ_ONLY", "已归档或锁定的资产不可编辑", 409)
    change_asset(db, row, payload.expected_revision, name=payload.name)
    audit(db, project_id, actor, "asset.updated", row.id, {"revision": row.revision})
    return AssetRead.model_validate(row)


@router.put("/projects/{project_id}/assets/{asset_id}/metadata")
def update_metadata(
    project_id: UUID, asset_id: UUID, payload: AssetMetadataUpdate, db: Database, actor: Actor
) -> AssetRead:
    require_project(db, project_id, actor, write=True)
    row = find_asset(db, project_id, asset_id, include_music=True)
    require_in_catalogue(db, row.id)
    if row.status in {"ARCHIVED", "LOCKED"}:
        raise DomainError("ASSET_READ_ONLY", "已归档或锁定的资产不可编辑", 409)
    validate_scope(db, project_id, payload.metadata)
    change_asset(
        db, row, payload.expected_revision, metadata_json=payload.metadata.model_dump(mode="json")
    )
    audit(db, project_id, actor, "asset.metadata_updated", row.id, {"revision": row.revision})
    return AssetRead.model_validate(row)


@router.patch("/projects/{project_id}/assets/{asset_id}")
def archive_asset(
    project_id: UUID, asset_id: UUID, payload: AssetArchive, db: Database, actor: Actor
) -> AssetRead:
    require_project(db, project_id, actor, write=True)
    row = find_asset(db, project_id, asset_id, include_music=True)
    require_in_catalogue(db, row.id)
    if row.status == "LOCKED":
        raise DomainError("ASSET_READ_ONLY", "锁定的资产不可归档", 409)
    if payload.archived == (row.status == "ARCHIVED"):
        raise DomainError("ASSET_STATE_CONFLICT", "资产归档状态已改变，请重新载入", 409)
    change_asset(
        db,
        row,
        payload.expected_revision,
        status="ARCHIVED" if payload.archived else (row.archived_from_status or "DRAFT"),
        archived_from_status=row.status if payload.archived else None,
    )
    audit(
        db,
        project_id,
        actor,
        "asset.archived" if payload.archived else "asset.restored",
        row.id,
        {"revision": row.revision},
    )
    return AssetRead.model_validate(row)
