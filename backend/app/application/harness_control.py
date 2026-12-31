"""Short, fenced Pi operations. The database owns scope, delivery and action identity."""

import re
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.agent_limits import configure_agent_run, delegation_count
from app.application.agent_runtime.execution import Binding
from app.application.agent_runtime.store import checked_loop, claim_loop
from app.application.agent_runtime_state import scope_for_run
from app.application.gateway_text import execution_actor
from app.application.generation_leases import DEFAULT_POLICY, clock, utc
from app.application.harness_auth import RunScope, encode_run_scope
from app.application.model_gateway import lock_gate
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_limits import AgentRunLimits
from app.domain.agent_model import AgentModelRequest, AgentUserMessage
from app.domain.agent_runtime import AgentLoopResult, HumanDecisionRequest
from app.domain.agent_state import (
    AgentStepId,
    initial_agent_state,
    terminate_agent_state,
    transition_agent_step,
)
from app.domain.versions import digest
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.agent_loops import (
    AgentLoop,
    AgentLoopAction,
    AgentLoopDecision,
    AgentLoopQuestion,
)
from app.persistence.models import Episode, WorkflowRun


def denied() -> DomainError:
    return DomainError("AGENT_SCOPE_INVALID", "运行作用域与冻结任务不符", 403)


def conflict() -> DomainError:
    return DomainError("AGENT_ACTION_CONFLICT", "不能改变已记录的行动或结果", 409)


def action(db: Session, loop: AgentLoop, key: str) -> AgentLoopAction | None:
    return db.scalar(
        select(AgentLoopAction).where(
            AgentLoopAction.loop_id == loop.id, AgentLoopAction.action_key == key
        )
    )


def plan(db: Session, loop: AgentLoop, key: str, kind: str, payload: dict) -> AgentLoopAction:
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,128}", key):
        raise denied()
    row = action(db, loop, key)
    checksum = digest(payload)
    if row is None:
        row = AgentLoopAction(
            loop_id=loop.id,
            action_key=key,
            kind=kind,
            request_json=payload,
            request_sha256=checksum,
        )
        db.add(row)
        db.flush()
    elif row.kind != kind or row.request_sha256 != checksum or row.request_json != payload:
        raise conflict()
    return row


def prepare_loop(
    db: Session,
    seed: AgentModelRequest,
    delivery: str,
    schema: dict,
    *,
    delegates: tuple[str, ...] = (),
    parent_id: UUID | None = None,
    result_schema: dict | None = None,
    binding: Binding | None = None,
    tool_names: tuple[str, ...] = (),
) -> RunScope:
    """Freeze the Python-owned delivery contract before the first remote execution."""
    lock_gate(db)
    run = db.get(WorkflowRun, seed.run_id)
    episode = db.get(Episode, run.episode_id) if run else None
    if run is None or episode is None:
        raise denied()
    actor = execution_actor(db, run)
    control = configure_agent_run(db, run.id, actor, parent_run_id=parent_id)
    identity = digest({"run": str(run.id), "stage": seed.stage, "operation": seed.operation_key})
    loop = db.scalar(
        select(AgentLoop).where(AgentLoop.run_id == run.id, AgentLoop.operation_sha256 == identity)
    )
    request = seed.model_dump(mode="json")
    if loop is None:
        loop_id = uuid4()
        loop = AgentLoop(
            id=loop_id,
            run_id=run.id,
            project_id=episode.project_id,
            actor_id=actor,
            input_sha256=control.input_sha256,
            request_sha256=digest(request),
            seed_json=request,
            operation_sha256=identity,
            result_schema_sha256=digest(result_schema or schema),
            thread_id=f"agent-loop:{loop_id}",
            status="RUNNING",
        )
        db.add(loop)
        db.flush()
    if loop.seed_json != request or loop.result_schema_sha256 != digest(result_schema or schema):
        raise DomainError("AGENT_LOOP_CONFLICT", "同一操作不能更换请求或结果合同", 409)
    existing = action(db, loop, "contract")
    extra = {}
    if binding:
        from app.application.agent_tools import available_agent_tools

        tools = available_agent_tools(
            db, binding.registry, run.id, seed.agent_name, actor, seed.stage
        )
        tool_names = tuple(t.name for t in tools)
        extra = {
            "result": binding.result.__name__,
            "afterTools": bool(binding.complete),
            "reviewFeedback": bool(binding.feedback),
            "resultHash": loop.result_schema_sha256,
        }
    if existing:
        if "tools" not in existing.request_json:
            raise conflict()
        tool_names = tuple(existing.request_json["tools"])
    from app.application.harness_tools import validate_names

    validate_names(tool_names)
    plan(
        db,
        loop,
        "contract",
        "CONTRACT",
        {
            "delivery": delivery,
            "schema": schema,
            "delegates": list(delegates),
            "tools": sorted(tool_names),
            **extra,
        },
    )
    return RunScope.model_validate(
        dict(
            run_id=run.id,
            project_id=episode.project_id,
            episode_id=episode.id,
            actor_id=actor,
            agent_name=seed.agent_name,
            stage=seed.stage,
            loop_id=loop.id,
        )
    )


