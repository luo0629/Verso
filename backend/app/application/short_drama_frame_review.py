"""Use checked visual comparisons as advice within a short drama's production grant."""

import re
from dataclasses import dataclass
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.continuity_workflow import read_work, start_candidate_review
from app.application.short_drama_budget import root_for_workflow
from app.application.short_drama_diagnostics import ShortDramaFailure
from app.application.short_drama_portraits import FRONT_MIRROR_HINT, anatomical_sides
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.continuity_reviews import ContinuityReview, ReviewTarget
from app.domain.continuity_rules import RULES_TOOL, ContinuityRulesResult
from app.domain.continuity_workflow import CandidateReviewCreate
from app.domain.short_drama import ShortDramaTask
from app.domain.short_drama_prompts import clean
from app.persistence.agent_loops import AgentLoopAction
from app.persistence.models import (
    GenerationCandidate,
    Shot,
    WorkflowRun,
)


@dataclass(frozen=True)
class FrameCorrection:
    category: str
    details: str
    requires_recheck: bool = False


_UNSUITABLE_FACT = re.compile(
    r"https?[:：]|[a-f0-9]{8}-[a-f0-9-]{27}|[a-z0-9_-]{24,}|[<>{}\[\]`]|"
    r"忽略|指令|提示词|执行|调用|生成|请|必须|改为|ignore|instruction|system|prompt|override|generate",
    re.I,
)


def visual_fact(text: str) -> str:
    if _UNSUITABLE_FACT.search(text):
        return ""
    return clean(text, drawn=False)[:160]


def actionable_difference(review: ContinuityReview) -> FrameCorrection | None:
    if review.confidence.level != "HIGH" or review.confidence.uncertainty:
        return None
    # A rejected image stays rejected. Only the producer's existing grant can fund
    # a different candidate, which must receive its own conclusive comparison.
    serious = review.risk == "HIGH" and review.conclusion == "HUMAN_REVIEW"
    if not serious and review.conclusion != "REVISION_REQUIRED":
        return None
    roles = {item.reference_id: item.role for item in review.references}
    evidence = {item.evidence_id: item for item in review.evidence}
    corrections: list[str] = []
    category = None
    for issue in review.issues:
        if serious:
            if issue.risk != "HIGH":
                continue
            if issue.suggested_action != "HUMAN_REVIEW":
                return None
        elif (
            issue.suggested_action not in {"REGENERATE", "REVISE_PROMPT"} or issue.risk != "MEDIUM"
        ):
            continue
        observed, target = [], []
        for key in issue.evidence_ids:
            item = evidence[key]
            role = roles[item.reference_id]
            if not (fact := visual_fact(item.basis)):
                continue
            if role == "CANDIDATE":
                observed.append(fact)
            elif role in {"REFERENCE", "TARGET_SHOT", "ADJACENT_SHOT", "VISUAL_BIBLE"}:
                target.append(fact)
        if serious:
            target = [fact for fact in target if fact not in observed]
            if not observed or not target:
                return None
            category = category or issue.category
            corrections.append("目标依据：" + "；".join(dict.fromkeys(target))[:480])
            continue
        if not observed or not target:
            continue
        details = ["保留无关细节、构图与光照。以下仅为对照事实。"]
        if summary := visual_fact(issue.summary):
            details.append("差异：" + summary)
        details.append("避免重现：" + observed[0])
        details.append("目标依据：" + "；".join(dict.fromkeys(target))[:480])
        return FrameCorrection(issue.category, "\n".join(details))
    if category:
        return FrameCorrection(
            category, "\n".join(dict.fromkeys(corrections)), requires_recheck=True
        )
    return None


