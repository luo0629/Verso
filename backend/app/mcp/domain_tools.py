"""Live leased MCP tools. Durable execution and authorization stay in AgentToolRegistry."""

import json
import re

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
from app.application.harness_auth import RunScope
from app.application.harness_control import action, conflict, plan
from app.application.harness_gateway import check_limits, image_ids
from app.application.shared_agent_reads import PROJECT_READ_TOOLS, with_project_reads
from app.core.config import Settings
from app.domain.agent_tools import CHECK_TOOL, AgentToolCall
from app.domain.versions import digest
from app.persistence.agent_loops import AgentLoop
from app.persistence.models import WorkflowRun

_READS = {t.name for t in PROJECT_READ_TOOLS}


def catalog(
    db: Session, settings: Settings, run: WorkflowRun, scope: RunScope
) -> tuple[AgentToolDefinition, ...]:
    from app.application.harness_delivery import registered

    active = registered(scope.loop_id)
    loop = db.get(AgentLoop, scope.loop_id)
    assert loop
    contract = action(db, loop, "contract")
    allowed = contract.request_json.get("tools") if contract else None
    registry = (
        active.registry
        if active
        else with_project_reads(
            build_agent_tool_registry(settings=settings).with_tools(concept_tools(settings))
        )
    )
    tools = available_agent_tools(
        db, registry, run.id, scope.agent_name, scope.actor_id, scope.stage
    )
    return tuple(
        director_check_tool(settings, run.workflow_version) if t.name == CHECK_TOOL else t
        for t in tools
        if (allowed is None or t.name in allowed)
        and (t.name != "verso_query_story_facts" or run.input_json.get("narrative_context"))
    )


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
        "annotations": {"readOnlyHint": tool.name in _READS or tool.name == CHECK_TOOL},
    }


def content(value: dict, error: bool = False) -> dict:
    return {
        "structuredContent": value,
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
        return value
    version = data.get("content_sha256") or data.get("storyboard_sha256") or digest(data)
    result = value | {"version_sha256": version}
    fields = ("manifest_id", "source_id", "sha256", "summary")
    if all(data.get(k) for k in fields):
        result.update({k: data[k] for k in fields})
        result["optional"] = True
    return result


def invoke(
    db: Session, registry: AgentToolRegistry, scope: RunScope, loop: AgentLoop, params: dict
) -> dict:
    name = params["name"]
    if not isinstance(name, str) or not registry.get(name):
        return content({"code": "AGENT_NOT_ALLOWED"}, True)
    key = params["_meta"]["idempotency_key"]
    if not re.fullmatch("loop-[0-9a-f]{64}", key):
        return content({"code": "INVALID_IDEMPOTENCY_KEY"}, True)
    call = AgentToolCall(
        run_id=scope.run_id,
        tool_name=name,
        idempotency_key=key,
        arguments=params.get("arguments", {}),
    )
    if (
        name == CHECK_TOOL
        and call.arguments.get("operation_key") != loop.seed_json["operation_key"]
    ):
        return content({"code": "DIRECTOR_REVISION_SCOPE"}, True)
    row = plan(db, loop, key, "TOOL", call.model_dump(mode="json"))
    if agent_tool_is_pending(db, registry, scope.agent_name, call, scope.actor_id, scope.stage):
        plan(db, loop, "wait:" + key, "WAIT", row.request_json)
        return content({"status": "PENDING_EXTERNAL", "waiting_for": row.request_json})
    if not row.result_json:
        check_limits(db, loop, "TOOL")
    feedback = execute_agent_tool(
        db,
        registry,
        scope.agent_name,
        call,
        step_key=f"loop:{loop.operation_sha256}:{(loop.session_state_json or {}).get('turn', 0)}",
    )
    if row.result_json is None:
        row.result_json = feedback.model_dump(mode="json")
    if feedback.error:
        response = content(feedback.error.model_dump(mode="json"), True)
        response["content"] = content(feedback.model_dump(mode="json"))["content"]
        return response
    if row.result_json != feedback.model_dump(mode="json") or not isinstance(feedback.result, dict):
        raise conflict()
    response = content(read_metadata(feedback.result) if name in _READS else feedback.result)
    contract = action(db, loop, "contract")
    if contract and "tools" in contract.request_json:
        from app.application.agent_runtime.execution import image_block
        from app.application.context_images import load_context_images
        from app.application.harness_delivery import after_tool
        from app.domain.agent_tools import EvidenceReceipt, RetrieveEvidenceResult

        run = db.get(WorkflowRun, scope.run_id)
        assert run
        settings = db.info["settings"]
        response["content"] = content(feedback.model_dump(mode="json"))["content"]
        definition = registry.get(name)
        if definition and issubclass(definition.result_model, EvidenceReceipt):
            from app.application.agent_memory import project_agent_memory
            from app.application.agent_runtime_state import scope_for_run
            from app.application.context_evidence import read_trace
            from app.domain.agent_state import state_for_scope, transition_agent_step

            retrieved = definition.result_model.model_validate(feedback.result)
            assert isinstance(retrieved, EvidenceReceipt)
            observation = action(db, loop, "memory:" + key)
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
            response["structuredContent"] = {
                **response["structuredContent"],
                "evidence": observation.request_json["evidence"],
            }
            response["content"] = content(
                feedback.model_dump(mode="json") | observation.request_json
            )["content"]
            # Only reuse the same authorized file. Different references can have identical pixels.
            if isinstance(retrieved, RetrieveEvidenceResult) and retrieved.image_file_ids:
                previous = set(image_ids(db, loop, before=key))
                images = load_context_images(
                    db,
                    settings,
                    run,
                    scope.stage,
                    scope.actor_id,
                    [i for i in retrieved.image_file_ids if str(i) not in previous],
                    through_round=retrieved.evidence_round,
                )
                response["content"].extend(image_block(img) for img in images.values())
        if contract.request_json.get("afterTools"):
            terminal = after_tool(db, settings, run, loop, key)
            if terminal:
                response["structuredContent"] = {
                    **response["structuredContent"],
                    "completion": terminal,
                }
    return response
