"""Signed per-loop domain tools. Durable execution and authorization stay in AgentToolRegistry."""

import json
import re

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.agent_tools import (
    AgentToolDefinition,
    AgentToolRegistry,
    agent_tool_is_pending,
    available_agent_tools,
    build_agent_tool_registry,
    execute_agent_tool,
)
from app.application.art_concepts import concept_tools
from app.application.director_checks import director_check_tool
from app.application.gateway_accounting import latest_receipt
from app.application.harness_auth import RunScope
from app.application.harness_control import action, conflict, plan
from app.application.harness_gateway import check_limits, image_ids
from app.application.shared_agent_reads import PROJECT_READ_TOOLS, with_project_reads
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_tools import (
    CHECK_TOOL,
    AgentToolCall,
    AgentToolError,
    EvidenceReceipt,
    RetrieveEvidenceResult,
)
from app.domain.versions import digest
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.models import WorkflowRun

_READS = {t.name for t in PROJECT_READ_TOOLS}


_DEDUPLICATE = {"verso_read_content", "verso_read_shot_context"}
_RESERVED = {"load_skill", "request_human_decision", "delegate_agent", "consult_art_director"}
_NAME = re.compile("[a-z][a-z0-9_]{0,63}")


def validate_names(names: tuple[str, ...]) -> None:
    if len(names) > 64 or any(not _NAME.fullmatch(n) for n in names):
        raise DomainError("INVALID_TOOL_CATALOG", "工具目录无效", 409)
    if len(set(names)) != len(names):
        raise DomainError("DUPLICATE_TOOL", "工具名称重复", 409)
    if any(n.startswith("submit_") or n in _RESERVED for n in names):
        raise DomainError("RESERVED_TOOL", "领域工具不能占用本地名称", 409)


def validate_envelope(op: str, data: dict) -> None:
    expected = {"loopId", "leaseId"}
    if op == "invoke-tool":
        expected.update(("callId", "name", "arguments", "idempotency_key"))
        if (
            not isinstance(data.get("arguments"), dict)
            or not _NAME.fullmatch(data.get("name", ""))
            or not re.fullmatch("[!-~]{1,512}", data.get("callId", ""))
            or not re.fullmatch("loop-[0-9a-f]{64}", data.get("idempotency_key", ""))
        ):
            raise ValueError
    if data.keys() != expected:
        raise ValueError


def declaration(tool: AgentToolDefinition) -> dict:
    return {
        "name": tool.name,
        "description": tool.parameters_model.__doc__ or tool.name,
        "inputSchema": tool.parameters_model.model_json_schema(),
        **(
            {"outputSchema": tool.result_model.model_json_schema() | {"additionalProperties": True}}
            if tool.name in _READS
            else {}
        ),
        "kind": "project_read" if tool.name in _READS else "domain_action",
        "deduplicateReads": tool.name in _DEDUPLICATE,
    }


def _catalog(
    db: Session, settings: Settings, run: WorkflowRun, scope: RunScope, loop: AgentLoop
) -> tuple[AgentToolRegistry, dict]:
    from app.application.harness_delivery import registered

    contract = action(db, loop, "contract")
    if not contract or contract.kind != "CONTRACT" or "tools" not in contract.request_json:
        raise conflict()
    allowed = tuple(contract.request_json["tools"])
    validate_names(allowed)
    active = registered(scope.loop_id)
    registry = (
        active.registry
        if active
        else with_project_reads(
            build_agent_tool_registry(settings=settings).with_tools(concept_tools(settings))
        )
    )
    live = available_agent_tools(
        db, registry, run.id, scope.agent_name, scope.actor_id, scope.stage, required_grants=allowed
    )
    tools = [
        director_check_tool(settings, run.workflow_version) if t.name == CHECK_TOOL else t
        for t in live
        if t.name in allowed
        and (t.name != "verso_query_story_facts" or run.input_json.get("narrative_context"))
    ]
    tools.sort(key=lambda t: t.name)
    validate_names(tuple(t.name for t in tools))
    payload = {"tools": [declaration(tool) for tool in tools]}
    row = action(db, loop, "tool-catalog")
    if (
        row is None
        and db.scalar(
            select(AgentLoopAction.id).where(
                AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind == "MODEL"
            )
        )
        is None
        and not (loop.session_state_json or {}).get("turn")
    ):
        row = plan(db, loop, "tool-catalog", "TOOL_CATALOG", payload)
    if (
        not row
        or row.kind != "TOOL_CATALOG"
        or row.request_sha256 != digest(payload)
        or row.request_json != payload
        or row.result_json is not None
        or row.gateway_call_id
    ):
        raise DomainError("AGENT_TOOL_CATALOG_CHANGED", "工具目录与冻结声明不符", 409)
    return AgentToolRegistry(tools), payload | {"catalogSha256": row.request_sha256}


