"""Freeze a cast's exact image choices within one authorized production."""

import re
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.art_research_assets import allowed_for_episode, usable_directory
from app.application.dependencies import exact_version
from app.application.media_services import MediaSelection, resolve_service_capabilities
from app.application.production_versions import bind, find_binding
from app.application.short_drama_budget import root_for_job
from app.application.shot_references import approved_image, design_image
from app.core.errors import DomainError
from app.domain.continuity_research import MAX_REVIEW_REFERENCES
from app.domain.generation_requests import GenerationCreate
from app.domain.short_drama_prompts import clean, clean_design, frame_negative, frame_style
from app.domain.versions import SHORT_DRAMA_PORTRAIT, SHORT_DRAMA_PORTRAIT_JOB, digest
from app.persistence.models import (
    AssetVersion,
    GenerationJob,
    Shot,
    Storyboard,
    VersionBinding,
    WorkflowRun,
)

_ANATOMICAL_SIDE = re.compile(r"([左右])[耳袖肩手眼额侧分收眉脸臂腕腿脚]")
FRONT_MIRROR_HINT = "正面朝向镜头时，角色右侧位于画面左侧，角色左侧位于画面右侧。"


def anatomical_sides(text: str) -> set[str]:
    return set(_ANATOMICAL_SIDE.findall(text))


def portrait_id(run_id: UUID, board_id: UUID, design: dict) -> UUID:
    role = design.get("asset_id") or design.get("role_id") or design["version_id"]
    return uuid5(run_id, f"portrait:{board_id}:{role}")


def portrait_origin(run: WorkflowRun, shot: Shot, design: dict) -> dict:
    return {
        "run_id": str(run.id),
        "storyboard_id": str(shot.storyboard_id),
        "shot_id": str(shot.id),
        "portrait_id": str(portrait_id(run.id, shot.storyboard_id, design)),
        "character": design["character"],
        "design_sha256": digest(
            {key: value for key, value in design.items() if key != "character"}
        ),
    }


def portrait_candidate(db: Session, project_id: UUID, version: AssetVersion) -> dict | None:
    """Only server-bound, production-owned candidates can use portrait review."""
    raw = version.metadata_json.get("generation_job_id")
    if not raw:
        return None
    try:
        job_id = UUID(str(raw))
    except ValueError:
        return None
    receipt = find_binding(db, project_id, SHORT_DRAMA_PORTRAIT_JOB, job_id)
    if receipt is None:
        return None
    job = db.get(GenerationJob, job_id)
    if (
        not job
        or job.project_id != project_id
        or job.target_type != "CHARACTER"
        or version.asset_id != uuid5(job_id, "candidate-asset")
    ):
        return None
    root = root_for_job(db, job)
    if root is None or receipt.snapshot_json["run_id"] != str(root.id):
        return None
    return receipt.snapshot_json


def portrait_request(
    service: MediaSelection,
    board: Storyboard,
    visual: dict,
    design: dict,
    correction: str | None,
    details: str,
) -> GenerationCreate:
    from app.application.short_drama_visuals import generation_spec

    drawn, style = frame_style(visual, portrait=True)
    design_text = clean_design(design["details"], drawn=drawn)
    width, height = resolve_service_capabilities(service.configuration).fit_size(720, 1280)
    blocks = [
        f"单幅角色定妆图。只画一个主体 {clean(design['character'], drawn=drawn)}，只出现一次。",
        "自然站姿或符合该物种的静止姿态，微侧正面，全身完整，顶端与脚下留少量空间。"
        "清楚展现脸型、发型、体态比例、服装层次、标志配饰或动物特征。柔和中性光，简洁浅灰背景，轻微落地阴影。",
        style,
        design_text,
        FRONT_MIRROR_HINT if anatomical_sides(design_text) else "",
        "固定造型只使用初始服饰。排除剧情动作、临时状态和后续事件。",
    ]
    context = {}
    if correction:
        guidance = {
            "CHARACTER_APPEARANCE": (
                "严格按角色设定的脸型五官、发型、初始服饰配色和标志配饰位置重绘。"
            ),
            "STORYBOARD_INTENT": "单幅全身定妆，保持指定画风和自然比例，主体从头到脚完整入画。",
            "FLAT": "主体与浅灰背景有明确明暗对比，轮廓清晰。",
            "PANELS": "单一主体居中，只呈现一个角度，背景连续。",
            "BORDER": "背景延伸至画幅四边，主体完整入画。",
            "ASPECT": "竖向全身构图，主体上下各留少量空间。",
        }
        context["continuity_context"] = "\n".join(filter(None, [guidance[correction], details]))
    return GenerationCreate(
        episode_id=board.episode_id,
        scheduling_mode="BATCH",
        target_type="CHARACTER",
        task_type="IMAGE",
        spec=generation_spec(
            service,
            "\n".join(filter(None, blocks)),
            {"width": width, "height": height, "format": "png"},
            context=context,
            negative_prompt=frame_negative(visual, drawn)
            + "，多人，三视图，多角度并列，设定表，色卡，肢体重复，截断脚部",
        ),
    )


