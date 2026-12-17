"""Produce and select each exact shot using verified media and the owner’s production grant."""

from collections.abc import Mapping
from io import BytesIO
from math import ceil
from uuid import UUID, uuid5

from PIL import Image
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.agents.contracts import AssetReference, ShotContent, read_shot_content
from app.application import asset_objects
from app.application.audit import audit
from app.application.candidate_checks import require_candidate_media_check
from app.application.dependencies import exact_version, require_manifest
from app.application.generation_imports import import_for_job
from app.application.generation_jobs import create_job
from app.application.generation_scheduling import latest_media_receipt
from app.application.media_services import (
    MediaSelection,
    account_selection,
    credential_for_selection,
    resolve_service_capabilities,
    restore_selection,
    selection_for_job,
)
from app.application.media_trash_purge import trash_discarded_candidate
from app.application.production_versions import bind, find_binding
from app.application.render_manifests import output_profile
from app.application.short_drama_budget import MEDIA_SCOPE, root_for_job
from app.application.short_drama_diagnostics import (
    ShortDramaFailure,
    media_failure_code,
)
from app.application.short_drama_portraits import (
    freeze_portrait,
    portrait_candidate,
    portrait_id,
    portrait_origin,
    portrait_request,
    selected_portrait,
)
from app.application.shot_production import generation_request
from app.application.shot_references import (
    choose_references,
    design_image,
    reference_prompt_blocks,
    style_source,
    visible_designs,
)
from app.application.text_reviews import has_performance_intent_approval
from app.application.timelines import approved_board, selected_clip_facts, verify_visual_object
from app.application.video_candidates import require_video_candidate_media_check
from app.application.visual_bible import production_style
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.asset_versions import next_status
from app.domain.candidate_checks import MAX_FRAME_HOLD_MS, ShotVideoRequirement
from app.domain.continuity_research import MAX_REVIEW_REFERENCES
from app.domain.dependencies import SHOT_DESIGN, DependencyInput
from app.domain.generation import ACTIVE_STATUSES, UNCERTAIN_STATUSES
from app.domain.generation_prompts import fit_prompt_lines
from app.domain.generation_requests import GenerationCreate, GenerationSpec, ShotReviewBinding
from app.domain.media_capabilities import MediaCapabilities
from app.domain.render_manifests import OutputGeometry, RenderOutputProfile
from app.domain.short_drama import ShortDramaTask
from app.domain.short_drama_prompts import (
    CORRECTIONS,
    IMAGE_LEAD,
    SIZES,
    clean,
    connects_motion,
    frame_negative,
    frame_style,
    motion_prompt,
    opening,
    opening_state,
)
from app.domain.timelines import MediaAcceptance, ShotSelection, VideoTrim
from app.domain.versions import (
    SHORT_DRAMA_FRAME_CHECK,
    SHORT_DRAMA_PORTRAIT,
    SHORT_DRAMA_PORTRAIT_JOB,
    SHORT_DRAMA_TAIL,
    SHORT_DRAMA_VISUAL_SERVICE,
    digest,
)
from app.media.frame_quality import frame_defect
from app.persistence.generation import GenerationAttempt
from app.persistence.models import (
    AssetVersion,
    DependencyManifest,
    Episode,
    GenerationCandidate,
    GenerationJob,
    Project,
    Shot,
    StoredFile,
    Storyboard,
    VersionBinding,
    VisualAsset,
    WorkflowRun,
)
from app.providers.media_capabilities import resolve_capabilities
from app.providers.native_media_protocols import fitting_video_spec, validate_spec

SHOT_SELECTION = "SHORT_DRAMA_SHOT_SELECTION"
VISUAL_RIGHTS = "SHORT_DRAMA_VISUAL_RIGHTS"
MAX_GENERATIONS = 2
MAX_PORTRAIT_GENERATIONS = 3
DEFECT_NAMES = {
    "FLAT": "画面空白或纯色",
    "PANELS": "画面出现多格拼接",
    "ASPECT": "画幅比例错误",
    "BORDER": "画面留边过大",
    "STORYBOARD_INTENT": "画风或起始动作偏离分镜",
    "CHARACTER_APPEARANCE": "角色外观不一致",
    "COSTUME": "服装不一致",
    "SCENE": "场景不一致",
    "PROP": "道具不一致",
    "ADJACENT_CONTINUITY": "镜头接续不一致",
}
# Only a definitive, unusable output warrants another paid generation.
REGENERATE = {
    "PROVIDER_FAILED",
    "PROVIDER_REJECTED",
    "INVALID_MEDIA_OUTPUT",
    "INVALID_VIDEO",
    "VIDEO_OUTPUT_MISMATCH",
    "MEDIA_FILE_CORRUPTED",
    "MEDIA_FORMAT_UNSUPPORTED",
    "MEDIA_OUTPUT_INVALID",
    "MEDIA_OUTPUT_UNAVAILABLE",
    "MEDIA_DOWNLOAD_FAILED",
}


def visual_authorized(
    db: Session,
    project_id: UUID,
    version: AssetVersion,
    file: StoredFile,
    short_drama_run_id: UUID,
) -> bool:
    """Keep the owner's exact production-use declaration alongside the original file record."""
    binding = find_binding(db, project_id, VISUAL_RIGHTS, version.id)
    if binding is None:
        return False
    evidence = binding.snapshot_json
    if evidence["run_id"] != str(short_drama_run_id):
        return False
    run = db.get(WorkflowRun, short_drama_run_id)
    candidate = db.get(GenerationCandidate, UUID(evidence["candidate_id"]))
    job = db.get(GenerationJob, candidate.job_id) if candidate else None
    return bool(
        run
        and candidate
        and candidate.source == "GENERATED"
        and candidate.asset_version_id == version.id
        and job
        and job.episode_id == run.episode_id
        and job.target_asset_id is None
        and root_for_job(db, job) == run
        and run.input_json["short_drama"].get("generated_media_rights_confirmed") is True
        and evidence["grant_sha256"] == digest(run.input_json["short_drama"])
        and evidence["actor"] == run.input_json["created_by"]
        and evidence["file_id"] == str(file.id)
        and file.asset_version_id == version.id
        and file.project_id == project_id
        and evidence["checksum"] == file.checksum == version.checksum
        and file.object_key == version.object_key
    )


def production_first_frame(
    db: Session, project_id: UUID, version: AssetVersion, run_id: UUID, target: dict
) -> bool:
    receipt = find_binding(db, project_id, VISUAL_RIGHTS, version.id)
    if receipt is None:
        return False
    evidence = receipt.snapshot_json
    if (
        evidence.get("purpose") != "VIDEO_FIRST_FRAME"
        or evidence.get("target") != target
        or version.status not in {"DRAFT", "READY_FOR_REVIEW", "APPROVED", "LOCKED"}
        or version.stale
    ):
        return False
    candidate = db.get(GenerationCandidate, UUID(evidence["candidate_id"]))
    job = db.get(GenerationJob, candidate.job_id) if candidate else None
    if job is None or job.target_type != "SHOT_IMAGE":
        return False
    manifest = require_manifest(db, project_id, job.input_manifest_id)
    if manifest.snapshot_json["context"].get("continuity_review") != target:
        return False
    file = db.get(StoredFile, UUID(evidence["file_id"]))
    return bool(file and visual_authorized(db, project_id, version, file, run_id))


