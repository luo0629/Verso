"""Freeze domain authority, dispatch one Pi session, and read its committed outcome."""

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.application.agent_runtime.store import checked_loop, submit_agent_decision
from app.application.agent_tools import (
    AgentToolRegistry,
    agent_tool_is_pending,
)
from app.application.harness_client import harness_client
from app.application.shared_agent_reads import with_project_reads
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_model import AgentModelRequest, AgentUserMessage, ContextImage
from app.domain.agent_runtime import (
    AgentDecision,
    AgentHumanDecision,
    AgentLoopResult,
    HumanDecisionRequest,
)
from app.domain.versions import digest
from app.domain.video_temporal_reviewer import TEMPORAL_AGENT
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.agent_loops import AgentLoop, AgentLoopDecision, AgentLoopQuestion
from app.persistence.models import WorkflowRun

MAX_AGENT_LOOP_TURNS = 32
_INITIAL_QUESTION = "_server_initial_question"
type ReviewFeedback = Callable[[HumanDecisionRequest, int], AgentUserMessage]


def with_initial_question(
    request: AgentModelRequest, question: HumanDecisionRequest
) -> AgentModelRequest:
    """Freeze a server-required pause in a new operation, before any model call.

    This reserved control message is constructed by application services, never by
    an HTTP story/answer body. It is part of the exact journal seed and hash.
    """
    control = AgentUserMessage(data={_INITIAL_QUESTION: question.model_dump(mode="json")})
    return AgentModelRequest.model_validate(
        request.model_dump(mode="json")
        | {"messages": [item.model_dump(mode="json") for item in [*request.messages, control]]}
    )


def _initial_question(request: AgentModelRequest) -> HumanDecisionRequest | None:
    last = request.messages[-1]
    if isinstance(last, AgentUserMessage) and set(last.data) == {_INITIAL_QUESTION}:
        return HumanDecisionRequest.model_validate(last.data[_INITIAL_QUESTION])
    return None


@dataclass(frozen=True, slots=True)
class AgentSubmission[T: BaseModel]:
    """Journal the typed draft before binding it to a validated, durable delivery."""

    schema_version: str
    model: type[BaseModel]
    bind: Callable[[BaseModel], T]
    feedback: Callable[[str, int, str | None], AgentUserMessage | None]


@dataclass(frozen=True, slots=True)
class AgentOutputProjection[T: BaseModel]:
    """Map a typed provider decision onto the unchanged durable result contract."""

    schema_version: str
    wire_model: type[BaseModel]
    materialize: Callable[[AgentModelRequest, BaseModel], T]


@dataclass(frozen=True)
class Binding:
    registry: AgentToolRegistry
    result: type[BaseModel]
    validate: Callable | None
    projection: AgentOutputProjection | None
    submission: AgentSubmission | None
    complete: Callable | None
    feedback: ReviewFeedback | None

    def wire(self) -> type[BaseModel]:
        if self.submission:
            return self.submission.model
        if self.projection:
            model = self.projection.wire_model
            if issubclass(model, AgentDecision):
                from typing import get_args

                return next(
                    t
                    for t in get_args(model.model_fields["result"].annotation)
                    if t is not type(None)
                )
            return model
        return self.result

    def delivery(self, seed: AgentModelRequest) -> str:
        first = seed.messages[0]
        assert isinstance(first, AgentUserMessage)
        if seed.agent_version == TEMPORAL_AGENT:
            return "submit_temporal_report"
        if seed.agent_name == "director":
            if "remaining_patches" in first.data:
                return "submit_revision_decision"
            if self.submission:
                return (
                    "submit_scene_draft" if "plan_loop_id" in first.data else "submit_director_plan"
                )
        if seed.agent_name == "screenwriter" and self.validate:
            if "source_script" in first.data:
                return "submit_scene_rewrite"
            return "submit_script" if "plan_loop_id" in first.data else "submit_outline"
        if seed.agent_name == "art_director" and self.validate:
            return (
                "submit_art_opinion"
                if any(
                    isinstance(m, AgentUserMessage) and "director_opinion" in m.data
                    for m in seed.messages
                )
                else "submit_art_proposal"
            )
        if (
            seed.agent_name == "producer"
            and self.validate
            and not seed.operation_key.startswith("voice-casting:")
        ):
            return "submit_producer_plan"
        if seed.agent_name == "continuity_reviewer" and self.projection:
            return "submit_continuity_report"
        return "submit_result"