def freeze_portrait(
    db: Session,
    project_id: UUID,
    run: WorkflowRun,
    shot: Shot,
    design: dict,
    version: AssetVersion,
    *,
    generated: bool,
) -> None:
    origin = portrait_origin(run, shot, design)
    bind(
        db,
        project_id,
        SHORT_DRAMA_PORTRAIT,
        UUID(origin["portrait_id"]),
        {
            **origin,
            "asset_version_id": str(version.id),
            "checksum": version.checksum,
            "generated": generated,
        },
    )


def selected_portrait(
    db: Session, project_id: UUID, run: WorkflowRun, board: Storyboard, shot: Shot, design: dict
) -> UUID | None:
    from app.application.short_drama_visuals import production_scene_reference

    identity = portrait_id(run.id, board.id, design)
    receipt = find_binding(db, project_id, SHORT_DRAMA_PORTRAIT, identity)
    if receipt is None:
        # Never change the source mid-generation, including when resuming an interrupted order.
        if db.scalar(
            select(GenerationJob.id).filter_by(
                project_id=project_id, idempotency_key=str(uuid5(identity, "generation:0"))
            )
        ):
            return None
        image_id = design_image(db, project_id, board, design)
        if image_id is None:
            return None
        version, _ = exact_version(db, project_id, image_id)
        freeze_portrait(db, project_id, run, shot, design, version, generated=False)
        return image_id
    record = receipt.snapshot_json
    version, asset = exact_version(db, project_id, UUID(record["asset_version_id"]))
    authorized = (
        production_scene_reference(db, project_id, version, run.id, board.id)
        if record["generated"]
        else approved_image(db, project_id, board, version.id)
    )
    if (
        not authorized
        or not usable_directory(asset)
        or not allowed_for_episode(asset, board.episode_id)
        or version.status not in {"APPROVED", "LOCKED"}
        or version.checksum != record["checksum"]
        or any(record[key] != value for key, value in portrait_origin(run, shot, design).items())
    ):
        raise DomainError(
            "SHORT_DRAMA_VISUAL_SCOPE", f"{design['character']} 的定妆图或本次授权已失效", 409
        )
    return version.id


def cast_comparisons(
    db: Session, project_id: UUID, run: WorkflowRun, shot: Shot, manifest: dict
) -> dict[str, str] | None:
    """Compare each returning character to its first checked appearance, also across cuts."""
    from app.application.short_drama_visuals import SHOT_SELECTION

    cast = manifest["context"]["generation"]["context"].get("cast_images", {})
    caps = (run.input_json.get("_text_service") or {}).get("agent_capabilities") or {}
    portraits = set(cast.values())
    # The investigation can request eight references. The image limit also counts the candidate.
    required = {
        item["source_asset_version_id"]
        for item in manifest["inputs"]
        if item["dependency_type"] != "CONTENT_DEPENDENCY"
    }
    capacity = min(
        MAX_REVIEW_REFERENCES - len(required), caps.get("max_input_images", 0) - len(portraits) - 1
    )
    if not cast or capacity <= 0:
        return {}

    bindings = db.scalars(
        select(VersionBinding).where(
            VersionBinding.project_id == project_id,
            VersionBinding.resource_type == SHORT_DRAMA_PORTRAIT,
            VersionBinding.snapshot_json["run_id"].as_string() == str(run.id),
            VersionBinding.snapshot_json["storyboard_id"].as_string() == str(shot.storyboard_id),
            VersionBinding.snapshot_json["asset_version_id"].as_string().in_(cast.values()),
        )
    )
    first_shots = {
        (row.snapshot_json["character"], row.snapshot_json["asset_version_id"]): UUID(
            row.snapshot_json["shot_id"]
        )
        for row in bindings
    }
    references: dict[str, str] = {}
    for name, image_id in cast.items():
        first_id = first_shots.get((name, image_id))
        if not first_id or first_id == shot.id:
            continue
        first = db.get(Shot, first_id)
        if (
            first is None
            or first.storyboard_id != shot.storyboard_id
            or first.shot_no >= shot.shot_no
        ):
            raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "定妆首镜与本次分镜不一致", 409)
        selection = find_binding(
            db, project_id, SHOT_SELECTION, uuid5(run.id, f"visual:{first.id}:IMAGE")
        )
        if not selection:
            return None
        references[name] = selection.snapshot_json["selection"]["asset_version_id"]
        if len(set(references.values())) >= capacity:
            break
    return references