def production_scene_reference(
    db: Session, project_id: UUID, version: AssetVersion, run_id: UUID, storyboard_id: UUID
) -> bool:
    receipt = find_binding(db, project_id, VISUAL_RIGHTS, version.id)
    if (
        receipt is None
        or version.stale
        or version.status not in {"DRAFT", "READY_FOR_REVIEW", "APPROVED", "LOCKED"}
    ):
        return False
    evidence = receipt.snapshot_json
    if (
        evidence.get("run_id") != str(run_id)
        or evidence.get("purpose") not in {"VIDEO_FIRST_FRAME", "FINAL_SHOT", "PORTRAIT"}
        or evidence.get("target", {}).get("storyboard_id") != str(storyboard_id)
    ):
        return False
    if evidence["purpose"] == "PORTRAIT":
        origin = portrait_candidate(db, project_id, version)
        if not origin or version.status not in {"APPROVED", "LOCKED"}:
            return False
        record = find_binding(db, project_id, SHORT_DRAMA_PORTRAIT, UUID(origin["portrait_id"]))
        if (
            not record
            or not record.snapshot_json["generated"]
            or record.snapshot_json["asset_version_id"] != str(version.id)
            or record.snapshot_json["checksum"] != version.checksum
            or any(record.snapshot_json[key] != value for key, value in origin.items())
        ):
            return False
    file = db.get(StoredFile, UUID(evidence["file_id"]))
    return bool(file and visual_authorized(db, project_id, version, file, run_id))


def bind_visual_rights(
    db: Session,
    run: WorkflowRun,
    shot: Shot,
    candidate: GenerationCandidate,
    version: AssetVersion,
    file: StoredFile,
    *,
    purpose: str,
) -> None:
    if file.project_id != candidate.project_id or file.checksum != version.checksum:
        raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "候选文件与精确媒体版本不一致", 409)
    bind(
        db,
        candidate.project_id,
        VISUAL_RIGHTS,
        version.id,
        {
            "run_id": str(run.id),
            "actor": run.input_json["created_by"],
            "grant_sha256": digest(run.input_json["short_drama"]),
            "candidate_id": str(candidate.id),
            "file_id": str(file.id),
            "checksum": version.checksum,
            "purpose": purpose,
            "target": {"storyboard_id": str(shot.storyboard_id), "shot_id": str(shot.id)},
        },
    )


def service_failure(
    error: DomainError,
    service_kind: str,
    actor: str,
    service: MediaSelection | None,
    *,
    task: ShortDramaTask | None = None,
    detail: str | None = None,
) -> ShortDramaFailure:
    return ShortDramaFailure(
        error,
        service_kind=service_kind,
        service=service.configuration if service else None,
        service_owner=service.created_by if service else actor,
        task=task,
        detail=detail,
    )


def service_for(
    db: Session, settings: Settings, project_id: UUID, actor: str, task: str
) -> MediaSelection:
    service = None
    try:
        service = account_selection(db, actor, task)
        if service is None:
            kind = "图像" if task == "IMAGE" else "视频"
            raise DomainError(
                "SHORT_DRAMA_VISUAL_SERVICE_REQUIRED",
                f"请在模型配置中保存{kind}服务和 API Key",
                409,
            )
        credential_for_selection(db, settings, project_id, service)
    except DomainError as error:
        raise service_failure(error, task, actor, service) from error
    return service


def _visual_service_id(run_id: UUID, storyboard_id: UUID, task: str) -> UUID:
    return uuid5(run_id, f"short-drama-visual-service:{storyboard_id}:{task}")


def _visual_service_scope(run: WorkflowRun, storyboard_id: UUID, task: str) -> dict:
    return {
        "run_id": str(run.id),
        "storyboard_id": str(storyboard_id),
        "authorization_sha256": digest(run.input_json["short_drama"]),
        "task": task,
    }


def read_visual_service(
    db: Session, run: WorkflowRun, project_id: UUID, storyboard_id: UUID, task: str
) -> dict | None:
    row = find_binding(
        db, project_id, SHORT_DRAMA_VISUAL_SERVICE, _visual_service_id(run.id, storyboard_id, task)
    )
    if row is None:
        return None
    snapshot = row.snapshot_json
    scope = _visual_service_scope(run, storyboard_id, task)
    if "service" not in snapshot or any(snapshot.get(key) != value for key, value in scope.items()):
        raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "镜头服务与本次制作授权或分镜不一致", 409)
    return snapshot


def save_visual_service(
    db: Session,
    run: WorkflowRun,
    project_id: UUID,
    storyboard_id: UUID,
    task: str,
    service: dict | None,
) -> None:
    bind(
        db,
        project_id,
        SHORT_DRAMA_VISUAL_SERVICE,
        _visual_service_id(run.id, storyboard_id, task),
        {**_visual_service_scope(run, storyboard_id, task), "service": service},
    )


def frozen_media_service(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    project_id: UUID,
    storyboard_id: UUID,
    task: str,
) -> MediaSelection:
    actor = run.input_json["created_by"]
    frozen = read_visual_service(db, run, project_id, storyboard_id, task)
    if frozen is None:
        selected = service_for(db, settings, project_id, actor, task)
        save_visual_service(db, run, project_id, storyboard_id, task, selected.private_snapshot())
        return selected
    service: MediaSelection | None = None
    try:
        service = restore_selection(frozen["service"])
        credential_for_selection(db, settings, project_id, service)
    except DomainError as error:
        raise service_failure(error, task, actor, service) from error
    return service


def image_output(geometry: OutputGeometry, capabilities: MediaCapabilities | None = None) -> dict:
    width, height = (720, 1280) if geometry.height > geometry.width else (1280, 720)
    if capabilities is not None:
        width, height = capabilities.fit_size(width, height)
    return {"width": width, "height": height, "format": "png"}


def generation_spec(
    service: MediaSelection,
    prompt: str,
    output: dict,
    *,
    negative_prompt: str | None = None,
    context: dict | None = None,
) -> GenerationSpec:
    config = service.configuration
    return GenerationSpec(
        provider=config["provider"],
        model=config["model"],
        model_config_version=config["configuration_version"],
        prompt=prompt,
        negative_prompt=negative_prompt,
        context=context or {},
        prompt_version="short-drama-shots/2",
        output_spec=output,
    )


def require_image_service(
    db: Session, settings: Settings, project_id: UUID, actor: str, geometry: OutputGeometry
) -> MediaSelection:
    service = service_for(db, settings, project_id, actor, "IMAGE")
    try:
        capabilities = resolve_service_capabilities(service.configuration)
        validate_spec(
            generation_spec(service, "镜头制作能力检查", image_output(geometry, capabilities)),
            max_reference_images=capabilities.max_reference_images,
        )
    except DomainError as error:
        raise service_failure(error, "IMAGE", actor, service) from error
    return service