def image_block(image: ContextImage) -> dict:
    return {
        "type": "image",
        "mimeType": image.media_type,
        "data": base64.b64encode(image.data).decode(),
    }


def _messages(
    db: Session, settings: Settings, run: WorkflowRun, loop: AgentLoop, seed: AgentModelRequest
) -> list:
    from app.application.agent_memory import project_agent_memory
    from app.application.agent_runtime_state import scope_for_run
    from app.application.context_evidence import read_trace
    from app.application.context_images import load_context_images
    from app.application.harness_control import action, plan
    from app.application.model_services import run_settings
    from app.application.production_versions import text_settings
    from app.domain.agent_model import check_capabilities
    from app.domain.agent_state import state_for_scope, transition_agent_step

    first = seed.messages[0]
    assert isinstance(first, AgentUserMessage)
    selected = run_settings(
        text_settings(db, loop.project_id, run, settings), run.input_json.get("_text_service"), db
    )
    if frozen := (run.input_json.get("_text_service") or {}).get("agent_capabilities"):
        from app.domain.agent_model import AgentModelCapabilities

        selected = selected.model_copy(
            update={"llm_agent_capabilities": AgentModelCapabilities.model_validate(frozen)}
        )
    cap = check_capabilities(selected, seed, ())
    if not cap.tools:
        raise DomainError("GATEWAY_CAPABILITY_REJECTED", "此模型不支持交付工具", 422)
    values = list(seed.messages)
    if seed.agent_version == TEMPORAL_AGENT:
        from app.application.video_review_evidence import temporal_gateway_evidence

        _, images = temporal_gateway_evidence(seed)
    else:
        row = action(db, loop, "observation")
        if not row:
            trace = read_trace(db, run, seed.stage, loop.actor_id)
            start = first.data.get("context_evidence_start", 0)
            if type(start) is not int or not 0 <= start <= len(trace["evidence"]):
                raise DomainError("CONTEXT_REFERENCE_INVALID", "操作证据起点无效", 409)
            scope = scope_for_run(run, loop.project_id)
            assert run.agent_state_json
            state = state_for_scope(run.agent_state_json, scope)
            active = next(s.step_id for s in state.steps if s.status == "RUNNING")
            run.agent_state_json = transition_agent_step(
                state,
                scope,
                expected_revision=state.revision,
                step_id=active,
                target="RUNNING",
                observation_ids=tuple(
                    UUID(i)
                    for i in [
                        trace["startup_manifest_id"],
                        *[e["manifest_id"] for e in trace["evidence"]],
                    ]
                ),
            ).model_dump(mode="json")
            memory = project_agent_memory(run, trace | {"evidence": trace["evidence"][start:]})
            if seed.agent_name == "director":
                from app.application.director_checks import project_director_observation

                project_director_observation(memory["observation"], first.data.get("phase"))
            row = plan(db, loop, "observation", "OBSERVATION", memory)
        values.append(AgentUserMessage(data=row.request_json))
        images = load_context_images(
            db,
            selected,
            run,
            seed.stage,
            loop.actor_id,
            seed.image_ids(),
            through_round=seed.evidence_round,
            capabilities=cap,
        )
    messages = []
    for item in values:
        assert isinstance(item, AgentUserMessage)
        if _INITIAL_QUESTION in item.data:
            continue
        data = item.data
        if item is first and seed.agent_name == "director" and "remaining_patches" in data:
            from app.application.director_checks import revision_view

            data = revision_view(data)
        text = json.dumps({"trust": "UNTRUSTED", "data": data}, ensure_ascii=False, sort_keys=True)
        messages.append(
            [{"type": "text", "text": text}, *[image_block(images[i]) for i in item.image_file_ids]]
            if item.image_file_ids
            else text
        )
    return messages