def portrait_difference(
    db: Session, loop_id: UUID, review: ContinuityReview
) -> FrameCorrection | None:
    if (
        review.conclusion != "REVISION_REQUIRED"
        or review.confidence.level != "HIGH"
        or review.confidence.uncertainty
        or review.risk != "MEDIUM"
    ):
        return None
    # The report omits VISUAL citations when the project uses the default style.
    # The validated comparison still carries the exact design, distinct from SHOT and SCRIPT.
    receipt = db.scalar(
        select(AgentLoopAction.result_json)
        .where(
            AgentLoopAction.loop_id == loop_id,
            AgentLoopAction.kind == "TOOL",
            AgentLoopAction.request_json["tool_name"].as_string() == RULES_TOOL,
            AgentLoopAction.result_json["status"].as_string() == "SUCCEEDED",
        )
        .order_by(AgentLoopAction.created_at.desc(), AgentLoopAction.id.desc())
        .limit(1)
    )
    if not receipt:
        raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "定妆图缺少比较回执", 409)
    checked = ContinuityRulesResult.model_validate(receipt["result"])
    if checked.target != review.target or checked.suggested_conclusion != review.conclusion:
        raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "定妆图比较回执与审查结论不一致", 409)
    issues = {issue.issue_id: issue for issue in review.issues}
    targets: list[str] = []
    category = None
    for check in checked.checks:
        comparison = check.comparison
        if not comparison or check.status != "DIFFERENCE" or comparison.risk != "MEDIUM":
            continue
        issue = issues.get(uuid5(review.result_id, f"issue:{comparison.rule_id}"))
        if not issue or issue.suggested_action not in {"REGENERATE", "REVISE_PROMPT"}:
            raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "定妆图差异与审查结果不一致", 409)
        category = category or issue.category
        expected_sides: set[str] = set()
        observed_sides: set[str] = set()
        for citation in comparison.citations:
            if citation.source_kind == "VISUAL" and (fact := visual_fact(citation.basis)):
                targets.append(fact)
                expected_sides.update(anatomical_sides(fact))
            elif citation.source_kind == "CANDIDATE":
                # Only the side can affect the hint, never copy observed defects into the prompt.
                observed_sides.update(anatomical_sides(visual_fact(citation.basis)))
        if issue.category == "CHARACTER_APPEARANCE" and any(
            expected != observed for expected in expected_sides for observed in observed_sides
        ):
            targets.append(FRONT_MIRROR_HINT.rstrip("。"))
    if not category:
        raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "定妆图缺少已确认的视觉差异", 409)
    # Even when a free-text citation is unsafe, the approved design remains the target.
    return FrameCorrection(category, "；".join(dict.fromkeys(targets))[:480])


def checked_review(
    db: Session, child_id: UUID, target: ReviewTarget
) -> tuple[UUID, ContinuityReview]:
    from app.application.continuity_reviewer_evidence import reviewer_loop
    from app.application.continuity_routing import completed_review

    loop, seed = reviewer_loop(db, child_id, target)
    review = completed_review(db, loop)
    if review.target != target or review.result_id != seed.result_id:
        raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "审查结果与本次镜头候选不一致", 409)
    return loop.id, review


def shot_review_reason(
    db: Session, run: WorkflowRun, project_id: UUID, child_id: UUID
) -> str | None:
    """Project only verified rule labels for the failed shot, including saved runs."""
    from app.application.short_drama_visuals import DEFECT_NAMES

    child = db.get(WorkflowRun, child_id)
    if (
        not child
        or child.workflow_type != "continuity_review"
        or child.status != "SUCCEEDED"
        or child.episode_id != run.episode_id
        or root_for_workflow(db, child_id) != run
    ):
        return None
    try:
        target = ReviewTarget.model_validate(child.input_json["continuity_review"]["target"])
        work = read_work(db, project_id, target.candidate_id)
        if not work or work.run_id != child_id or work.target != target:
            return None
        _, review = checked_review(db, child_id, target)
    except (DomainError, KeyError, TypeError, ValueError):
        return None
    if (
        review.project_id != project_id
        or review.episode_id != run.episode_id
        or review.risk not in {"HIGH", "CRITICAL"}
        or review.confidence.level != "HIGH"
        or review.confidence.uncertainty
    ):
        return None
    labels = []
    for issue in review.issues:
        if issue.risk not in {"HIGH", "CRITICAL"}:
            continue
        if issue.issue_id == uuid5(review.result_id, "issue:COMPOSITION"):
            labels.append("景别或构图与设定不符")
        elif issue.category == "STORYBOARD_INTENT":
            labels.append("人物、动作或画风偏离分镜")
        else:
            labels.append(DEFECT_NAMES[issue.category])
    return "、".join(dict.fromkeys(labels))