def motion_spec(
    service: MediaSelection,
    prompt: str,
    shot: Shot,
    geometry: OutputGeometry,
    effective_ms: int,
    *,
    negative_prompt: str | None = None,
) -> GenerationSpec:
    spec = generation_spec(service, prompt, {}, negative_prompt=negative_prompt)
    capabilities = resolve_capabilities(spec.provider, spec.model)
    if capabilities.max_reference_images < 1:
        raise DomainError(
            "SHORT_DRAMA_FIRST_FRAME_UNSUPPORTED", "当前视频服务不支持冻结镜头图作为首帧", 409
        )
    # Preflight checks the planned duration before dialogue recordings are available.
    maximum_ms = int(capabilities.max_video_seconds or 0) * 1000
    if effective_ms > shot.duration_ms and effective_ms > maximum_ms:
        if effective_ms - maximum_ms > min(MAX_FRAME_HOLD_MS, effective_ms // 20):
            raise DomainError(
                "PROVIDER_DURATION_UNSUPPORTED", "当前视频模型无法覆盖配音后的镜头时长", 422
            )
        effective_ms = maximum_ms
    return fitting_video_spec(
        spec, min_seconds=ceil(effective_ms / 1000), portrait=geometry.height > geometry.width
    )


def _anchor_asset_name(db: Session, project_id: UUID, reference: AssetReference | None) -> str:
    if reference is None:
        return ""
    try:
        version, asset = exact_version(db, project_id, UUID(reference.asset_version_id))
    except DomainError as error:
        if error.code != "NOT_FOUND":
            raise
        return ""
    snapshot = version.metadata_json.get("asset_snapshot")
    name = snapshot.get("name") if isinstance(snapshot, dict) else None
    return name if isinstance(name, str) and name.strip() else asset.name


def scene_continuity_anchor(db: Session, project_id: UUID, content: ShotContent) -> str:
    scene_names: list[str] = []
    character_names: list[str] = []
    prop_names: list[str] = []
    scene_names.extend(
        _anchor_asset_name(db, project_id, ref)
        for ref in (content.scene_asset, content.location_asset)
    )
    exact_characters = {
        detail.character: name
        for detail in content.character_details
        if (name := _anchor_asset_name(db, project_id, detail.asset))
    }
    character_names.extend(exact_characters.get(name, name) for name in content.characters)
    prop_names.extend(_anchor_asset_name(db, project_id, ref) for ref in content.props)
    parts = ["遵循项目画风、角色比例、环境光向与道具材质，仅呈现当前画面可见内容"]
    for label, names in (
        ("同场次场景", scene_names),
        ("同场次角色", character_names),
        ("同场次道具", prop_names),
    ):
        if joined_names := "、".join(dict.fromkeys(name for name in names if name)):
            parts.append(f"{label}：{joined_names}")
    return "；".join(parts)


def visual_request(
    db: Session,
    project_id: UUID,
    board: Storyboard,
    shot: Shot,
    content: ShotContent,
    geometry: RenderOutputProfile,
    service: MediaSelection,
    first_frame: UUID | None,
    effective_ms: int,
    *,
    reference_frame: UUID | None = None,
    style_sample: UUID | None = None,
    run_id: UUID | None = None,
    correction: str | None = None,
    correction_details: str = "",
    tail_video: UUID | None = None,
    capture_tail: bool = False,
    portraits: Mapping[UUID, UUID] | None = None,
) -> GenerationCreate:
    performance = getattr(content, "performance", None)
    allow_first_frame = first_frame is not None or (
        performance is not None and performance.motion_requirement == "dynamic_required"
    )
    image = generation_request(db, project_id, board, shot, allow_first_frame=allow_first_frame)
    if image.target_asset_id is not None:
        raise DomainError(
            "SHORT_DRAMA_SHOT_PRESELECTED", "自动制作要求使用尚未选用素材的精确分镜", 409
        )
    project = db.get(Project, project_id)
    if project is None:
        raise DomainError("NOT_FOUND", "项目不存在", 404)
    visual = production_style(db, project, run_id, board=board)
    fields = visual["fields"]
    designs = visible_designs(content, visual.get("designs", []))
    costumes = {
        detail.character: _anchor_asset_name(db, project_id, detail.costume)
        for detail in content.character_details
        if detail.costume
    }
    for design in designs:
        if design.get("character") in costumes:
            # The visible role is a per-shot copy. Preserve the original casting design.
            design["details"] = "\n".join(
                line
                for line in design["details"].splitlines()
                if not line.startswith(("服装（默认）：", "服装："))
            )
    names = {item.asset_id: _anchor_asset_name(db, project_id, item) for item in content.props}
    if first_frame is None:
        capabilities = resolve_service_capabilities(service.configuration)
        limit = capabilities.max_reference_images
        references = image.inputs[1:]
        style = style_source(db, project_id, board, visual)
        if style:
            references.append(style)
        design_images = []
        image_roles = {}
        cast = {}
        for design in designs:
            kind = design["kind"]
            if kind == "CHARACTER" and portraits and run_id:
                image_id = portraits.get(portrait_id(run_id, board.id, design))
            elif kind in {"SCENE", "PROP"}:
                image_id = design_image(db, project_id, board, design)
            else:
                continue
            if image_id is None:
                continue
            design_images.append((kind, image_id))
            if kind == "CHARACTER":
                name = design["character"]
                cast[name] = str(image_id)
                traits = (
                    "脸型、体态和辨识特征" if name in costumes else "脸型、体态、服装配色和辨识特征"
                )
                image_roles[image_id] = f"只取{name}的{traits}，不照搬背景和姿势"
            else:
                image_roles[image_id] = f"还原{design['name']}的外观与空间比例"
        kept = choose_references(
            db,
            project_id,
            board,
            content,
            references,
            limit,
            reference_frame,
            tail_video,
            correction,
            style_sample,
            design_images,
        )
        # Keep sent images and the most relevant additional portraits within one investigation.
        # Reserve one reference for the first verified appearance of a returning cast member.
        sent = {item.source_asset_version_id for item in kept}
        available = max(0, MAX_REVIEW_REFERENCES - 1 - len(sent))
        additional = list(
            dict.fromkeys(identity for _, identity in design_images if identity not in sent)
        )[:available]
        frozen_ids = {str(identity) for identity in [*sent, *additional]}
        cast = {name: identity for name, identity in cast.items() if identity in frozen_ids}
        continuity = scene_continuity_anchor(db, project_id, content)
        instructions = []
        for position, item in enumerate(kept, 1):
            identity = item.source_asset_version_id
            if identity == reference_frame:
                purpose = (
                    "承接所附上一段视频末帧的实际动作落点与道具位置"
                    if tail_video
                    else "附带的上一镜首帧参考图仅用于造型与环境，按当前要求重新取景"
                )
            elif (style and identity == style.source_asset_version_id) or identity == style_sample:
                purpose = "仅取绘制技法、色彩关系与质感，人物、场景和构图以本镜为准"
            else:
                purpose = image_roles.get(identity, "")
                if not purpose:
                    _, source = exact_version(db, project_id, identity)
                    purpose = f"还原{source.name}的设计，按当前起始姿态取景"
            separator = "" if purpose.startswith("仅取") else "："
            instructions.append(f"参考图{position}{separator}{purpose}。")
        for name, costume in costumes.items():
            instructions.append(f"{name}本镜使用指定服装{costume}，定妆图仅固定形体和面部。")
        if designs:
            instructions.append(
                "跨场保持同一角色的面部比例、发型、服饰和随身物。只按已发生的剧情变化更新穿戴、持有和完损状态。"
            )
        continuity = "".join(instructions) + continuity
        drawn, style_prompt = frame_style(visual, content)
        output = image_output(geometry, capabilities)
        orientation = "竖向" if geometry.height > geometry.width else "横向"
        blocks = [IMAGE_LEAD + orientation + "取景，纯净无字画面。"]
        if correction:
            # Keep feedback out of the original brief used to assess the replacement.
            continuity = "\n".join(
                filter(None, [CORRECTIONS[correction], correction_details, continuity])
            )
        if style_prompt:
            blocks.append(style_prompt)
        blocks.append("【起始姿态】\n" + opening_state(content, names, drawn=drawn))
        blocks.extend(
            reference_prompt_blocks(
                db,
                project_id,
                references,
                drawn=drawn,
                designs=designs,
            )
        )
        camera = SIZES[content.shot_size]
        if composition := opening(content.composition, drawn=drawn):
            camera += "，" + composition
        spec = generation_spec(
            service,
            "\n\n".join(blocks),
            output,
            negative_prompt=frame_negative(visual, drawn),
            context={
                "camera_language": camera,
                "continuity_context": continuity,
                **({"cast_images": cast} if cast else {}),
            },
        )
        validate_spec(spec, len(kept), max_reference_images=limit)
        # Freeze design evidence separately even on text-only routes. It consumes no image slot.
        evidence = [
            DependencyInput(
                source_asset_version_id=identity,
                dependency_type="STYLE_DEPENDENCY",
                selectors=[SHOT_DESIGN],
            )
            for identity in additional
        ]
        return image.model_copy(
            update={"spec": spec, "inputs": [image.inputs[0], *kept, *evidence]}
        )

    prompt = motion_prompt(content, names, guidance=visual.get("art_guidance"))
    if designs:
        drawn, _ = frame_style(visual)
        fixed = [
            clean(item["details"], drawn=drawn)
            for item in designs
            if item["kind"] in {"CHARACTER", "PROP"}
        ]
        fixed.extend(f"{name}沿用首帧中的{costume}" for name, costume in costumes.items())
        if fixed:
            prompt += "\n保持首帧可见特征，遮挡部分无需展示。" + fit_prompt_lines(fixed, 480)
    negative = "\n".join(
        dict.fromkeys(
            value
            for text in (fields.get("prohibited", ""), fields.get("negative_prompt", ""))
            if (value := text.strip())
        )
    )
    spec = motion_spec(
        service, prompt, shot, geometry, effective_ms, negative_prompt=negative or None
    )
    if capture_tail:
        spec = spec.model_copy(update={"context": {"capture_end_pose": True}})
    return GenerationCreate(
        episode_id=board.episode_id,
        target_type="VIDEO",
        task_type="VIDEO",
        scheduling_mode="BATCH",
        review_target=ShotReviewBinding(storyboard_id=board.id, shot_id=shot.id),
        inputs=[
            image.inputs[0],
            DependencyInput(
                source_asset_version_id=first_frame, dependency_type="REFERENCE_DEPENDENCY"
            ),
        ],
        spec=spec,
    )


def authorized_visual_board(
    db: Session, run: WorkflowRun, storyboard_id: UUID
) -> tuple[Episode, str, Storyboard, list[Shot], RenderOutputProfile]:
    from app.application.short_drama_delivery import require_run_authorization

    episode, actor, grant = require_run_authorization(db, run)
    if run.status != "RUNNING" or grant.get("generated_media_rights_confirmed") is not True:
        raise DomainError("SHORT_DRAMA_GRANT_REQUIRED", "缺少本次短剧媒体制作授权", 409)
    board, shots = approved_board(db, episode, storyboard_id)
    if str(board.script_version_id) != grant["script_version_id"]:
        raise DomainError("SHORT_DRAMA_BOARD_SCOPE", "分镜须来自本次确认的精确剧本", 409)
    if not shots:
        raise DomainError("SHORT_DRAMA_BOARD_SCOPE", "自动制作需要有镜头的分镜", 422)
    return episode, actor, board, shots, output_profile(grant["output_profile"], "FORMAL")


def shot_production_plan(
    db: Session, board: Storyboard, shots: list[Shot]
) -> list[tuple[Shot, ShotContent, bool]]:
    intent_only = has_performance_intent_approval(db, board.id)
    plan = []
    for shot in shots:
        content = read_shot_content(shot.content_json)
        performance = getattr(content, "performance", None)
        if performance is not None and performance.motion_requirement == "dynamic_required":
            if intent_only:
                raise DomainError(
                    "SHORT_DRAMA_PERFORMANCE_REVIEW_REQUIRED",
                    f"镜头 {shot.shot_no} 要求动态或口型核验，需要人工确认制作方式",
                    409,
                )
            plan.append((shot, content, True))
            continue
        # Retained boards without performance directions use the first-frame video route.
        plan.append((shot, content, performance is None))
    return plan


def preflight_visuals(
    db: Session, settings: Settings, run: WorkflowRun, storyboard_id: UUID
) -> None:
    """Check the exact approved shot sources and configured routes before paid media work."""
    episode, actor, board, shots, geometry = authorized_visual_board(db, run, storyboard_id)
    plan = shot_production_plan(db, board, shots)
    image = frozen_media_service(db, settings, run, episode.project_id, board.id, "IMAGE")
    motion_shots = []
    for shot, content, needs_motion in plan:
        try:
            visual_request(
                db,
                episode.project_id,
                board,
                shot,
                content,
                geometry,
                image,
                None,
                shot.duration_ms,
                run_id=run.id,
            )
        except DomainError as error:
            raise service_failure(error, "IMAGE", actor, image) from error
        if needs_motion:
            motion_shots.append(shot)
    if motion_shots:
        video = frozen_media_service(db, settings, run, episode.project_id, board.id, "VIDEO")
        try:
            for shot in motion_shots:
                motion_spec(video, "镜头制作能力检查", shot, geometry, shot.duration_ms)
        except DomainError as error:
            raise service_failure(error, "VIDEO", actor, video) from error


def visual_job_failure(db: Session, job: GenerationJob, error: DomainError) -> ShortDramaFailure:
    try:
        service = selection_for_job(db, job)
    except DomainError:
        service = None
    return service_failure(
        error,
        job.task_type,
        job.created_by,
        service,
        task=ShortDramaTask(id=job.id, family="GENERATION"),
    )


def failed_media(db: Session, job: GenerationJob) -> ShortDramaFailure:
    receipt = latest_media_receipt(db, job)
    receipt_code = receipt.error_code if receipt else None
    operation_code = db.scalar(
        select(GenerationAttempt.error_code).where(
            GenerationAttempt.job_id == job.id,
            GenerationAttempt.attempt_no == job.attempt_count,
        )
    )
    code = media_failure_code(receipt_code, operation_code) or "SHORT_DRAMA_VISUAL_FAILED"
    if code == "ACCOUNT_BALANCE_INSUFFICIENT":
        error = DomainError(code, "账户余额不足", 402)
    else:
        error = DomainError(code, "镜头媒体任务未能生成可交付结果", 409)
    return visual_job_failure(db, job, error)


def visual_reconciliation(
    db: Session, run: WorkflowRun, storyboard_id: UUID
) -> ShortDramaFailure | None:
    job = db.scalar(
        select(GenerationJob)
        .join(VersionBinding, VersionBinding.resource_id == GenerationJob.id)
        .join(DependencyManifest, DependencyManifest.id == GenerationJob.input_manifest_id)
        .where(
            VersionBinding.project_id == GenerationJob.project_id,
            VersionBinding.resource_type == MEDIA_SCOPE,
            VersionBinding.snapshot_json["run_id"].as_string() == str(run.id),
            GenerationJob.episode_id == run.episode_id,
            GenerationJob.task_type.in_({"IMAGE", "VIDEO"}),
            GenerationJob.status.in_(UNCERTAIN_STATUSES - {"MANUAL_REVIEW"}),
            GenerationJob.locally_cleared_at.is_(None),
            or_(
                DependencyManifest.snapshot_json["context"]["continuity_review"][
                    "storyboard_id"
                ].as_string()
                == str(storyboard_id),
                GenerationJob.id.in_(
                    select(VersionBinding.resource_id)
                    .where(
                        VersionBinding.resource_type == SHORT_DRAMA_PORTRAIT_JOB,
                        VersionBinding.snapshot_json["run_id"].as_string() == str(run.id),
                        VersionBinding.snapshot_json["storyboard_id"].as_string()
                        == str(storyboard_id),
                    )
                    .correlate(None)
                ),
            ),
        )
        .order_by(GenerationJob.created_at, GenerationJob.id)
        .limit(1)
    )
    if job is not None:
        return visual_job_failure(
            db,
            job,
            DomainError("SHORT_DRAMA_VISUAL_RESULT_UNKNOWN", "请先对账原媒体订单", 409),
        )
    return None


def newest_candidate(db: Session, job: GenerationJob) -> GenerationCandidate | None:
    return db.scalar(
        select(GenerationCandidate)
        .where(GenerationCandidate.job_id == job.id, GenerationCandidate.source == "GENERATED")
        .order_by(GenerationCandidate.created_at.desc(), GenerationCandidate.id)
        .limit(1)
    )


def automatic_acceptance(
    db: Session,
    episode: Episode,
    shot: Shot,
    version: AssetVersion,
    run_id: UUID,
    trim: VideoTrim | None,
    duration_ms: int,
) -> MediaAcceptance:
    """Rebuild the exact selection from immutable checks, rights and the producer grant."""
    from app.application.short_drama import require_exact_inputs
    from app.application.short_drama_delivery import require_run_authorization

    invalid = DomainError("SHORT_DRAMA_VISUAL_SCOPE", "镜头自动验收与本次制作证据不一致", 409)
    run = db.get(WorkflowRun, run_id)
    if run is None or run.episode_id != episode.id or shot.status != "APPROVED":
        raise invalid
    _, actor, grant = require_run_authorization(db, run, read_only=True)
    script = require_exact_inputs(db, episode, grant)
    board = db.get(Storyboard, shot.storyboard_id)
    rights = find_binding(db, episode.project_id, VISUAL_RIGHTS, version.id)
    if board is None or board.script_version_id != script.id or rights is None:
        raise invalid
    evidence = rights.snapshot_json
    fallback = evidence.get("purpose") == "VIDEO_FIRST_FRAME"
    task = "VIDEO" if fallback or trim else "IMAGE"
    key = uuid5(run_id, f"visual:{shot.id}:{task}")
    receipt = find_binding(db, episode.project_id, SHOT_SELECTION, key)
    file = db.scalar(select(StoredFile).where(StoredFile.asset_version_id == version.id))
    target = {"storyboard_id": str(shot.storyboard_id), "shot_id": str(shot.id)}
    if (
        receipt is None
        or file is None
        or evidence.get("target") != target
        or evidence.get("purpose") not in {"VIDEO_FIRST_FRAME", "FINAL_SHOT"}
        or not visual_authorized(db, episode.project_id, version, file, run_id)
    ):
        raise invalid
    candidate_id = UUID(evidence["candidate_id"])
    candidate = db.get(GenerationCandidate, candidate_id)
    job = db.get(GenerationJob, candidate.job_id) if candidate else None
    if (
        job is None
        or job.created_by != actor
        or job.status != "SUCCEEDED"
        or job.task_type != ("VIDEO" if trim else "IMAGE")
        or require_manifest(db, episode.project_id, job.input_manifest_id)
        .snapshot_json["context"]
        .get("continuity_review")
        != target
    ):
        raise invalid
    check = (
        require_video_candidate_media_check(db, episode.project_id, candidate_id)
        if trim
        else require_candidate_media_check(db, episode.project_id, candidate_id)
    )
    selection = ShotSelection(shot_id=shot.id, asset_version_id=version.id, video=trim)
    record = receipt.snapshot_json
    if record != {
        "run_id": str(run_id),
        "storyboard_id": str(shot.storyboard_id),
        "selection": selection.model_dump(mode="json"),
        "duration_ms": duration_ms,
        "job_id": str(job.id),
        "candidate_id": str(candidate_id),
        "media_check_sha256": digest(check.model_dump(mode="json")),
        "authorization_sha256": digest(grant),
        "fallback": fallback,
    }:
        raise invalid
    content = read_shot_content(shot.content_json)
    performance = getattr(content, "performance", None)
    required = bool(
        (performance and performance.motion_requirement == "dynamic_required")
        or (content.motion and content.motion.start != content.motion.end)
    )
    return MediaAcceptance(
        run_id=run.id,
        candidate_id=candidate_id,
        selection_sha256=digest(record),
        fallback=fallback,
        preview_only=required and fallback,
    )


def accept_visual_version(db: Session, version: AssetVersion, asset: VisualAsset) -> None:
    if version.status == "DRAFT":
        version.status = next_status(
            version.status, "READY_FOR_REVIEW", version.archived_from_status
        )
        version.revision += 1
    if version.status == "READY_FOR_REVIEW":
        version.status = next_status(version.status, "APPROVED", version.archived_from_status)
        version.revision += 1
    if asset.current_version_id is None:
        asset.current_version_id = version.id
        asset.revision += 1
        asset.lock_version += 1
    db.flush()


def accept_portrait(
    db: Session,
    run: WorkflowRun,
    shot: Shot,
    design: dict,
    candidate: GenerationCandidate,
    version: AssetVersion,
    file: StoredFile,
) -> None:
    asset = db.get(VisualAsset, version.asset_id, populate_existing=True)
    if (
        not asset
        or asset.asset_type != "CHARACTER"
        or asset.project_id != candidate.project_id
        or asset.status in {"ARCHIVED", "REJECTED", "STALE", "LOCKED"}
        or asset.current_version_id not in {None, version.id}
        or version.status not in {"DRAFT", "READY_FOR_REVIEW"}
        or portrait_candidate(db, candidate.project_id, version)
        != portrait_origin(run, shot, design)
    ):
        raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "角色定妆候选与本次制作不一致", 409)
    bind_visual_rights(db, run, shot, candidate, version, file, purpose="PORTRAIT")
    accept_visual_version(db, version, asset)
    freeze_portrait(db, candidate.project_id, run, shot, design, version, generated=True)
    audit(
        db,
        candidate.project_id,
        run.input_json["created_by"],
        "short_drama.portrait_selected",
        version.id,
        {
            "run_id": str(run.id),
            "candidate_id": str(candidate.id),
            "character": design["character"],
        },
    )