def tool_catalog(
    db: Session, settings: Settings, run: WorkflowRun, scope: RunScope, loop: AgentLoop
) -> dict:
    return _catalog(db, settings, run, scope, loop)[1]


def content(value: dict, details: dict, error: bool = False) -> dict:
    return {
        "details": details,
        "isError": error,
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ),
            }
        ],
    }


def read_metadata(value: dict) -> dict:
    data = value.get("data", value)
    if not isinstance(data, dict):
        return {"version_sha256": digest(value)}
    version = data.get("content_sha256") or data.get("storyboard_sha256") or digest(data)
    result = {"version_sha256": version}
    fields = ("manifest_id", "source_id", "sha256", "summary")
    if all(isinstance(data.get(k), str) and data[k].strip() for k in fields) and re.fullmatch(
        "[a-f0-9]{64}", data["sha256"]
    ):
        result.update({k: data[k] for k in fields})
        if type(data.get("source_index")) is int and data["source_index"] >= 0:
            result["source_index"] = data["source_index"]
        result["optional"] = True
    return result


def _reject(code: str) -> dict:
    error = AgentToolError(code=code, message="工具请求不符合当前授权或合同").model_dump(
        mode="json"
    )
    return content(error, error, True)


def _verify_call(db: Session, loop: AgentLoop, data: dict) -> tuple[int, list[dict]]:
    turn = (loop.session_state_json or {}).get("turn", 0)
    ledger = None
    model = action(db, loop, f"model:{turn}")
    while model and model.gateway_call_id:
        ledger = latest_receipt(db, model.gateway_call_id)
        if not ledger or ledger.status != "NOT_ACCEPTED" or ledger.actual_cost != 0:
            break
        model = action(db, loop, "retry:" + str(model.gateway_call_id))
    if (
        not model
        or model.kind != "MODEL"
        or not model.gateway_call_id
        or not ledger
        or ledger.status != "SUCCEEDED"
        or model.request_sha256 != digest(model.request_json)
        or model.request_json.get("stepKey") != loop.seed_json["operation_key"]
        or model.request_json.get("turn") != turn
        or not model.result_json
        or model.result_json.get("status") != "SUCCEEDED"
    ):
        raise conflict()
    message = model.result_json.get("message")
    if (
        not isinstance(message, dict)
        or not isinstance(message.get("content"), list)
        or (
            "usage" in message
            and model.result_json.get("settlement")
            != digest({"message": message, "usage": message["usage"], "errorCode": None})
        )
    ):
        raise conflict()
    batch = [p for p in message["content"] if isinstance(p, dict) and p.get("type") == "toolCall"]
    calls = [p for p in batch if p.get("id") == data["callId"]]
    if (
        data["idempotency_key"]
        != "loop-" + digest([loop.seed_json["operation_key"], data["callId"]])
        or len(calls) != 1
        or calls[0].get("name") != data["name"]
        or digest(calls[0].get("arguments")) != digest(data["arguments"])
    ):
        raise conflict()
    return turn, batch