def authority(
    db: Session, scope: RunScope, *, settling: bool = False
) -> tuple[AgentLoop, WorkflowRun]:
    if settling:
        # A signed receipt can settle an existing admission after authority changes.
        # It cannot obtain a connection, initiate a tool or publish an artifact.
        lock_gate(db)
        bound = db.get(AgentLoop, scope.loop_id, populate_existing=True, with_for_update=True)
        if not bound:
            raise denied()
        loop = bound
    else:
        loop = checked_loop(db, scope.loop_id, actor=scope.actor_id)
    run = db.get(WorkflowRun, loop.run_id)
    if (
        run is None
        or loop.run_id != scope.run_id
        or scope.project_id != loop.project_id
        or scope.episode_id != run.episode_id
        or scope.actor_id != loop.actor_id
        or loop.operation_sha256
        != digest(
            {
                "run": str(scope.run_id),
                "stage": scope.stage,
                "operation": loop.seed_json["operation_key"],
            }
        )
        or scope.stage != loop.seed_json["stage"]
        or scope.agent_name != loop.seed_json["agent_name"]
    ):
        raise denied()
    return loop, run


def require_lease(
    db: Session, loop: AgentLoop, token: str | None, *, draining: bool = False
) -> None:
    if (
        not token
        or not loop.lease_token
        or token != str(loop.lease_token)
        or not loop.lease_expires_at
        or utc(loop.lease_expires_at) <= clock(db)
        or not (loop.status == "RUNNING" or (draining and loop.status == "WAITING_HUMAN"))
    ):
        raise DomainError("AGENT_EXECUTION_LOST", "执行租约无效", 409)


def claim(db: Session, loop: AgentLoop, data: dict) -> dict:
    control = db.get(AgentRunLimit, loop.run_id)
    assert control is not None
    contract = action(db, loop, "contract")
    text = bool(contract and contract.request_json["delivery"] == "text")
    if (
        data.get("stepKey") != loop.seed_json["operation_key"]
        or data.get("runId") != str(loop.run_id)
        or (
            data.get("agent") != loop.seed_json["agent_name"]
            if not text
            else data.get("text") is not True
        )
        or data.get("parentRunId")
        != (str(control.parent_run_id) if control.parent_run_id else None)
        or data.get("rootRunId", str(loop.run_id)) != str(control.root_run_id)
        or not re.fullmatch("[0-9a-f]{64}", data.get("binding", ""))
    ):
        raise denied()
    plan(db, loop, "binding", "BINDING", {"binding": data["binding"]})
    if loop.status == "WAITING_HUMAN":
        question = (loop.outcome_json or {}).get("question_id")
        decision = (
            db.scalar(
                select(AgentLoopDecision).where(AgentLoopDecision.question_id == UUID(question))
            )
            if question
            else None
        )
        if not decision or decision.decision_json.get("decision") != "ANSWER":
            raise DomainError("AGENT_DECISION_REQUIRED", "仍需人工决定", 409)
    elif loop.status not in {"RUNNING", "WAITING_EXTERNAL", "RECOVERY_REQUIRED"} and not (
        text and loop.status == "COMPLETED"
    ):
        raise conflict()
    token = claim_loop(db, loop)
    loop.status = "RUNNING"
    loop.outcome_json = None
    return {"leaseId": str(token), "leaseSeconds": DEFAULT_POLICY.duration_seconds}