def commit_visual(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    episode: Episode,
    shot: Shot,
    job: GenerationJob,
    candidate: GenerationCandidate,
    version: AssetVersion,
    effective_ms: int,
    *,
    fallback: bool = False,
) -> ShotSelection:
    actor = run.input_json["created_by"]
    video = job.task_type == "VIDEO"
    asset = db.get(VisualAsset, version.asset_id, populate_existing=True)
    if (
        asset is None
        or asset.project_id != episode.project_id
        or asset.status in {"ARCHIVED", "STALE", "REJECTED"}
        or asset.current_version_id not in (None, version.id)
        or version.stale
        or job.target_asset_id is not None
    ):
        raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "候选当前状态无法安全选用", 409)
    file = db.scalar(select(StoredFile).where(StoredFile.asset_version_id == version.id))
    if file is None:
        raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "候选文件与精确媒体版本不一致", 409)
    if not fallback:
        bind_visual_rights(db, run, shot, candidate, version, file, purpose="FINAL_SHOT")
    if video:
        check = require_video_candidate_media_check(db, episode.project_id, candidate.id)
        assert check.video is not None
        effective_ms = max(effective_ms, check.video.duration_ms)
        check_hash = digest(check.model_dump(mode="json"))
    else:
        image_check = require_candidate_media_check(db, episode.project_id, candidate.id)
        check_hash = digest(image_check.model_dump(mode="json"))
    accept_visual_version(db, version, asset)
    selection = ShotSelection(
        shot_id=shot.id,
        asset_version_id=version.id,
        video=VideoTrim(duration_ms=effective_ms) if video else None,
    )
    task = "VIDEO" if video or fallback else "IMAGE"
    key = uuid5(run.id, f"visual:{shot.id}:{task}")
    bind(
        db,
        episode.project_id,
        SHOT_SELECTION,
        key,
        {
            "run_id": str(run.id),
            "storyboard_id": str(shot.storyboard_id),
            "selection": selection.model_dump(mode="json"),
            "job_id": str(job.id),
            "candidate_id": str(candidate.id),
            "media_check_sha256": check_hash,
            "duration_ms": effective_ms,
            "fallback": fallback,
            "authorization_sha256": digest(run.input_json["short_drama"]),
        },
    )
    clip = selected_clip_facts(
        db,
        episode,
        shot,
        version.id,
        0,
        effective_ms,
        trim=selection.video,
        automatic_run_id=run.id,
    )
    # Video acceptance already binds the full import probe to the exact file.
    # Verify its bytes during delivery, outside the model gateway transaction.
    if clip.video is None:
        verify_visual_object(db, settings, episode, clip, actor)
    audit(
        db,
        episode.project_id,
        actor,
        "short_drama.visual_selected",
        version.id,
        {
            "run_id": str(run.id),
            "shot_id": str(shot.id),
            "candidate_id": str(candidate.id),
            "fallback": fallback,
        },
    )
    return selection


