"""Freeze exact, authorized image inputs and load their bytes only for submission."""

from typing import Literal, NoReturn
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.art_concept_assets import approved_concept_reference
from app.application.asset_objects import object_key, read_object
from app.application.commands import require_project, require_project_write_access
from app.application.context_sources import image_reference
from app.application.dependencies import exact_version
from app.application.production_versions import find_binding
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.dependencies import IMAGE_KINDS, text_design
from app.domain.versions import SHORT_DRAMA_TAIL, digest
from app.media.validation import probe
from app.persistence.models import AssetVersion, GenerationJob, StoredFile
from app.providers.media_capabilities import adapter_contract
from app.providers.media_submission import MediaImageInput
from app.storage.objects import ObjectStorage

MAX_IMAGE_BYTES = 30 * 1024 * 1024
ImageInputRole = Literal["first_frame", "reference_image"]


def frozen_image_role(task_type: str, provider: str) -> ImageInputRole | None:
    if task_type == "VIDEO":
        return "first_frame"
    adapter = adapter_contract(provider)
    if task_type == "IMAGE" and not (adapter and adapter.simulation):
        # Simulated images can use text-only registry dependencies for prompt composition.
        return "reference_image"
    return None


def invalid(message: str = "参考图与精确输入不一致", *, status: int = 409) -> NoReturn:
    raise DomainError("VIDEO_INPUT_INVALID", message, status)


def reference_inputs(inputs: list[dict], role: ImageInputRole) -> list[dict]:
    if not isinstance(inputs, list) or any(not isinstance(item, dict) for item in inputs):
        invalid()
    if any(
        item.get("asset_type") in IMAGE_KINDS
        and item.get("dependency_type") != "REFERENCE_DEPENDENCY"
        and not (role == "reference_image" and text_design(item))
        for item in inputs
    ):
        invalid("图像输入须绑定精确参考依赖")
    references = [
        item
        for item in inputs
        if item.get("asset_type") in IMAGE_KINDS
        and item.get("dependency_type") == "REFERENCE_DEPENDENCY"
    ]
    if len(references) > (1 if role == "first_frame" else 3):
        raise DomainError("PROVIDER_REFERENCES_UNSUPPORTED", "精确参考图数量超出限制", 422)
    return references