def heartbeat(db: Session, loop: AgentLoop) -> dict:
    loop.lease_expires_at = clock(db) + timedelta(seconds=DEFAULT_POLICY.duration_seconds)
    return {"valid": True}


def load_state(db: Session, loop: AgentLoop) -> dict:
    from app.persistence.agent_loops import AgentLoopStamp

    if loop.session_state_json and not db.scalar(
        select(AgentLoopStamp).where(
            AgentLoopStamp.loop_id == loop.id,
            AgentLoopStamp.state_sha256 == digest(loop.session_state_json),
        )
    ):
        raise DomainError("AGENT_CHECKPOINT_INVALID", "会话快照未提交", 409)
    actions = db.scalars(
        select(AgentLoopAction)
        .where(AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind.in_(("PROGRESS", "EVENT")))
        .order_by(AgentLoopAction.created_at, AgentLoopAction.id)
    )
    return {"state": loop.session_state_json, "actions": [row.request_json for row in actions]}


def save_state(db: Session, loop: AgentLoop, state: dict) -> None:
    binding = action(db, loop, "binding")
    if (
        not isinstance(state, dict)
        or not binding
        or state.get("binding", binding.request_json["binding"]) != binding.request_json["binding"]
    ):
        raise conflict()
    turn = state.get("turn", 0)
    if type(turn) is not int or turn < (loop.session_state_json or {}).get("turn", 0):
        raise conflict()
    from app.persistence.agent_loops import AgentLoopStamp

    stamp = digest(state)
    if not db.scalar(
        select(AgentLoopStamp).where(
            AgentLoopStamp.loop_id == loop.id, AgentLoopStamp.state_sha256 == stamp
        )
    ):
        db.add(AgentLoopStamp(loop_id=loop.id, state_sha256=stamp))
    loop.session_state_json = state


def record(db: Session, loop: AgentLoop, data: dict) -> None:
    key = data["idempotency_key"]
    prior = action(db, loop, key)
    if prior and prior.kind in {"TOOL", "SUBMIT", "QUESTION", "DELEGATE"}:
        # A domain receipt is immutable. Pi also records completion of the same call.
        key = "event:" + digest(key)
    kind = "PROGRESS" if "progress" in data else "EVENT"
    plan(db, loop, key, kind, {k: v for k, v in data.items() if k not in {"loopId", "leaseId"}})


def question(db: Session, loop: AgentLoop, data: dict) -> dict:
    run = db.get(WorkflowRun, loop.run_id)
    if run and run.workflow_type in _CONSULTATIONS:
        raise denied()
    body = HumanDecisionRequest.model_validate(
        {
            "reason": data.get("reason", "USER_DECISION"),
            "options": data.get("options", []),
            "question": data["question"],
        }
    ).model_dump(mode="json")
    row = plan(db, loop, data["idempotency_key"], "QUESTION", body)
    if row.result_json is not None:
        return row.result_json
    if loop.status != "RUNNING":
        raise conflict()
    contract = action(db, loop, "contract")
    if contract and contract.request_json.get("reviewFeedback"):
        from app.application.art_direction import _art_review_feedback
        from app.application.harness_delivery import registered

        active = registered(loop.id)
        callback = active.feedback if active and active.feedback else _art_review_feedback
        attempts = len(
            list(
                db.scalars(
                    select(AgentLoopAction.id).where(
                        AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind == "QUESTION"
                    )
                )
            )
        )
        try:
            row.result_json = {
                "feedback": callback(HumanDecisionRequest.model_validate(body), attempts).data
            }
        except DomainError as exc:
            row.result_json = {"code": exc.code}
        return row.result_json
    turn = (loop.session_state_json or {}).get("turn", 0)
    if data["idempotency_key"] != "initial-question":
        turn += 1
    request = AgentLoopQuestion(
        loop_id=loop.id, model_turn=turn, input_sha256=loop.input_sha256, question_json=body
    )
    db.add(request)
    db.flush()
    loop.status = "WAITING_HUMAN"
    loop.outcome_json = outcome(loop, {"status": "HUMAN_REVIEW"}) | {
        "question_id": str(request.id),
        "human_request": body,
        "model_turns": turn,
    }
    row.result_json = {"questionId": str(request.id)}
    return row.result_json