def advance_shot(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    episode: Episode,
    board: Storyboard,
    shot: Shot,
    content: ShotContent,
    geometry: RenderOutputProfile,
    *,
    effective_ms: int,
    first_frame: UUID | None = None,
    prepare_frame: bool = False,
    dialogue_ms: int | None = None,
    reference_frame: UUID | None = None,
    style_sample: UUID | None = None,
    tail_video: UUID | None = None,
    capture_tail: bool = False,
    review_frame: bool = False,
    portrait: dict | None = None,
    portraits: Mapping[UUID, UUID] | None = None,
) -> ShotSelection | None:
    task = "VIDEO" if first_frame is not None else "IMAGE"
    identity = (
        portrait_id(run.id, board.id, portrait)
        if portrait
        else uuid5(run.id, f"visual:{shot.id}:{task}")
    )
    label = f"角色 {portrait['character']} 的定妆图" if portrait else f"镜头 {shot.shot_no}"
    minimum_ms = dialogue_ms or effective_ms
    if receipt := find_binding(db, episode.project_id, SHOT_SELECTION, identity):
        record = receipt.snapshot_json
        selection = ShotSelection.model_validate(record["selection"])
        if (
            record["run_id"] != str(run.id)
            or record["storyboard_id"] != str(board.id)
            or selection.shot_id != shot.id
            or record["authorization_sha256"] != digest(run.input_json["short_drama"])
        ):
            raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "镜头选用记录不属于本次短剧制作", 409)
        if not prepare_frame:
            if selection.video is not None and selection.video.duration_ms < minimum_ms:
                raise DomainError(
                    "SHORT_DRAMA_AUDIO_DURATION",
                    f"镜头 {shot.shot_no} 的配音无法放入画面时长",
                    409,
                )
            selected_clip_facts(
                db,
                episode,
                shot,
                selection.asset_version_id,
                0,
                selection.video.duration_ms if selection.video else effective_ms,
                trim=selection.video,
                automatic_run_id=run.id if record.get("media_check_sha256") else None,
            )
        else:
            frame, _ = exact_version(db, episode.project_id, selection.asset_version_id)
            if not production_first_frame(
                db,
                episode.project_id,
                frame,
                run.id,
                {"storyboard_id": str(board.id), "shot_id": str(shot.id)},
            ):
                raise DomainError("SHORT_DRAMA_FRAME_INVALID", "镜头首帧授权已失效", 409)
        return selection
    correction = None
    correction_details = ""
    requires_recheck = False
    attempts = MAX_PORTRAIT_GENERATIONS if portrait else MAX_GENERATIONS
    for index in range(attempts):
        key = str(uuid5(identity, f"generation:{index}"))
        job = db.scalar(
            select(GenerationJob).where(
                GenerationJob.project_id == episode.project_id, GenerationJob.idempotency_key == key
            )
        )
        if job is None:
            actor = run.input_json["created_by"]
            service = frozen_media_service(db, settings, run, episode.project_id, board.id, task)
            try:
                if portrait:
                    project = db.get(Project, episode.project_id)
                    assert project is not None
                    payload = portrait_request(
                        service,
                        board,
                        production_style(db, project, run.id),
                        portrait,
                        correction,
                        correction_details,
                    )
                else:
                    payload = visual_request(
                        db,
                        episode.project_id,
                        board,
                        shot,
                        content,
                        geometry,
                        service,
                        first_frame,
                        effective_ms,
                        reference_frame=reference_frame,
                        style_sample=style_sample,
                        run_id=run.id,
                        correction=correction,
                        correction_details=correction_details,
                        tail_video=tail_video,
                        capture_tail=capture_tail,
                        portraits=portraits,
                    )
            except DomainError as error:
                if first_frame is not None and error.code == "PROVIDER_DURATION_UNSUPPORTED":
                    break
                raise service_failure(error, task, actor, service) from error
            try:
                created = create_job(
                    db,
                    episode.project_id,
                    actor,
                    key,
                    payload,
                    frozen_service=service.private_snapshot(),
                    short_drama_run_id=run.id,
                    shot_video_requirement=ShotVideoRequirement(
                        width=720 if geometry.height > geometry.width else 1280,
                        height=1280 if geometry.height > geometry.width else 720,
                        duration_ms=minimum_ms,
                    )
                    if task == "VIDEO"
                    else None,
                    execution_policy=settings.media_execution_policy,
                )
                if portrait:
                    bind(
                        db,
                        episode.project_id,
                        SHORT_DRAMA_PORTRAIT_JOB,
                        created.id,
                        portrait_origin(run, shot, portrait),
                    )
            except DomainError as error:
                raise service_failure(error, task, actor, service) from error
            return None
        if portrait:
            marker = find_binding(db, episode.project_id, SHORT_DRAMA_PORTRAIT_JOB, job.id)
            if not marker or marker.snapshot_json != portrait_origin(run, shot, portrait):
                raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "定妆任务与角色身份不一致", 409)
        if root_for_job(db, job) != run or job.task_type != task:
            raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "媒体任务不属于本次镜头生产", 409)
        if job.locally_cleared_at is not None or job.status == "CANCELLED":
            raise visual_job_failure(
                db, job, DomainError("SHORT_DRAMA_VISUAL_CANCELLED", "镜头媒体任务已取消", 409)
            )
        if job.status == "MANUAL_REVIEW":
            # Reconciliation is exhausted. Never submit a second order of unknown cost.
            if first_frame is not None:
                break
            failure = visual_job_failure(
                db,
                job,
                DomainError("SHORT_DRAMA_VISUAL_RESULT_UNKNOWN", "镜头媒体调用结果无法确认", 409),
            )
            failure.detail = label
            raise failure
        if job.status in ACTIVE_STATUSES:
            return None
        # A failed replacement must not be diagnosed with the previous image's defect.
        correction, correction_details = None, ""
        if job.status == "FAILED":
            failure = failed_media(db, job)
            if first_frame is not None and failure.code == "PROVIDER_UNAVAILABLE":
                # The scheduler owns retries of an unavailable endpoint.
                break
            if failure.code in REGENERATE:
                continue
            raise failure
        local = import_for_job(db, job)
        if local is not None and local.state == "FAILED":
            if local.error_code in REGENERATE:
                continue
            failure = visual_job_failure(
                db,
                job,
                DomainError(local.error_code or "MEDIA_CHECK_REQUIRED", "镜头媒体归档失败", 409),
            )
            failure.detail = label
            raise failure
        candidate = newest_candidate(db, job)
        if candidate is None:
            return None
        if candidate.asset_version_id is None:
            if candidate.error_code in REGENERATE:
                continue
            raise visual_job_failure(
                db,
                job,
                DomainError(
                    candidate.error_code or "MEDIA_CHECK_REQUIRED",
                    f"镜头 {shot.shot_no} 的生成结果未通过媒体检查",
                    409,
                ),
            )
        version = db.get(AssetVersion, candidate.asset_version_id, populate_existing=True)
        if version is None or version.stale:
            raise DomainError("SHORT_DRAMA_VISUAL_SCOPE", "候选缺少有效的精确媒体版本", 409)
        if task == "IMAGE":
            check = require_candidate_media_check(db, episode.project_id, candidate.id)
            file = db.scalar(
                select(StoredFile).where(StoredFile.asset_version_id == candidate.asset_version_id)
            )
            if file is None or check.image is None:
                raise DomainError("SHORT_DRAMA_FRAME_INVALID", "镜头首帧未通过精确媒体检查", 409)
            receipt = find_binding(db, episode.project_id, SHORT_DRAMA_FRAME_CHECK, candidate.id)
            if receipt is None:
                data = asset_objects.read_object(
                    settings, episode.project_id, version.id, version.object_key, version.checksum
                )
                manifest = require_manifest(db, episode.project_id, job.input_manifest_id)
                output = manifest.snapshot_json["context"]["generation"]["output_spec"]
                with Image.open(BytesIO(data), formats=["PNG", "JPEG"]) as image:
                    defect = frame_defect(image, (output["width"], output["height"]))
                receipt = bind(
                    db,
                    episode.project_id,
                    SHORT_DRAMA_FRAME_CHECK,
                    candidate.id,
                    {"checksum": version.checksum, "run_id": str(run.id), "defect": defect},
                )
            if receipt.snapshot_json["checksum"] != version.checksum or receipt.snapshot_json[
                "run_id"
            ] != str(run.id):
                raise DomainError("SHORT_DRAMA_FRAME_INVALID", "首帧检查与候选不一致", 409)
            correction = receipt.snapshot_json["defect"]
            if correction:
                trash_discarded_candidate(db, episode.project_id, job.id, version)
                continue
            if review_frame or index:
                from app.application.short_drama_frame_review import review_status

                pending, difference = review_status(
                    db,
                    settings,
                    run,
                    shot,
                    candidate,
                    portrait_name=portrait["character"] if portrait else None,
                    requires_recheck=requires_recheck,
                )
                if pending:
                    return None
                if difference:
                    requires_recheck = requires_recheck or difference.requires_recheck
                    correction = difference.category
                    correction_details = difference.details
                    trash_discarded_candidate(db, episode.project_id, job.id, version)
                    continue
            if portrait:
                accept_portrait(db, run, shot, portrait, candidate, version, file)
                return None
            if not prepare_frame:
                return commit_visual(
                    db, settings, run, episode, shot, job, candidate, version, effective_ms
                )
            bind_visual_rights(db, run, shot, candidate, version, file, purpose="VIDEO_FIRST_FRAME")
            selection = ShotSelection(shot_id=shot.id, asset_version_id=version.id)
            bind(
                db,
                episode.project_id,
                SHOT_SELECTION,
                identity,
                {
                    "run_id": str(run.id),
                    "storyboard_id": str(board.id),
                    "selection": selection.model_dump(mode="json"),
                    "job_id": str(job.id),
                    "candidate_id": str(candidate.id),
                    "authorization_sha256": digest(run.input_json["short_drama"]),
                },
            )
            audit(
                db,
                episode.project_id,
                run.input_json["created_by"],
                "short_drama.first_frame_prepared",
                version.id,
                {"run_id": str(run.id), "shot_id": str(shot.id)},
            )
            return selection
        return commit_visual(db, settings, run, episode, shot, job, candidate, version, minimum_ms)
    if first_frame is not None:
        frame, _ = exact_version(db, episode.project_id, first_frame)
        target = {"storyboard_id": str(board.id), "shot_id": str(shot.id)}
        if not production_first_frame(db, episode.project_id, frame, run.id, target):
            raise DomainError("SHORT_DRAMA_FRAME_INVALID", "静帧兜底缺少本镜头的有效首帧", 409)
        source = db.scalar(
            select(GenerationCandidate).where(GenerationCandidate.asset_version_id == first_frame)
        )
        source_job = db.get(GenerationJob, source.job_id) if source else None
        if source is None or source_job is None:
            raise DomainError("SHORT_DRAMA_FRAME_INVALID", "静帧兜底缺少精确候选", 409)
        return commit_visual(
            db, settings, run, episode, shot, source_job, source, frame, effective_ms, fallback=True
        )
    assert job is not None
    reason = DEFECT_NAMES[correction] if correction else None
    if portrait and correction == "STORYBOARD_INTENT":
        reason = "定妆构图、形体或画风不符合设定"
    raise ShortDramaFailure(
        DomainError(
            "SHORT_DRAMA_VISUAL_RETRY_EXHAUSTED",
            f"{label} 的素材在允许次数内未通过媒体检查",
            409,
        ),
        service_kind=task,
        service_owner=run.input_json["created_by"],
        task=ShortDramaTask(id=job.id, family="GENERATION"),
        detail=f"{label} 在重试后仍未通过画面检查" + (f"（{reason}）" if reason else ""),
    )


