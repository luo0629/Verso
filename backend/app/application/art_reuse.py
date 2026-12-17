"""Exact no-change delivery for an authorized automatic short drama."""

from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.art_direction_evidence import (
    direction_loop,
    recorded_comparison,
    validate_delivery,
)
from app.application.art_research_assets import directory_snapshot
from app.application.visual_bible import snapshot
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_runtime import AgentLoopResult
from app.domain.art_direction import ArtDirectionResult, ArtDirectionSeed
from app.domain.art_generation import (
    DELIVERY_KEY,
    REUSE_KIND,
    ArtDeliveryInput,
    ArtDesignReuse,
    ReusedArtAsset,
)
from app.domain.art_proposals import ExistingAssetTarget, VisualBibleConcept
from app.domain.art_protection import ArtComparison
from app.domain.versions import digest
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.agent_loops import (
    AgentLoop,
    AgentLoopAction,
    AgentLoopDecision,
    AgentLoopQuestion,
)
from app.persistence.models import AssetVersion, Project, VisualAsset, WorkflowRun


def short_drama_art_parent(db: Session, run: WorkflowRun) -> WorkflowRun | None:
    control = db.get(AgentRunLimit, run.id)
    if run.workflow_type != "art_proposal" or control is None or control.parent_run_id is None:
        return None
    parent = db.get(WorkflowRun, control.parent_run_id)
    if (
        parent is None
        or parent.id != control.root_run_id
        or parent.workflow_type != "producer"
        or parent.input_json.get("short_drama") is None
    ):
        return None
    return parent


def require_short_drama_art_scope(
    db: Session, parent: WorkflowRun, loop: AgentLoop, seed: ArtDirectionSeed
) -> None:
    from app.application.short_drama_delivery import require_run_authorization

    episode, actor, specification = require_run_authorization(db, parent)
    if (
        episode.project_id != loop.project_id
        or episode.id != seed.episode_id
        or actor != loop.actor_id
        or specification["script_version_id"] != str(seed.script_version_id)
    ):
        raise DomainError("SHORT_DRAMA_PLAN_SCOPE", "美术交付须使用原定稿剧本和制作范围", 409)


def completed_art_direction(loop: AgentLoop) -> AgentLoopResult[ArtDirectionResult]:
    if loop.status != "COMPLETED" or loop.outcome_json is None:
        raise DomainError("ART_DELIVERY_NOT_READY", "美术决策尚未完整交付", 409)
    try:
        outcome = AgentLoopResult[ArtDirectionResult].model_validate(loop.outcome_json)
    except ValidationError as error:
        raise DomainError("ART_DELIVERY_INVALID", "美术决策结果不符合原合同", 409) from error
    if (
        outcome.status != "COMPLETED"
        or outcome.loop_id != loop.id
        or outcome.run_id != loop.run_id
        or outcome.project_id != loop.project_id
        or outcome.agent_name != "art_director"
        or outcome.stage != "storyboard"
        or outcome.input_sha256 != loop.input_sha256
        or outcome.result is None
    ):
        raise DomainError("ART_DELIVERY_INVALID", "美术决策结果与运行范围不一致", 409)
    return outcome


def _reused_asset(db: Session, target: ExistingAssetTarget, episode_id: UUID) -> ReusedArtAsset:
    asset = db.get(VisualAsset, target.asset_id, populate_existing=True)
    assert asset is not None  # The fresh comparison validated this exact target.
    directory = directory_snapshot(db, asset, episode_id)
    approved = directory["approved_design"]
    design_id = UUID(approved["version_id"]) if approved and approved["matches_directory"] else None
    version = (
        db.get(AssetVersion, target.current_version_id, populate_existing=True)
        if target.current_version_id
        else None
    )
    if (
        not directory["allowed_for_episode"]
        or (
            target.current_version_id is not None
            and (version is None or version.stale or version.status not in {"APPROVED", "LOCKED"})
        )
        or (version is None and design_id is None)
    ):
        raise DomainError("ART_REUSE_INCOMPLETE", "现有美术设计缺少适用的已批准版本", 409)
    return ReusedArtAsset(
        asset_id=asset.id,
        asset_version_id=version.id if version else None,
        asset_version_sha256=digest(
            {"checksum": version.checksum, "status": version.status, "revision": version.revision}
        )
        if version
        else None,
        approved_design_id=design_id,
    )


