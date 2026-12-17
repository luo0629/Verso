"""Bind art decisions to successful actions of their own persistent operation."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.agent_tools import AgentToolRejection
from app.application.art_proposals import visual_version_sha256
from app.application.art_protection import compare_art_proposal
from app.application.art_research_assets import DIRECTORY_KINDS, read_reference
from app.application.director_research import approved_input
from app.application.media_trash import visible_asset
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_model import AgentModelRequest, AgentUserMessage
from app.domain.art_direction import (
    COMPARISON_TOOL,
    DIRECTION_VERSION,
    ArtDirectionDraft,
    ArtDirectionResult,
    ArtDirectionSeed,
    ArtEvidence,
    CompareArtResult,
)
from app.domain.art_proposals import ExistingAssetTarget, VersionArtSource, VisualBibleConcept
from app.domain.art_protection import ArtComparison
from app.domain.art_research import InvestigateArtResult
from app.domain.character_names import canonical_name
from app.domain.context import ContextLimits
from app.domain.versions import digest
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.models import VisualAsset, VisualBibleVersion, WorkflowRun


def operation_sha256(run_id: UUID, *, db: Session | None = None) -> str:
    from app.domain.art_concepts import CONCEPT_DIRECTION_VERSION

    run = db.get(WorkflowRun, run_id) if db is not None else None
    concept = run is not None and run.input_json.get("art_direction", {}).get("concept") is not None
    from app.domain.director_collaboration import OPINION_VERSION
    from app.domain.director_creation import COLLABORATIVE_DIRECTOR_VERSIONS

    opinion = run is not None and run.workflow_version in COLLABORATIVE_DIRECTOR_VERSIONS
    return digest(
        {
            "run": str(run_id),
            "stage": "storyboard",
            "operation": OPINION_VERSION
            if opinion
            else CONCEPT_DIRECTION_VERSION
            if concept
            else DIRECTION_VERSION,
        }
    )


def find_direction_loop(db: Session, run_id: UUID) -> AgentLoop | None:
    return db.scalar(
        select(AgentLoop).where(
            AgentLoop.run_id == run_id,
            AgentLoop.operation_sha256 == operation_sha256(run_id, db=db),
        )
    )


def direction_loop(db: Session, run_id: UUID) -> tuple[AgentLoop, ArtDirectionSeed]:
    loop = find_direction_loop(db, run_id)
    if loop is None:
        raise DomainError("ART_DIRECTION_INVALID", "美术比较须属于原持久决策循环", 409)
    request = AgentModelRequest.model_validate(loop.seed_json)
    first = request.messages[0]
    assert isinstance(first, AgentUserMessage)
    return loop, ArtDirectionSeed.model_validate(first.data)


def _materials(actions: list[AgentLoopAction]) -> tuple[dict[str, dict], set[UUID]]:
    observed: dict[str, dict] = {}
    seen_images: set[UUID] = set()
    for action in actions:
        if action.result_json is None:
            continue
        if action.kind == "MODEL":
            request = AgentModelRequest.model_validate(action.request_json["request"])
            seen_images.update(request.image_ids())
        elif (
            action.kind == "TOOL"
            and action.request_json.get("tool_name") in {"investigate_art", "observe_art_concepts"}
            and action.result_json.get("status") == "SUCCEEDED"
        ):
            from app.domain.art_concepts import ArtConceptObserved

            model = (
                ArtConceptObserved
                if action.request_json["tool_name"] == "observe_art_concepts"
                else InvestigateArtResult
            )
            result = model.model_validate(action.result_json["result"])
            for material in result.materials:
                evidence = ArtEvidence.model_validate(material.model_dump(exclude={"content"}))
                observed[evidence.model_dump_json()] = material.content
    return observed, seen_images


def _name_key(kind: str, name: str) -> tuple[str, str]:
    return kind, canonical_name(name) if kind == "CHARACTER" else name.strip().casefold()


def _directory_names(db: Session, project_id: UUID) -> dict[tuple[str, str], list[UUID]]:
    rows = db.execute(
        select(VisualAsset.asset_type, VisualAsset.name, VisualAsset.id)
        .where(
            VisualAsset.project_id == project_id,
            VisualAsset.asset_type.in_(DIRECTORY_KINDS),
            visible_asset(VisualAsset.id),
            VisualAsset.status.not_in(["ARCHIVED", "REJECTED", "STALE"]),
        )
        .order_by(VisualAsset.id)
    )
    names: dict[tuple[str, str], list[UUID]] = {}
    for kind, name, asset_id in rows:
        names.setdefault(_name_key(kind, name), []).append(asset_id)
    return names


def validate_draft(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    actor: str,
    draft: ArtDirectionDraft,
) -> ArtComparison:
    loop, seed = direction_loop(db, run.id)
    script, trace = approved_input(db, run, actor, settings)
    proposal = draft.proposal
    if (
        seed.script_version_id != script.id
        or seed.script_sha256 != digest(script.content_json)
        or proposal.project_id != seed.project_id
        or proposal.episode_id != seed.episode_id
        or proposal.origin != "AGENT"
        or proposal.visual_goal != seed.task.visual_goal
        or not set(seed.task.constraints) <= set(proposal.constraints)
    ):
        raise DomainError("ART_DIRECTION_SCOPE", "美术提案不能更换冻结目标、约束、剧本或范围", 422)
    if proposal.questions:
        raise DomainError("ART_CLARIFICATION_REQUIRED", "未决问题须先通过原运行请求人工澄清", 422)
    actions = list(db.scalars(select(AgentLoopAction).where(AgentLoopAction.loop_id == loop.id)))
    observed, seen_images = _materials(actions)
    if not {item.model_dump_json() for item in draft.evidence} <= observed.keys():
        raise DomainError("ART_EVIDENCE_INVALID", "美术提案只能引用本循环实际成功调查的材料", 422)
    selected = [(item, observed[item.model_dump_json()]) for item in draft.evidence]
    if not {"VISUAL", "MODEL"} <= {item.source_kind for item, _ in selected} or not any(
        item.source_kind == "MODEL" and content["usable_for_art"] for item, content in selected
    ):
        raise DomainError("ART_EVIDENCE_REQUIRED", "提案缺少完整规范或可用多模态模型能力证据", 422)
    directories = {
        item.source_id: content for item, content in selected if item.source_kind == "DIRECTORY"
    }
    if not set(seed.task.target_asset_ids) <= directories.keys():
        raise DomainError("ART_EVIDENCE_REQUIRED", "须先调查全部指定资产的精确目录与锁定基准", 422)
    allowed_sources = {("SCRIPT", script.id, seed.script_sha256)}
    for item, content in selected:
        if item.source_kind == "ASSET":
            allowed_sources.add(("ASSET_VERSION", item.source_id, content["checksum"]))
        elif item.source_kind == "VISUAL":
            bible_id = content["global"]["style"]["version_id"]
            if bible_id:
                bible = db.get(VisualBibleVersion, UUID(bible_id))
                assert bible is not None
                allowed_sources.add(("VISUAL_BIBLE", bible.id, visual_version_sha256(bible)))
    required_sources = {item for item in allowed_sources if item[0] != "ASSET_VERSION"}
    declared_sources = {
        (source.resource_type, source.resource_id, source.content_sha256)
        for source in proposal.sources
        if isinstance(source, VersionArtSource)
    }
    if not required_sources <= declared_sources or any(
        not isinstance(source, VersionArtSource)
        or (source.resource_type, source.resource_id, source.content_sha256) not in allowed_sources
        for source in proposal.sources
    ):
        raise DomainError(
            "ART_EVIDENCE_INVALID", "提案来源须为冻结剧本或本轮实际读取的精确版本", 422
        )
    directory_names = _directory_names(db, proposal.project_id)
    for option in proposal.options:
        seen_new: set[tuple[str, str]] = set()
        for design in option.designs:
            if isinstance(design, VisualBibleConcept):
                continue
            if isinstance(design.target, ExistingAssetTarget):
                if (
                    seed.task.target_asset_ids
                    and design.target.asset_id not in seed.task.target_asset_ids
                ):
                    raise DomainError("ART_DIRECTION_SCOPE", "不能修改指定范围外的资产", 422)
                directory = directories.get(design.target.asset_id)
                if (
                    directory is None
                    or not directory["allowed_for_episode"]
                    or directory["baseline"] != design.target.model_dump(mode="json")
                ):
                    raise DomainError(
                        "ART_EVIDENCE_INVALID", "修改目标须绑定实际调查的目录基准", 422
                    )
                continue
            key = _name_key(design.kind, design.name)
            if key in seen_new:
                raise AgentToolRejection(
                    "ART_DUPLICATE_ASSET_NAME",
                    f"同一方案内不能重复新建同名资产「{design.name}」",
                    422,
                    guidance="同一方案内不能重复新建同名资产",
                )
            seen_new.add(key)
            if matches := directory_names.get(key):
                ids = ", ".join(str(asset_id) for asset_id in matches[:3])
                reuse = (
                    f"（asset_id={ids}），请先用 investigate_art 调查该目录并沿用 "
                    "ExistingAssetTarget，不要重复新建同名资产"
                )
                raise AgentToolRejection(
                    "ART_DUPLICATE_ASSET_NAME",
                    f"项目目录已存在同名可用资产「{design.name}」{reuse}",
                    409,
                    guidance=f"项目目录已存在同名可用资产{reuse}",
                )
    materials = {
        item.source_id: content for item, content in selected if item.source_kind == "ASSET"
    }
    limits = ContextLimits.model_validate(trace["task_context"]["limits"])
    for reference in proposal.references:
        reference_content = materials.get(reference.asset.asset_version_id)
        if reference.usage == "COMPARISON" and run.input_json.get("art_direction", {}).get(
            "concept"
        ):
            from app.application.art_concept_assets import read_concept_reference

            if (
                reference_content is None
                or reference_content["asset_id"] != str(reference.asset.asset_id)
                or UUID(reference_content["image"]["file_id"]) not in seen_images
            ):
                raise DomainError("ART_EVIDENCE_REQUIRED", "概念图比较须实际查看本轮原图", 422)
            read_concept_reference(db, settings, run.id, reference.asset.asset_version_id)
            continue
        if (
            reference_content is None
            or reference.usage != "APPROVED_REFERENCE"
            or reference_content["asset_id"] != str(reference.asset.asset_id)
            or reference_content["rights_status"] != "CONFIRMED"
            or UUID(reference_content["image"]["file_id"]) not in seen_images
        ):
            raise DomainError("ART_EVIDENCE_REQUIRED", "参考须为本轮实际查看的已批准授权图片", 422)
        fresh = read_reference(
            db, settings, seed.project_id, seed.episode_id, reference.asset.asset_version_id, limits
        )
        if fresh.reason:
            raise DomainError("ART_EVIDENCE_REQUIRED", "参考的授权、使用范围或原图已不可用", 409)
    manifest_by_version = {
        item.source_id: item.manifest_id for item in draft.evidence if item.source_kind == "ASSET"
    }
    references = {ref.reference_id: ref for ref in proposal.references}
    for assessment in draft.assessments:
        required = {
            manifest_by_version[references[key].asset.asset_version_id]
            for key in assessment.reference_ids
        }
        if not required <= set(assessment.evidence_manifest_ids):
            raise DomainError("ART_EVIDENCE_REQUIRED", "方案比较须列出实际参考图片的取证回执", 422)
    if len(proposal.references) < seed.task.minimum_reference_images:
        raise DomainError("ART_EVIDENCE_REQUIRED", "必要参考图片不足，须请求补充证据", 422)
    return compare_art_proposal(db, proposal, actor)


def validate_delivery(
    db: Session, settings: Settings, run: WorkflowRun, actor: str, result: ArtDirectionResult
) -> ArtComparison:
    comparison = validate_draft(db, settings, run, actor, result.draft)
    if run.input_json.get("art_direction", {}).get("concept"):
        from app.application.art_concepts import validate_concept_delivery

        validate_concept_delivery(db, run.id, result.draft)
    loop, _ = direction_loop(db, run.id)
    if recorded_comparison(db, loop, result) != comparison:
        raise DomainError("ART_COMPARISON_REQUIRED", "当前设计与原比较回执不一致，须重新比较", 422)
    return comparison


def recorded_comparison(db: Session, loop: AgentLoop, result: ArtDirectionResult) -> ArtComparison:
    """Read the original option order and protections without changing the frozen draft."""
    draft_sha256 = digest(result.draft.model_dump(mode="json"))
    for action in db.scalars(select(AgentLoopAction).where(AgentLoopAction.loop_id == loop.id)):
        if (
            action.kind == "TOOL"
            and action.request_json.get("tool_name") == COMPARISON_TOOL
            and action.result_json
            and action.result_json.get("status") == "SUCCEEDED"
        ):
            receipt = CompareArtResult.model_validate(action.result_json["result"])
            if (
                receipt.draft_sha256 == draft_sha256
                and receipt.comparison.comparison_sha256 == result.comparison_sha256
                and digest(
                    receipt.comparison.model_dump(mode="json", exclude={"comparison_sha256"})
                )
                == result.comparison_sha256
            ):
                return receipt.comparison
    raise DomainError(
        "ART_COMPARISON_REQUIRED", "最终提案须匹配本循环真实比较回执，修改后须重新比较", 422
    )