def advance_short_drama_visuals(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    storyboard_id: UUID,
    *,
    shot_durations: Mapping[UUID, int] | None = None,
    dialogue_durations: Mapping[UUID, int] | None = None,
) -> list[ShotSelection] | None:
    episode, _, board, shots, geometry = authorized_visual_board(db, run, storyboard_id)
    durations = shot_durations or {}
    image_service = frozen_media_service(db, settings, run, episode.project_id, board.id, "IMAGE")
    image_caps = resolve_service_capabilities(image_service.configuration)
    chain_frames = image_caps.max_reference_images >= 1
    plan = shot_production_plan(db, board, shots)
    project = db.get(Project, episode.project_id)
    assert project is not None
    designs = production_style(db, project, run.id, board=board).get("designs", [])
    cast: dict[UUID, tuple[Shot, ShotContent, dict]] = {}
    for shot, content, _ in plan:
        for design in visible_designs(content, designs):
            if design["kind"] == "CHARACTER":
                cast.setdefault(portrait_id(run.id, board.id, design), (shot, content, design))
    portraits: dict[UUID, UUID] = {}
    for identity, (shot, content, design) in cast.items():
        selected = selected_portrait(db, episode.project_id, run, board, shot, design)
        if selected is None:
            advance_shot(
                db,
                settings,
                run,
                episode,
                board,
                shot,
                content,
                geometry,
                effective_ms=shot.duration_ms,
                review_frame=True,
                portrait=design,
            )
            selected = selected_portrait(db, episode.project_id, run, board, shot, design)
        if selected is not None:
            portraits[identity] = selected
    if len(portraits) < len(cast):
        return None
    dependencies = {
        i
        for i in range(1, len(plan))
        if chain_frames and connects_motion(plan[i - 1][1], plan[i][1])
    }
    frames: dict[int, UUID] = {}
    results: dict[int, ShotSelection] = {}
    seen_characters: set[str] = set()
    anchor = 0
    for i, (shot, content, needs_motion) in enumerate(plan):
        performance = getattr(content, "performance", None)
        if (
            not i
            or plan[i - 1][1].scene_no != content.scene_no
            or plan[i - 1][1].transition_out not in {"cut", "none"}
            or (performance and performance.continuity_mode == "ellipsis")
            or (content.motion and content.motion.continuity_mode != "continuous")
        ):
            anchor = i
        review_frame = (
            bool(designs)
            or i == anchor
            or bool(set(content.characters) - seen_characters)
            or i in dependencies
            or i + 1 in dependencies
        )
        seen_characters.update(content.characters)
        reference_frame = tail_video = None
        if chain_frames and i != anchor:
            source = i - 1 if i in dependencies or performance is None else anchor
            if i in dependencies:
                if source not in results:
                    continue
                previous = results[source]
                if previous.video and find_binding(
                    db, episode.project_id, SHORT_DRAMA_TAIL, previous.asset_version_id
                ):
                    tail_video = previous.asset_version_id
            source_cast = set(plan[source][1].characters)
            if (
                tail_video
                or not source_cast
                or source_cast.intersection(content.characters)
                or performance is None
            ):
                reference_frame = frames.get(source)
                if reference_frame is None:
                    continue
        # Reuse an already checked opening without serializing independent scenes.
        style_sample = frames.get(0) if chain_frames and anchor > 0 else None
        effective_ms = durations.get(shot.id, shot.duration_ms)
        selection = advance_shot(
            db,
            settings,
            run,
            episode,
            board,
            shot,
            content,
            geometry,
            effective_ms=effective_ms,
            prepare_frame=needs_motion,
            reference_frame=reference_frame,
            style_sample=style_sample,
            tail_video=tail_video,
            review_frame=review_frame,
            portraits=portraits,
        )
        if selection is None:
            continue
        frames[i] = selection.asset_version_id
        if not needs_motion:
            results[i] = selection
            continue
        # A continuous take needs the preceding video end pose before we can check its opening.
        if i + 1 in dependencies:
            selection = advance_shot(
                db,
                settings,
                run,
                episode,
                board,
                shot,
                content,
                geometry,
                effective_ms=effective_ms,
                first_frame=frames[i],
                capture_tail=True,
                dialogue_ms=(dialogue_durations or {}).get(shot.id),
            )
            if selection is not None:
                results[i] = selection
    # All independent openings must agree with the same frozen cast before video spending.
    if portraits and len(frames) != len(plan):
        return None
    for i, frame_id in frames.items():
        shot, content, needs_motion = plan[i]
        if not needs_motion or i + 1 in dependencies:
            continue
        selection = advance_shot(
            db,
            settings,
            run,
            episode,
            board,
            shot,
            content,
            geometry,
            effective_ms=durations.get(shot.id, shot.duration_ms),
            first_frame=frame_id,
            dialogue_ms=(dialogue_durations or {}).get(shot.id),
        )
        if selection is not None:
            results[i] = selection
    return [results[i] for i in range(len(plan))] if len(results) == len(shots) else None
