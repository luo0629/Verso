"""Use checked visual comparisons as advice within a short drama's production grant."""

import re
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.application.continuity_workflow import read_work, start_candidate_review
from app.application.short_drama_budget import root_for_workflow
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.continuity_reviews import ContinuityReview
from app.domain.continuity_workflow import CandidateReviewCreate
from app.domain.short_drama_prompts import clean
from app.persistence.models import (
    AssetVersion,
    DependencyManifest,
    GenerationCandidate,
    Shot,
    WorkflowRun,
)


@dataclass(frozen=True)
class FrameCorrection:
    category: str
    details: str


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
    if (
        review.conclusion != "REVISION_REQUIRED"
        or review.confidence.level != "HIGH"
        or review.confidence.uncertainty
    ):
        return None
    roles = {item.reference_id: item.role for item in review.references}
    evidence = {item.evidence_id: item for item in review.evidence}
    for issue in review.issues:
        if issue.suggested_action not in {"REGENERATE", "REVISE_PROMPT"} or issue.risk != "MEDIUM":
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
        if not observed or not target:
            continue
        details = ["保留无关细节、构图与光照。以下仅为对照事实。"]
        if summary := visual_fact(issue.summary):
            details.append("差异：" + summary)
        details.append("避免重现：" + observed[0])
        details.append("目标依据：" + "；".join(dict.fromkeys(target))[:480])
        return FrameCorrection(issue.category, "\n".join(details))
    return None


def review_status(
    db: Session, settings: Settings, run: WorkflowRun, shot: Shot, candidate: GenerationCandidate
) -> tuple[bool, FrameCorrection | None]:
    """Wait only for active comparisons. Failed or inconclusive advice cannot order a retry."""
    service = run.input_json.get("_text_service") or {}
    caps = service.get("agent_capabilities") or {}
    if not (caps.get("tools") and caps.get("max_input_images", 0) > 0):
        return False, None
    work = read_work(db, candidate.project_id, candidate.id)
    if work is None:
        # Review tools require approved reference assets. An in-production
        # draft may feed another shot under the grant, but cannot be admitted as a standard design.
        manifest = db.get(DependencyManifest, candidate.input_manifest_id)
        if manifest is None:
            raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "候选缺少输入清单", 409)
        references = manifest.snapshot_json["context"].get("video_images", [])
        if len(references) + 1 > caps["max_input_images"] or any(
            (asset := db.get(AssetVersion, UUID(item["asset_version_id"]))) is None
            or asset.status not in {"APPROVED", "LOCKED"}
            for item in references
        ):
            return False, None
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
            return False, None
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
        return False, None
    from app.application.continuity_reviewer_evidence import reviewer_loop
    from app.application.continuity_routing import completed_review

    loop, seed = reviewer_loop(db, child.id, work.target)
    review = completed_review(db, loop)
    if review.target != work.target or review.result_id != seed.result_id:
        raise DomainError("SHORT_DRAMA_REVIEW_SCOPE", "审查结果与本次镜头候选不一致", 409)
    return False, actionable_difference(review)