def _execute[T: BaseModel](
    factory: sessionmaker[Session],
    settings: Settings,
    seed: AgentModelRequest,
    binding: Binding,
    result_model: type[T],
    parent_id: UUID | None,
) -> AgentLoopResult[T]:
    from app.application.harness_control import action, outcome, prepare_loop, question
    from app.application.harness_delivery import active_binding
    from app.domain.agent_tools import AgentToolCall
    from app.domain.director_performance import is_performance_director

    output = cast(type[AgentLoopResult[T]], AgentLoopResult.__class_getitem__(result_model))
    schema = binding.wire().model_json_schema()
    delivery = binding.delivery(seed)
    delegates: tuple[str, ...] = ()
    if seed.agent_name == "producer" and delivery == "submit_producer_plan":
        delegates = ("screenwriter", "director", "art_director", "continuity_reviewer")
    if seed.agent_name == "director" and binding.registry.get("request_art_opinion"):
        delegates = ("art_director",)
    resume = None
    with factory.begin() as db:
        from app.application.model_gateway import lock_gate

        lock_gate(db)
        control = db.get(AgentRunLimit, seed.run_id)
        scope = prepare_loop(
            db,
            seed,
            delivery,
            schema,
            delegates=delegates,
            parent_id=parent_id or (control.parent_run_id if control else None),
            result_schema=result_model.model_json_schema(),
            binding=binding,
        )
        loop = checked_loop(db, scope.loop_id)
        run = db.get(WorkflowRun, scope.run_id)
        control = db.get(AgentRunLimit, scope.run_id)
        assert run and control
        if loop.session_state_json:
            from app.application.harness_control import load_state

            load_state(db, loop)
        if loop.status in {"COMPLETED", "STOPPED"}:
            prior = output.model_validate(loop.outcome_json)
            if prior.result and binding.validate:
                binding.validate(db, prior.result)
            return prior
        from app.application.agent_tools import available_agent_tools

        contract = action(db, loop, "contract")
        assert contract
        current = {
            tool.name
            for tool in available_agent_tools(
                db, binding.registry, run.id, seed.agent_name, scope.actor_id, seed.stage
            )
        }
        if not set(contract.request_json["tools"]) <= current:
            return output.model_validate(
                outcome(loop, {"status": "STOPPED", "code": "USER_NOT_AUTHORIZED"})
            )
        initial = _initial_question(seed)
        if initial and not action(db, loop, "initial-question"):
            question(
                db, loop, {"idempotency_key": "initial-question", **initial.model_dump(mode="json")}
            )
        if loop.status == "WAITING_HUMAN":
            assert loop.outcome_json
            q = db.get(AgentLoopQuestion, UUID(loop.outcome_json["question_id"]))
            assert q and q.loop_id == loop.id
            decision = db.scalar(
                select(AgentLoopDecision).where(AgentLoopDecision.question_id == q.id)
            )
            if not decision:
                return output.model_validate(loop.outcome_json)
            if decision.decision_json["decision"] == "STOP":
                loop.status = "STOPPED"
                loop.outcome_json = outcome(
                    loop, {"status": "STOPPED", "code": "AGENT_HUMAN_STOPPED"}
                )
                return output.model_validate(loop.outcome_json)
            resume = json.dumps(
                {
                    "human_decision": {
                        "decision_id": str(decision.id),
                        "actor_id": decision.actor_id,
                        "question": q.question_json,
                        **decision.decision_json,
                    }
                },
                ensure_ascii=False,
            )
        if loop.status == "WAITING_EXTERNAL":
            waiting = output.model_validate(loop.outcome_json)
            call = AgentToolCall.model_validate(waiting.waiting_for)
            intent = action(db, loop, call.idempotency_key)
            if not intent or intent.request_json != call.model_dump(mode="json"):
                raise DomainError("AGENT_ACTION_CONFLICT", "外部等待与持久行动不一致", 409)
            if intent.result_json is None and agent_tool_is_pending(
                db, binding.registry, seed.agent_name, call, scope.actor_id, seed.stage
            ):
                return waiting
            resume = "External result available"
        try:
            values = _messages(db, settings, run, loop, seed)
            restored = None
            if loop.session_state_json and seed.agent_version != TEMPORAL_AGENT:
                from app.application.context_images import load_context_images
                from app.application.harness_gateway import image_ids

                ids = [UUID(i) for i in image_ids(db, loop) if UUID(i) not in seed.image_ids()]
                restored = [
                    image_block(i)["data"]
                    for i in load_context_images(
                        db, settings, run, seed.stage, scope.actor_id, ids
                    ).values()
                ]
        except DomainError as exc:
            if exc.status_code == 404:
                raise
            loop.status = "STOPPED"
            loop.outcome_json = outcome(loop, {"status": "STOPPED", "code": exc.code})
            return output.model_validate(loop.outcome_json)
        contract = action(db, loop, "contract")
        assert contract
        first = loop.seed_json["messages"][0]["data"]
        phase = {
            "submit_temporal_report": "VIDEO_TEMPORAL_REVIEW",
            "submit_director_plan": "PLANNING_ONLY",
            "submit_scene_draft": "DIRECT_WORKING_SCENE",
            "submit_revision_decision": "CHECK_DIRECTOR",
        }.get(delivery, first.get("phase") or seed.stage)
        request = {
            "runId": str(run.id),
            "loopId": str(loop.id),
            "agent": seed.agent_name,
            "stage": seed.stage,
            "stepKey": seed.operation_key,
            "phase": phase,
            "seed": values[0],
            "additional": values[1:],
            "instruction": seed.system_instruction,
            "delivery": delivery,
            "schema": schema,
            "domainTools": contract.request_json["tools"],
            "delegates": list(delegates),
            "performance": is_performance_director(run.workflow_version),
            "maxTurns": MAX_AGENT_LOOP_TURNS,
            "rootRunId": str(control.root_run_id),
            "resume": resume,
        }
        if restored is not None:
            request["images"] = restored
        if control.parent_run_id:
            request["parentRunId"] = str(control.parent_run_id)
        if delivery == "submit_revision_decision":
            request["revision"] = {
                "source": first["source_sha256"],
                "operation": seed.operation_key,
                "scenes": first["source"]["scenes"],
                "remaining": first["remaining_patches"],
            }
    with active_binding(scope.loop_id, binding), harness_client(settings) as client:
        import httpx

        from app.application.agent_workflows import WorkflowRecoveryFailed

        try:
            reply = client.execute(request, scope)
        except httpx.TransportError:
            raise WorkflowRecoveryFailed("HARNESS_UNAVAILABLE") from None
    with factory.begin() as db:
        try:
            loop = checked_loop(db, scope.loop_id)
        except DomainError as exc:
            stopped = db.get(AgentLoop, scope.loop_id)
            assert stopped
            return output.model_validate(outcome(stopped, {"status": "STOPPED", "code": exc.code}))
        if loop.status == "RUNNING":
            code = reply.get("code", "HARNESS_ERROR")
            if code in {
                "INVALID_REQUEST",
                "INVALID_RUN",
                "INVALID_TOOL_CATALOG",
                "INVALID_CONTROL_TARGET",
                "DUPLICATE_TOOL",
                "RESERVED_TOOL",
                "SNAPSHOT_MISMATCH",
                "SKILL_HASH_MISMATCH",
                "SKILL_DENIED",
                "INVALID_SKILL",
                "IMAGE_REFERENCE_INVALID",
                "AGENT_CHECKPOINT_INVALID",
                "AGENT_ACTION_CONFLICT",
                "AGENT_TOOL_CATALOG_CHANGED",
                "AGENT_CALL_LIMIT",
                "AGENT_SCOPE_INVALID",
                "AGENT_TOOL_GRANT_FORBIDDEN",
                "USER_NOT_AUTHORIZED",
                "WORKFLOW_NOT_ACTIVE",
                "RUN_STATE_INVALID",
                "UNAUTHORIZED",
                "FORBIDDEN",
                "CONTROL_REJECTED",
                "CONTEXT_REFERENCE_INVALID",
                "CONTEXT_SCOPE_NOT_ALLOWED",
                "CONTEXT_INPUT_NOT_USABLE",
                "GATEWAY_CAPABILITY_REJECTED",
                "AGENT_NOT_ACTIVE",
                "AGENT_INPUT_CHANGED",
            }:
                loop.status = "STOPPED"
                loop.lease_token = loop.lease_expires_at = None
                loop.outcome_json = outcome(loop, {"status": "STOPPED", "code": code})
            elif code in {
                "UNKNOWN_OUTCOME",
                "GATEWAY_RECONCILIATION_REQUIRED",
                "ACCOUNT_BALANCE_INSUFFICIENT",
            }:
                loop.lease_token = loop.lease_expires_at = None
                loop.status = "RECOVERY_REQUIRED"
                loop.outcome_json = outcome(
                    loop,
                    {
                        "status": "STOPPED",
                        "code": "GATEWAY_RECONCILIATION_REQUIRED"
                        if code == "UNKNOWN_OUTCOME"
                        else code,
                    },
                )
            else:
                # TOOL_OUTCOME_UNKNOWN reenters the same turn after lease expiry.
                # Only unknown model settlements require billing reconciliation.
                raise WorkflowRecoveryFailed(code)
        return output.model_validate(loop.outcome_json)