def capture_art_design_reuse(
    db: Session,
    parent: WorkflowRun,
    loop: AgentLoop,
    seed: ArtDirectionSeed,
    result: ArtDirectionResult,
    comparison: ArtComparison,
) -> ArtDesignReuse:
    require_short_drama_art_scope(db, parent, loop, seed)
    proposal = result.draft.proposal
    compared = comparison.automatic_option(proposal.preferred_option_id)
    if compared is None or compared.changes:
        raise DomainError("ART_REUSE_STALE", "选定方案已有实际变更，须重新比较并送审", 409)
    option_id = compared.option_id
    selected = next(option for option in proposal.options if option.option_id == option_id)
    unanswered = db.scalar(
        select(AgentLoopQuestion.id)
        .outerjoin(AgentLoopDecision, AgentLoopDecision.question_id == AgentLoopQuestion.id)
        .where(AgentLoopQuestion.loop_id == loop.id, AgentLoopDecision.id.is_(None))
        .limit(1)
    )
    if comparison.unresolved_question_ids or unanswered is not None:
        raise DomainError("ART_CLARIFICATION_REQUIRED", "美术设计仍有待澄清的问题", 409)
    project = db.get(Project, loop.project_id, populate_existing=True)
    assert project is not None
    visual = snapshot(db, project)
    visual_id = UUID(visual["version_id"]) if visual["version_id"] else None
    frozen_visual = seed.visual_bible_source
    if visual_id != (frozen_visual.resource_id if frozen_visual else None):
        raise DomainError("ART_REUSE_STALE", "当前视觉规范与原制作基准不一致", 409)
    assets = [
        _reused_asset(db, design.target, seed.episode_id)
        for design in selected.designs
        if not isinstance(design, VisualBibleConcept)
        and isinstance(design.target, ExistingAssetTarget)
    ]
    if not assets and (visual_id is None or not any(visual["fields"].values())):
        raise DomainError("ART_REUSE_INCOMPLETE", "缺少可以沿用的现有美术设计", 409)
    return ArtDesignReuse(
        receipt_id=uuid5(loop.id, DELIVERY_KEY),
        project_id=loop.project_id,
        episode_id=seed.episode_id,
        root_run_id=parent.id,
        run_id=loop.run_id,
        loop_id=loop.id,
        script_version_id=seed.script_version_id,
        option_id=option_id,
        direction_sha256=digest(result.model_dump(mode="json")),
        comparison_sha256=comparison.comparison_sha256,
        visual_bible_version_id=visual_id,
        visual_bible_sha256=digest(visual),
        asset_baselines=assets,
    )


def saved_art_design_reuse(db: Session, loop: AgentLoop, action: AgentLoopAction) -> ArtDesignReuse:
    try:
        receipt = ArtDesignReuse.model_validate(action.result_json)
        provenance = ArtDeliveryInput.model_validate(action.request_json)
    except ValidationError as error:
        raise DomainError("ART_DELIVERY_INVALID", "沿用美术设计的回执不符合原合同", 409) from error
    _, seed = direction_loop(db, loop.run_id)
    result = completed_art_direction(loop).result
    assert result is not None
    proposal = result.draft.proposal
    selected = recorded_comparison(db, loop, result).automatic_option(proposal.preferred_option_id)
    source = seed.visual_bible_source
    if (
        action.kind != REUSE_KIND
        or action.loop_id != loop.id
        or action.action_key != DELIVERY_KEY
        or action.id != uuid5(loop.id, DELIVERY_KEY)
        or receipt.receipt_id != action.id
        or receipt.run_id != loop.run_id
        or receipt.loop_id != loop.id
        or receipt.project_id != loop.project_id
        or receipt.episode_id != seed.episode_id
        or receipt.script_version_id != seed.script_version_id
        or selected is None
        or selected.changes
        or receipt.option_id != selected.option_id
        or receipt.visual_bible_version_id != (source.resource_id if source else None)
        or loop.request_sha256 != digest(loop.seed_json)
        or action.request_sha256 != digest(action.request_json)
        or provenance.seed != seed
        or provenance.input_sha256 != loop.input_sha256
        or provenance.agent_request_sha256 != loop.request_sha256
        or provenance.evidence != result.draft.evidence
        or provenance.assessments != result.draft.assessments
        or provenance.direction_sha256 != receipt.direction_sha256
        or provenance.comparison_sha256 != receipt.comparison_sha256
        or result.comparison_sha256 != receipt.comparison_sha256
        or digest(result.model_dump(mode="json")) != receipt.direction_sha256
    ):
        raise DomainError("ART_DELIVERY_INVALID", "沿用美术设计的回执与原结果不一致", 409)
    return receipt


def validate_art_design_reuse(db: Session, settings: Settings, receipt: ArtDesignReuse) -> None:
    run = db.get(WorkflowRun, receipt.run_id, populate_existing=True)
    parent = short_drama_art_parent(db, run) if run is not None else None
    if run is None or parent is None or parent.id != receipt.root_run_id:
        raise DomainError("ART_REUSE_STALE", "缺少沿用美术设计的原制作范围", 409)
    loop, seed = direction_loop(db, run.id)
    result = completed_art_direction(loop).result
    assert result is not None
    try:
        comparison = validate_delivery(db, settings, run, loop.actor_id, result)
        current = capture_art_design_reuse(db, parent, loop, seed, result, comparison)
    except DomainError as error:
        if error.status_code not in {404, 409, 422}:
            raise
        raise DomainError("ART_REUSE_STALE", "沿用的美术设计或已定稿剧本已变化", 409) from error
    if receipt != current:
        raise DomainError("ART_REUSE_STALE", "沿用的美术设计基准已变化", 409)