def outcome(loop: AgentLoop, data: dict) -> dict:
    status = data["status"]
    result = {
        **{
            key: field.default
            for key, field in AgentLoopResult.model_fields.items()
            if not field.is_required()
        },
        "status": status,
        "run_id": str(loop.run_id),
        "project_id": str(loop.project_id),
        "loop_id": str(loop.id),
        "agent_name": loop.seed_json["agent_name"],
        "stage": loop.seed_json["stage"],
        "input_sha256": loop.input_sha256,
        "model_turns": (loop.session_state_json or {}).get("turn", 0),
    }
    if status == "COMPLETED":
        result["result"] = data.get("result")
    elif status == "HUMAN_REVIEW":
        result.update(
            {
                k: v
                for k, v in (loop.outcome_json or {}).items()
                if k in {"human_request", "question_id"}
            }
        )
    elif status == "WAITING_EXTERNAL":
        result["waiting_for"] = data["result"]["waiting_for"]
    else:
        result.update(status="STOPPED", stop_code=data.get("code", "AGENT_CANCELLED"))
    return result


def finish_loop(db: Session, loop: AgentLoop, data: dict) -> None:
    status = data["status"]
    if status == "HUMAN_REVIEW":
        status = "WAITING_HUMAN"
    if status not in {"COMPLETED", "STOPPED", "CANCELLED", "WAITING_HUMAN", "WAITING_EXTERNAL"}:
        raise conflict()
    if loop.status == "WAITING_HUMAN" and status not in {"WAITING_HUMAN", "CANCELLED"}:
        raise conflict()
    if status == "COMPLETED":
        contract = action(db, loop, "contract")
        if contract and contract.request_json["delivery"] == "text":
            if not any(
                (model.result_json or {}).get("message")
                for model in db.scalars(
                    select(AgentLoopAction).where(
                        AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind == "MODEL"
                    )
                )
            ):
                raise conflict()
        elif not any(
            a.result_json
            and a.result_json.get("accepted")
            and a.result_json["result"] == data.get("result")
            for a in db.scalars(
                select(AgentLoopAction).where(
                    AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind == "SUBMIT"
                )
            )
        ):
            raise conflict()
    run = db.get(WorkflowRun, loop.run_id)
    if run and run.workflow_type in _CONSULTATIONS:
        if status not in {"COMPLETED", "STOPPED", "CANCELLED"} or not run.agent_state_json:
            raise conflict()
        scope = scope_for_run(run, loop.project_id)
        if status == "COMPLETED":
            state = transition_agent_step(
                run.agent_state_json,
                scope,
                expected_revision=run.agent_state_json["revision"],
                step_id=loop.seed_json["stage"],
                target="SUCCEEDED",
            )
        else:
            state = terminate_agent_state(
                run.agent_state_json,
                scope,
                reason="CANCELLED" if status == "CANCELLED" else "EXECUTION_FAILED",
            )
            run.error_code = data.get("code", "AGENT_CANCELLED")
        run.agent_state_json = state.model_dump(mode="json")
        run.status = state.status
        run.revision += 1
    elif status == "STOPPED" and data.get("code") == "ACCOUNT_BALANCE_INSUFFICIENT":
        status = "RECOVERY_REQUIRED"
    loop.status = status
    loop.outcome_json = outcome(loop, data)
    loop.lease_token = None
    loop.lease_expires_at = None


_CHILDREN: dict[str, tuple[str, AgentStepId]] = {
    "art_director": ("visual_consultation", "storyboard"),
    "director": ("visual_consultation", "storyboard"),
    "screenwriter": ("script_consultation", "script"),
    "continuity_reviewer": ("visual_consultation", "storyboard"),
}
_CONSULTATIONS = {kind for kind, _ in _CHILDREN.values()}