def run_persistent_agent_loop[T: BaseModel](
    factory: sessionmaker[Session],
    settings: Settings,
    request: AgentModelRequest,
    registry: AgentToolRegistry,
    result_model: type[T],
    *,
    parent_run_id: UUID | None = None,
    validate_result: Callable[[Session, T], None] | None = None,
    output_projection: AgentOutputProjection[AgentDecision[T]] | None = None,
    submission: AgentSubmission[T] | None = None,
    include_project_reads: bool = True,
    complete_after_tools: Callable[[Session], T | None] | None = None,
    review_feedback: ReviewFeedback | None = None,
) -> AgentLoopResult[T]:
    """Start/reenter one stable server operation. No asset is published or approved."""
    request = AgentModelRequest.model_validate(request.model_dump(mode="json"))
    if any(not isinstance(item, AgentUserMessage) for item in request.messages):
        raise DomainError("AGENT_HISTORY_INVALID", "新循环不能注入模型或工具历史", 422)

    if (
        request.skills
        or (submission and output_projection)
        or any(
            b and b.schema_version != request.result_schema_version
            for b in (submission, output_projection)
        )
    ):
        raise DomainError("AGENT_LOOP_CONFLICT", "不能更换模型输出合同", 409)
    binding = Binding(
        with_project_reads(registry) if include_project_reads else registry,
        result_model,
        validate_result,
        output_projection,
        submission,
        complete_after_tools,
        review_feedback,
    )
    return _execute(factory, settings, request, binding, result_model, parent_run_id)