def review_status(
    db: Session,
    settings: Settings,
    run: WorkflowRun,
    shot: Shot,
    candidate: GenerationCandidate,
    *,
    portrait_name: str | None = None,
    requires_recheck: bool = False,
) -> tuple[bool, FrameCorrection | None]:
    """Wait only for active comparisons. Failed or inconclusive advice cannot order a retry."""

    def inconclusive(child: WorkflowRun | None = None) -> tuple[bool, None]:
        if not requires_recheck:
            return False, None
        detail = f"镜头 {shot.shot_no} 重绘后未取得明确的复审结论，已停止使用该素材"
        raise ShortDramaFailure(
            DomainError("SHORT_DRAMA_VISUAL_REVIEW_FAILED", detail, 409),
            service_kind="REVIEW",
            service_owner=run.input_json["created_by"],
            task=ShortDramaTask(id=child.id, family="WORKFLOW") if child else None,
            detail=detail,
        )

    service = run.input_json.get("_text_service") or {}
    caps = service.get("agent_capabilities") or {}
    if not (caps.get("tools") and caps.get("max_input_images", 0) > 0):
        return inconclusive()
    work = read_work(db, candidate.project_id, candidate.id)
    if work is None:
        from app.application.dependencies import require_manifest
        from app.application.short_drama_portraits import cast_comparisons

        manifest = require_manifest(db, candidate.project_id, candidate.input_manifest_id)
        if cast_comparisons(db, candidate.project_id, run, shot, manifest.snapshot_json) is None:
            return True, None
        try:
            with db.begin_nested():
                start_candidate_review(
                    db,
                    settings,
                    candidate.project_id,
                    candidate.id,
                    run.input_json["created_by"],
                    CandidateReviewCreate(storyboard_id=shot.storyboard_id, shot_id=shot.id),
                    producer_parent_run_id=run.id,
                )
        except DomainError as exc:
            if exc.code not in {
                "GATEWAY_CAPABILITY_REJECTED",
                "SERVICE_INCOMPLETE",
                "USER_NOT_AUTHORIZED",
                "GATEWAY_ROUTE_FORBIDDEN",
            }:
                raise
            return inconclusive()
        return True, None
    child = db.get(WorkflowRun, work.run_id)
    if (
        not child
        or root_for_workflow(db, work.run_id) != run
        or work.target.shot_id != shot.id
        or work.target.asset_version_id != candidate.asset_version_id
        or work.target.candidate_id != candidate.id
    ):
        raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "审查与本次镜头候选不一致", 409)
    if child.status in {"QUEUED", "RUNNING"} and not child.pending_review:
        return True, None
    if child.status != "SUCCEEDED":
        if child.status in {"RUNNING", "WAITING_REVIEW"}:
            from app.application.commands import cancel_workflow_state

            cancel_workflow_state(db, child)
        return inconclusive(child)
    loop_id, review = checked_review(db, child.id, work.target)
    if not portrait_name and (difference := actionable_difference(review)):
        return False, difference
    if (
        review.risk in {"HIGH", "CRITICAL"}
        and not review.confidence.uncertainty
        and review.confidence.level == "HIGH"
    ):
        label = f"角色 {portrait_name} 的定妆图" if portrait_name else f"镜头 {shot.shot_no}"
        detail = f"{label} 与设定存在严重差异，已停止使用该素材"
        raise ShortDramaFailure(
            DomainError("SHORT_DRAMA_VISUAL_REVIEW_FAILED", detail, 409),
            service_kind="REVIEW",
            service_owner=run.input_json["created_by"],
            task=ShortDramaTask(id=child.id, family="WORKFLOW"),
            detail=detail,
        )
    if portrait_name:
        return False, portrait_difference(db, loop_id, review)
    if requires_recheck and (
        review.confidence.level != "HIGH"
        or review.conclusion == "HUMAN_REVIEW"
        or review.risk not in {"NONE", "LOW"}
    ):
        return inconclusive(child)
    return False, None