def motion_reference(
    db: Session, project_id: UUID, run_id: UUID, target: dict, frame: AssetVersion, selector: str
) -> dict:
    from app.agents.contracts import read_shot_content
    from app.application.short_drama_visuals import SHOT_SELECTION, VISUAL_RIGHTS, visual_authorized
    from app.domain.short_drama_prompts import connects_motion
    from app.persistence.models import Shot

    try:
        video_id = UUID(selector.removeprefix("motion-end:"))
        shot = db.get(Shot, UUID(target["shot_id"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        invalid()
    video, asset = exact_version(db, project_id, video_id)
    tail = find_binding(db, project_id, SHORT_DRAMA_TAIL, video.id)
    rights = find_binding(db, project_id, VISUAL_RIGHTS, video.id)
    if not (
        shot
        and tail
        and rights
        and asset.asset_type == "VIDEO"
        and not video.stale
        and asset.status not in {"ARCHIVED", "STALE", "REJECTED"}
        and asset.current_version_id == video.id
        and video.status in {"APPROVED", "LOCKED"}
        and str(shot.storyboard_id) == target["storyboard_id"]
    ):
        invalid("视频末帧的来源已失效")
    prior = db.scalar(
        select(Shot)
        .where(Shot.storyboard_id == shot.storyboard_id, Shot.shot_no < shot.shot_no)
        .order_by(Shot.shot_no.desc())
        .limit(1)
    )
    if not prior or not connects_motion(
        read_shot_content(prior.content_json), read_shot_content(shot.content_json)
    ):
        invalid("视频末帧仅适用于紧邻的同场连续动作")
    selection = find_binding(
        db, project_id, SHOT_SELECTION, uuid5(run_id, f"visual:{prior.id}:VIDEO")
    )
    record = tail.snapshot_json
    file = db.get(StoredFile, UUID(rights.snapshot_json["file_id"]))
    if not (
        selection
        and selection.snapshot_json["selection"]["asset_version_id"] == str(video.id)
        and rights.snapshot_json["target"]["shot_id"] == str(prior.id)
        and file
        and visual_authorized(db, project_id, video, file, run_id)
        and record["first_frame_id"] == str(frame.id)
        and record["video_version_id"] == str(video.id)
        and record["video_checksum"] == video.checksum
        and record["frame_id"] == str(uuid5(video.id, "end-pose"))
    ):
        invalid("视频末帧与已选镜头或授权不符")
    metadata = {key: value for key, value in record.items() if key != "object_key"}
    return {**metadata, "source_checksum": frame.checksum, "media_type": "image/jpeg"}


def resolve_reference(
    db: Session,
    project_id: UUID,
    episode_id: UUID | None,
    item: dict,
    *,
    short_drama_run_id: UUID | None = None,
    shot_target: dict | None = None,
    role: ImageInputRole = "first_frame",
) -> tuple[dict, AssetVersion, StoredFile]:
    try:
        version_id = UUID(item["source_asset_version_id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        invalid()
    version, asset = exact_version(db, project_id, version_id)
    if (
        asset.asset_type not in IMAGE_KINDS
        or item.get("asset_id") != str(asset.id)
        or item.get("asset_type") != asset.asset_type
        or item.get("version_no") != version.version_no
        or item.get("checksum") != version.checksum
    ):
        invalid()
    from app.application.short_drama_visuals import (
        production_first_frame,
        production_scene_reference,
    )

    production_frame = False
    if short_drama_run_id is not None and shot_target is not None:
        if role == "reference_image":
            try:
                storyboard_id = UUID(shot_target["storyboard_id"])
            except (KeyError, TypeError, ValueError, AttributeError):
                invalid()
            production_frame = production_scene_reference(
                db, project_id, version, short_drama_run_id, storyboard_id
            )
        else:
            production_frame = production_first_frame(
                db, project_id, version, short_drama_run_id, shot_target
            )
    if (
        version.stale
        or asset.status in {"ARCHIVED", "STALE", "REJECTED"}
        or (not production_frame and version.status not in {"APPROVED", "LOCKED"})
    ):
        raise DomainError("ASSET_NOT_USABLE", "参考图必须已批准且有效", 409)
    scope = asset.metadata_json.get("usage_scope", {"kind": "PROJECT"})
    if not isinstance(scope, dict) or (
        scope.get("kind", "PROJECT") != "PROJECT"
        and not isinstance(scope.get("episode_ids", []), list)
    ):
        invalid()
    if scope.get("kind", "PROJECT") != "PROJECT" and (
        episode_id is None or str(episode_id) not in scope.get("episode_ids", [])
    ):
        raise DomainError("CONTEXT_SCOPE_NOT_ALLOWED", "参考图不在当前剧集使用范围", 403)
    stored = db.scalar(
        select(StoredFile)
        .where(StoredFile.asset_version_id == version.id)
        .execution_options(populate_existing=True)
    )
    try:
        reference = image_reference(db, project_id, version.id)
    except DomainError as error:
        if error.code != "CONTEXT_REFERENCE_INVALID":
            raise
        invalid("参考图文件登记与精确版本不一致", status=422)
    if reference is None or stored is None:
        invalid("参考图必须是已登记的精确 PNG 或 JPEG 原图", status=422)
    media = version.metadata_json.get("media", {})
    if not isinstance(media, dict):
        invalid()
    if not (
        stored.rights_confirmed
        and media.get("rights_confirmed") is True
        or approved_concept_reference(db, version)
        or production_frame
    ):
        raise DomainError("VIDEO_INPUT_RIGHTS_UNCONFIRMED", "参考图使用权尚未确认", 409)
    if (
        type(reference["byte_size"]) is not int
        or not 0 < reference["byte_size"] < MAX_IMAGE_BYTES
        or media.get("media_type") != reference["media_type"]
        or media.get("byte_size") != reference["byte_size"]
        or stored.object_key != version.object_key
        or stored.storage_backend not in {"LOCAL", "S3"}
    ):
        invalid("参考图文件登记与版本不一致或超出大小限制", status=422)
    expected_key = object_key(project_id, version.id)
    if stored.storage_backend == "S3":
        expected_key = f"s3/{stored.bucket}/{expected_key}"
    if version.object_key != expected_key:
        invalid("参考图不属于当前精确版本的私有对象")
    selectors = item.get("selectors", [])
    if any(value.startswith("motion-end:") for value in selectors):
        if not (
            production_frame
            and role == "reference_image"
            and short_drama_run_id
            and shot_target
            and len(selectors) == 1
        ):
            invalid()
        reference = {
            **reference,
            **motion_reference(
                db, project_id, short_drama_run_id, shot_target, version, selectors[0]
            ),
        }
    return (
        {
            **reference,
            "role": role,
            "metadata_sha256": digest(version.metadata_json),
            "scope_sha256": digest(scope),
        },
        version,
        stored,
    )


def read_image(
    db: Session,
    reference: dict,
    version: AssetVersion,
    stored: StoredFile,
    *,
    role: ImageInputRole = "first_frame",
) -> MediaImageInput:
    settings = db.info.get("settings")
    if not isinstance(settings, Settings):
        raise DomainError("ASSET_STORAGE_UNAVAILABLE", "尚未配置参考图私有读取", 503)
    if stored.storage_backend == "S3" and (
        not settings.s3_endpoint_url
        or not settings.s3_access_key.get_secret_value()
        or not settings.s3_secret_key.get_secret_value()
    ):
        raise DomainError("ASSET_STORAGE_UNAVAILABLE", "尚未配置历史 S3 对象读取", 503)
    configuration = settings.model_copy(
        update={
            "object_storage_backend": stored.storage_backend.lower(),
            "s3_bucket": stored.bucket or settings.s3_bucket,
        }
    )
    try:
        if "frame_id" in reference:
            binding = find_binding(
                db, stored.project_id, SHORT_DRAMA_TAIL, UUID(reference["video_version_id"])
            )
            if not binding or binding.snapshot_json["frame_id"] != reference["frame_id"]:
                invalid("视频末帧的私有对象已失效")
            data = read_object(
                settings,
                stored.project_id,
                UUID(reference["frame_id"]),
                binding.snapshot_json["object_key"],
                reference["checksum"],
            )
            expected = reference
        else:
            data = ObjectStorage(configuration).read(
                stored.object_key, MAX_IMAGE_BYTES - 1, reference["checksum"]
            )
            expected = version.metadata_json["media"]
        if len(data) != reference["byte_size"]:
            invalid("参考图长度与冻结文件不一致", status=422)
        details = probe(data, reference["media_type"])
    except DomainError as error:
        if error.code not in {"OBJECT_UNAVAILABLE", "INVALID_OBJECT_KEY", "INVALID_FILE"}:
            raise
        invalid("参考图缺失、完整性校验失败或不符合安全解析限制", status=422)
    width, height = details.get("width"), details.get("height")
    if (
        type(width) is not int
        or type(height) is not int
        or not 300 <= width <= 6000
        or not 300 <= height <= 6000
        or not 0.4 <= width / height <= 2.5
        or expected.get("width") != width
        or expected.get("height") != height
    ):
        invalid("参考图尺寸或画幅比例不符合模型要求", status=422)
    # probe also retains the existing stricter 4096-edge / 4MP image sandbox limits.
    return MediaImageInput(role=role, media_type=reference["media_type"], data=data)


def freeze_video_images(
    db: Session,
    project_id: UUID,
    actor: str,
    episode_id: UUID | None,
    inputs: list[dict],
    *,
    short_drama_run_id: UUID | None = None,
    shot_target: dict | None = None,
    role: ImageInputRole = "first_frame",
) -> list[dict]:
    references = reference_inputs(inputs, role)
    if not references:
        return []
    require_project(db, project_id, actor, write=True)
    frozen = []
    for item in references:
        reference, version, stored = resolve_reference(
            db,
            project_id,
            episode_id,
            item,
            short_drama_run_id=short_drama_run_id,
            shot_target=shot_target,
            role=role,
        )
        read_image(db, reference, version, stored, role=role)
        frozen.append(reference)
    return frozen


def checked_references(
    db: Session, job: GenerationJob, snapshot: dict, *, read_only: bool = False
) -> list[tuple[dict, AssetVersion, StoredFile]]:
    try:
        context, inputs = snapshot["context"], snapshot["inputs"]
        frozen = context.get("video_images", [])
    except (KeyError, TypeError, AttributeError):
        invalid()
    if not isinstance(frozen, list):
        invalid()
    role = frozen_image_role(job.task_type, job.provider)
    if role is None:
        if frozen:
            invalid()
        return []
    references = reference_inputs(inputs, role)
    if len(frozen) != len(references):
        invalid("参考图清单与参考依赖不一致")
    if not references:
        return []
    if read_only:
        require_project_write_access(db, job.project_id, job.created_by)
    else:
        require_project(db, job.project_id, job.created_by, write=True)
    from app.application.short_drama_budget import root_for_job

    root = root_for_job(db, job)
    resolved = [
        resolve_reference(
            db,
            job.project_id,
            job.episode_id,
            item,
            short_drama_run_id=root.id if root else None,
            shot_target=context.get("continuity_review"),
            role=role,
        )
        for item in references
    ]
    if frozen != [ref for ref, _, _ in resolved]:
        invalid("参考图元数据、作用范围或文件身份已变化")
    return resolved


def validate_video_images(
    db: Session, job: GenerationJob, snapshot: dict, *, read_only: bool = False
) -> None:
    """Check current authorization and frozen identities without decoding bytes again."""
    checked_references(db, job, snapshot, read_only=read_only)


def load_video_images(
    db: Session, job: GenerationJob, snapshot: dict
) -> tuple[MediaImageInput, ...]:
    """Return ephemeral bytes before an attempt or provider call can be recorded."""
    return tuple(
        read_image(db, reference, version, stored, role=reference["role"])
        for reference, version, stored in checked_references(db, job, snapshot)
    )