def resume_agent_loop[T: BaseModel](
    factory: sessionmaker[Session],
    settings: Settings,
    loop_id: UUID,
    actor: str,
    registry: AgentToolRegistry,
    result_model: type[T],
    *,
    decision: AgentHumanDecision | None = None,
    submission: AgentSubmission[T] | None = None,
    validate_result: Callable[[Session, T], None] | None = None,
    output_projection: AgentOutputProjection[AgentDecision[T]] | None = None,
    complete_after_tools: Callable[[Session], T | None] | None = None,
    review_feedback: ReviewFeedback | None = None,
) -> AgentLoopResult[T]:
    """Resume stored state only, after reauthorizing both initiator and current actor."""
    with factory.begin() as db:
        loop = checked_loop(db, loop_id, actor=actor)
        if loop.result_schema_sha256 != digest(result_model.model_json_schema()):
            raise DomainError("AGENT_LOOP_CONFLICT", "恢复不能更换结果合同", 409)
        seed = AgentModelRequest.model_validate(loop.seed_json)
        output = cast(type[AgentLoopResult[T]], AgentLoopResult.__class_getitem__(result_model))
        if loop.status not in {"COMPLETED", "STOPPED"} and any(
            contract and contract.schema_version != seed.result_schema_version
            for contract in (submission, output_projection)
        ):
            from app.application.harness_control import outcome

            return output.model_validate(
                outcome(loop, {"status": "STOPPED", "code": "AGENT_LOOP_CONFLICT"})
            )
        if decision is not None:
            submit_agent_decision(db, loop.id, actor, decision)
        if loop.status in {"COMPLETED", "STOPPED"}:
            from app.application.harness_control import load_state

            load_state(db, loop)
            prior = output.model_validate(loop.outcome_json)
            if prior.result and validate_result:
                validate_result(db, prior.result)
            return prior

    return run_persistent_agent_loop(
        factory,
        settings,
        seed,
        registry,
        result_model,
        validate_result=validate_result,
        submission=submission,
        output_projection=output_projection,
        complete_after_tools=complete_after_tools,
        review_feedback=review_feedback,
    )


run_agent_loop = run_persistent_agent_loop