def invoke(
    db: Session, settings: Settings, run: WorkflowRun, scope: RunScope, loop: AgentLoop, data: dict
) -> dict:
    try:
        registry, _ = _catalog(db, settings, run, scope, loop)
    except DomainError as exc:
        if exc.code == "USER_NOT_AUTHORIZED":
            return _reject("AGENT_NOT_ALLOWED")
        raise
    name, key = data["name"], data["idempotency_key"]
    turn, batch = _verify_call(db, loop, data)
    definition = registry.get(name)
    if not definition:
        return _reject("AGENT_NOT_ALLOWED")
    try:
        call = AgentToolCall(
            run_id=scope.run_id, tool_name=name, idempotency_key=key, arguments=data["arguments"]
        )
    except ValidationError:
        return _reject("INVALID_ARGUMENTS")
    if (
        name == CHECK_TOOL
        and call.arguments.get("operation_key") != loop.seed_json["operation_key"]
    ):
        return _reject("DIRECTOR_REVISION_SCOPE")
    row = plan(db, loop, key, "TOOL", call.model_dump(mode="json"))
    replay = row.result_json is not None
    if not replay:
        if agent_tool_is_pending(db, registry, scope.agent_name, call, scope.actor_id, scope.stage):
            plan(db, loop, "wait:" + key, "WAIT", row.request_json)
            waiting = {"status": "PENDING_EXTERNAL", "waiting_for": row.request_json}
            return content(waiting, waiting)
        check_limits(db, loop, "TOOL")
    with db.begin_nested():
        feedback = execute_agent_tool(
            db,
            registry,
            scope.agent_name,
            call,
            step_key=f"loop:{loop.operation_sha256}:{turn}",
            require_receipt=replay,
        )
        receipt = feedback.model_dump(mode="json")
        if feedback.error:
            code = feedback.error.code
            if code in {"FORBIDDEN", "AGENT_SCOPE_INVALID", "CONTEXT_SCOPE_NOT_ALLOWED"}:
                raise DomainError(code, "工具调用未获授权", 403)
            if code in {"IDEMPOTENCY_CONFLICT", "INVOCATION_RECORD_INVALID"}:
                raise conflict()
            if code in {
                "AGENT_CALL_LIMIT",
                "AGENT_EXECUTION_LOST",
                "AGENT_ACTION_CONFLICT",
                "WORKFLOW_NOT_ACTIVE",
                "RUN_STATE_INVALID",
            }:
                raise DomainError(code, "工具调用被拒绝", 409)
        if replay and digest(row.result_json) != digest(receipt):
            raise conflict()
        if not replay:
            row.result_json = receipt
    if feedback.error:
        return content(receipt, receipt["error"], True)
    if not isinstance(feedback.result, dict):
        raise conflict()
    metadata = read_metadata(feedback.result) if name in _READS else {}
    response = content(receipt | metadata, feedback.result | metadata)
    if issubclass(definition.result_model, EvidenceReceipt):
        from app.application.agent_memory import project_agent_memory
        from app.application.agent_runtime.execution import image_block
        from app.application.agent_runtime_state import scope_for_run
        from app.application.context_evidence import read_trace
        from app.application.context_images import load_context_images
        from app.domain.agent_state import state_for_scope, transition_agent_step

        retrieved = definition.result_model.model_validate(feedback.result)
        if isinstance(retrieved, EvidenceReceipt):
            observation = action(db, loop, "memory:" + key)
            if replay and (
                not observation
                or observation.kind != "OBSERVATION"
                or observation.request_sha256 != digest(observation.request_json)
            ):
                raise conflict()
            if observation is None:
                trace = read_trace(db, run, scope.stage, scope.actor_id, retrieved.evidence_round)
                evidence = trace["evidence"][-1:]
                if (
                    not evidence
                    or evidence[0]["manifest_id"] != str(retrieved.manifest_id)
                    or trace["startup_manifest_id"] != str(retrieved.startup_manifest_id)
                ):
                    raise conflict()
                task_scope = scope_for_run(run, scope.project_id)
                assert run.agent_state_json
                state = state_for_scope(run.agent_state_json, task_scope)
                run.agent_state_json = transition_agent_step(
                    state,
                    task_scope,
                    expected_revision=state.revision,
                    step_id=scope.stage,
                    target="RUNNING",
                    observation_ids=(retrieved.manifest_id,),
                ).model_dump(mode="json")
                memory = project_agent_memory(run, trace | {"evidence": evidence})["memory"]
                if not isinstance(retrieved, RetrieveEvidenceResult):
                    # Research results already contain the selected materials. Don't repeat
                    # full scripts and investigation snapshots in the model context.
                    evidence = [
                        {
                            "manifest_id": str(retrieved.manifest_id),
                            "evidence_round": retrieved.evidence_round,
                        }
                    ]
                observation = plan(
                    db,
                    loop,
                    "memory:" + key,
                    "OBSERVATION",
                    {"evidence": evidence, "memory": memory},
                )
            response = content(
                receipt | observation.request_json,
                feedback.result | {"evidence": observation.request_json["evidence"]},
            )
            # Only reuse the same authorized file. Different references can have identical pixels.
            if isinstance(retrieved, RetrieveEvidenceResult) and retrieved.image_file_ids:
                previous = set(image_ids(db, loop, before=key))
                images = load_context_images(
                    db,
                    settings,
                    run,
                    scope.stage,
                    scope.actor_id,
                    [i for i in dict.fromkeys(retrieved.image_file_ids) if str(i) not in previous],
                    through_round=retrieved.evidence_round,
                )
                response["content"].extend(image_block(img) for img in images.values())
    contract = action(db, loop, "contract")
    if contract and contract.request_json.get("afterTools"):
        from app.application.harness_delivery import after_tool

        terminal = after_tool(db, settings, run, loop, key, batch)
        if terminal is not None:
            response["details"]["completion"] = terminal
    return response