def delegate(
    db: Session, loop: AgentLoop, run: WorkflowRun, data: dict, settings: Settings
) -> dict:
    agent, task = data["agent"], data["task"]
    contract = action(db, loop, "contract")
    parent = db.get(AgentRunLimit, run.id)
    assert parent is not None
    if (
        not contract
        or agent not in contract.request_json["delegates"]
        or agent not in _CHILDREN
        or (loop.seed_json["agent_name"], agent) != ("director", "art_director")
        and loop.seed_json["agent_name"] != "producer"
        or data.get("parentRunId") != str(run.id)
        or data.get("rootRunId") != str(parent.root_run_id)
        or not isinstance(task, str)
        or not 1 <= len(task.strip()) <= 4000
    ):
        raise denied()
    row = plan(db, loop, data["idempotency_key"], "DELEGATE", {"agent": agent, "task": task})
    if row.result_json is not None:
        request = row.result_json["request"]
        previous = db.get(AgentLoop, UUID(request["loopId"]))
        if (
            not previous
            or str(previous.run_id) != request["runId"]
            or previous.project_id != loop.project_id
        ):
            raise conflict()
        if previous.status in {"COMPLETED", "STOPPED", "CANCELLED"}:
            saved = previous.outcome_json
            if not saved:
                raise conflict()
            return {
                "request": request,
                "outcome": (
                    {"status": "COMPLETED", "result": saved["result"]}
                    if previous.status == "COMPLETED"
                    else {"status": previous.status, "code": saved["stop_code"]}
                ),
            }
        return {
            "request": request,
            "scope": encode_run_scope(settings.internal_harness_secret, row.result_json["scope"]),
        }
    root = db.get(AgentRunLimit, parent.root_run_id)
    assert root is not None
    limits = AgentRunLimits.model_validate(root.limits_json)
    if (
        parent.depth >= limits.max_delegation_depth
        or delegation_count(db, root.run_id) >= limits.max_delegations
    ):
        raise DomainError("AGENT_DELEGATION_LIMIT", "委派次数已达上限", 409)
    workflow, stage = _CHILDREN[agent]
    key = "delegation-" + row.id.hex
    payload = {
        "created_by": loop.actor_id,
        "task": task,
        **{
            k: run.input_json[k]
            for k in ("_text_service", "narrative_context")
            if k in run.input_json
        },
    }
    child = WorkflowRun(
        id=uuid4(),
        episode_id=run.episode_id,
        workflow_type=workflow,
        status="RUNNING",
        trace_id=run.trace_id,
        idempotency_key=key,
        request_fingerprint=digest(payload),
        input_json=payload,
    )
    db.add(child)
    db.flush()
    scope = scope_for_run(child, loop.project_id)
    child.agent_state_json = transition_agent_step(
        initial_agent_state(scope), scope, expected_revision=0, step_id=stage, target="RUNNING"
    ).model_dump(mode="json")
    db.flush()
    # Delegated advice has no publishing or media grant.
    schema = {
        "type": "object",
        "properties": {"advice": {"type": "string", "minLength": 1}},
        "required": ["advice"],
        "additionalProperties": False,
    }
    seed = AgentModelRequest(
        run_id=child.id,
        agent_name=agent,
        stage=stage,
        operation_key=key,
        agent_version=child.workflow_version,
        prompt_version="consultation",
        result_schema_version="advice",
        system_instruction="仅提供建议",
        messages=[AgentUserMessage(data={"task": task})],
    )
    identity = prepare_loop(db, seed, "submit_result", schema, parent_id=run.id)
    request = {
        "runId": str(child.id),
        "loopId": str(identity.loop_id),
        "stepKey": key,
        "agent": agent,
        "stage": stage,
        "phase": "consultation",
        "domainTools": [],
        "seed": task,
        "delivery": "submit_result",
        "schema": schema,
        "parentRunId": str(run.id),
        "rootRunId": str(parent.root_run_id),
    }
    row.result_json = {"request": request, "scope": identity.model_dump(mode="json")}
    return {
        "request": request,
        "scope": encode_run_scope(settings.internal_harness_secret, identity),
    }
