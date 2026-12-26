"""Advance from committed drafts and exact review receipts, one pause at a time."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.contracts import read_script_content, read_storyboard_content
from app.application.generation_leases import DEFAULT_POLICY
from app.core.errors import DomainError
from app.domain.agent_state import (
    AgentRunScope,
    AgentRunState,
    AgentStepId,
    AgentStepStatus,
    context_observation_ids,
    transition_agent_step,
)
from app.domain.script_drafts import DRAFT_WORKFLOWS
from app.persistence.agent_loops import AgentLoop
from app.persistence.models import Review, Script, Storyboard, WorkflowRun
from app.providers.text import TextProvider

WORKFLOW_VERSION = "1.0"
DIRECTOR_WORKFLOW_VERSION = "director-1.0"
REWRITE_VERSION = "script_rewrite/1.0"


def interrupted_text_run(now: datetime):
    """Redeliver only abandoned single-shot runs, never professional agent waits."""
    leased = (
        select(AgentLoop.id)
        .where(
            AgentLoop.run_id == WorkflowRun.id,
            AgentLoop.lease_token.is_not(None),
            AgentLoop.lease_expires_at > now,
        )
        .exists()
    )
    return (
        (WorkflowRun.status == "RUNNING")
        & WorkflowRun.error_code.is_(None)
        & WorkflowRun.workflow_type.in_(
            (
                "story_analysis",
                "story_outline",
                "script_storyboard",
                "storyboard",
                "script_rewrite",
                *DRAFT_WORKFLOWS,
            )
        )
        & WorkflowRun.input_json["screenwriter"].as_string().is_(None)
        & WorkflowRun.input_json["director"].as_string().is_(None)
        & (WorkflowRun.updated_at < now - timedelta(seconds=DEFAULT_POLICY.duration_seconds))
        & ~leased
    )


def verify_text_handoff(
    db: Session, receipt: Review, resume: dict, row: Script | Storyboard
) -> None:
    from app.domain.versions import digest
    from app.persistence.human_reviews import (
        HumanReviewDecision,
        HumanReviewRequest,
        HumanReviewResume,
    )

    entry = db.execute(
        select(HumanReviewRequest, HumanReviewDecision, HumanReviewResume)
        .join(HumanReviewDecision, HumanReviewDecision.request_id == HumanReviewRequest.id)
        .join(HumanReviewResume, HumanReviewResume.decision_id == HumanReviewDecision.id)
        .where(
            HumanReviewRequest.run_id == receipt.run_id,
            HumanReviewRequest.creation_key == "text:" + str(row.id),
        )
    ).one_or_none()
    if entry:
        request, decision, handoff = entry
        frozen = request.snapshot_json
        if (
            request.handler == "TEXT_" + receipt.resource_type.upper()
            and request.id == handoff.request_id
            and decision.actor_id == receipt.reviewer_id == handoff.actor_id
            and decision.decision_json["decision"] == receipt.decision
            and decision.decision_json["request_sha256"] == request.request_sha256
            and frozen["expected_revision"] == resume.get("expected_revision")
            and frozen["content_sha256"] == digest(row.content_json)
            and frozen["version_id"] == handoff.result_json["version_id"] == str(row.id)
            and handoff.result_json["run_id"] == str(receipt.run_id)
            and handoff.result_json["revision"] == frozen["expected_revision"] + 1
        ):
            return
    raise DomainError("AGENT_STALE_DECISION", "审核请求、决定或恢复记录不匹配", 409)


class Artifacts(Protocol):
    def script(self, generate: Callable[[], dict]) -> tuple[str, dict]: ...
    def storyboard(self, script_id: str, generate: Callable[[], dict]) -> tuple[str, dict]: ...


def advance(
    artifacts,
    inputs: dict,
    resume: dict | None,
    scope: AgentRunScope,
    current: Callable[[], AgentRunState],
    save: Callable[[AgentRunState], None],
    contexts: dict,
    provider: TextProvider,
    *,
    draft_only: bool = False,
    director_only: bool = False,
    rewrite: Callable[[dict], dict] | None = None,
    director: Callable[[], dict] | None = None,
) -> tuple[dict | None, bool, str | None]:
    """Return pending review, success and the draft identity. Never regenerate a saved draft."""

    def status(step: AgentStepId) -> AgentStepStatus:
        return next(s.status for s in current().steps if s.step_id == step)

    def record(
        step: AgentStepId,
        target: AgentStepStatus,
        stage: str,
        following: AgentStepId | None = None,
        draft: str | None = None,
    ) -> None:
        state = current()
        refs = {stage: contexts.get(stage, {}).get("trace_ref")}
        save(
            transition_agent_step(
                state,
                scope,
                expected_revision=state.revision,
                step_id=step,
                target=target,
                next_step_id=following,
                next_step_status=("RUNNING" if following == "storyboard" else "WAITING_REVIEW")
                if following
                else None,
                draft_id=UUID(draft) if draft else None,
                observation_ids=context_observation_ids({"context_refs": refs}, stage)
                if step == stage
                else (),
                termination_reason="REVIEW_REJECTED" if target == "REJECTED" else None,
            )
        )

    def review(
        stage: AgentStepId, identity: str, following: AgentStepId | None = None
    ) -> bool | None:
        nonlocal resume
        kind = "storyboard" if stage == "storyboard" else "script"
        step: AgentStepId = "storyboard_review" if kind == "storyboard" else "script_review"
        if not any(
            d.step_id == stage and str(d.artifact_id) == identity for d in current().working_drafts
        ):
            raise DomainError("AGENT_INPUT_CHANGED", "已保存的版本与审核任务不一致", 409)
        prior = status(step)
        if not resume or resume.get("resource_type") != kind and prior == "SUCCEEDED":
            return True if prior == "SUCCEEDED" else None
        decision = resume.get("decision")
        if (
            resume.get("resource_type") != kind
            or resume.get("version_id") != identity
            or decision not in ("APPROVE", "REJECT")
            or prior not in ("WAITING_REVIEW", "SUCCEEDED")
        ):
            raise DomainError("AGENT_STALE_DECISION", "审核对象与原任务不一致", 409)
        approved = decision == "APPROVE"
        with artifacts.factory() as db:
            model = Script if kind == "script" else Storyboard
            row = db.get(model, UUID(identity))
            receipt = db.scalar(
                select(Review).where(
                    Review.run_id == artifacts.run_id,
                    Review.version_id == UUID(identity),
                    Review.resource_type == kind,
                    Review.decision == decision,
                )
            )
            if (
                not row
                or row.run_id != artifacts.run_id
                or row.status != ("APPROVED" if approved else "REJECTED")
            ):
                raise DomainError("AGENT_STALE_DECISION", "缺少精确版本的审核记录", 409)
            if resume.get("authority") == "SHORT_DRAMA":
                from app.application.short_drama_reviews import verify_service_review
                from app.domain.versions import digest

                child = db.get(WorkflowRun, artifacts.run_id)
                if (
                    not child
                    or kind != "storyboard"
                    or not approved
                    or digest(row.content_json) != resume.get("content_sha256")
                ):
                    raise DomainError(
                        "SHORT_DRAMA_BOARD_SCOPE", "分镜内容与自动检查证据不一致", 409
                    )
                verify_service_review(
                    db,
                    child,
                    {k: v for k, v in resume.items() if k not in {"decision", "authority"}},
                )
            elif receipt is not None:
                verify_text_handoff(db, receipt, resume, row)
            else:
                raise DomainError("AGENT_STALE_DECISION", "找不到审核决定", 409)
        resume = None
        if prior != "SUCCEEDED":
            record(
                step,
                "SUCCEEDED" if approved else "REJECTED",
                stage,
                following if approved else None,
            )
        return approved

    if not director_only:
        stage: AgentStepId = "rewrite" if rewrite else "script"
        if status(stage) == "PENDING":
            record(stage, "RUNNING", stage)

        def generate() -> dict:
            if rewrite:
                return rewrite(inputs["rewrite_input"])
            return provider.script(
                inputs["story"],
                inputs["style_guide"],
                inputs["target_duration_ms"],
                **{
                    k: inputs[k]
                    for k in ("story_settings", "story_context", "outline_context")
                    if k in inputs
                },
            ).model_dump()

        script_id, script = artifacts.script(generate)
        if status(stage) != "SUCCEEDED" or (
            not draft_only and status("script_review") == "PENDING"
        ):
            record(stage, "SUCCEEDED", stage, None if draft_only else "script_review", script_id)
        if draft_only:
            return None, True, script_id
        decision = review(stage, script_id, None if rewrite else "storyboard")
        if decision is None:
            return {"resource_type": "script", "version_id": script_id}, False, None
        if rewrite or not decision:
            return None, decision, None
    else:
        script_id, script = inputs["script_version_id"], inputs["script"]
    if status("storyboard") == "PENDING":
        record("storyboard", "RUNNING", "storyboard")

    def direct() -> dict:
        source = read_script_content(script)
        content = (
            director()
            if director
            else provider.storyboard(source, inputs["target_duration_ms"]).model_dump(mode="json")
        )
        return read_storyboard_content(content).validate_against(source).model_dump()

    board_id, _ = artifacts.storyboard(script_id, direct)
    if status("storyboard") != "SUCCEEDED" or status("storyboard_review") == "PENDING":
        record("storyboard", "SUCCEEDED", "storyboard", "storyboard_review", board_id)
    decision = review("storyboard", board_id)
    if decision is None:
        return {"resource_type": "storyboard", "version_id": board_id}, False, None
    return None, decision, None
