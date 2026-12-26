"""Pi transports model traffic. Only the existing gateway admits and bills it."""

import json
import re
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.application import model_gateway
from app.application.gateway_accounting import latest_receipt
from app.application.harness_control import action, conflict, denied, plan
from app.application.model_services import run_settings
from app.application.production_versions import text_settings
from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.agent_limits import AgentExecutionContext, AgentRunLimits
from app.domain.agent_model import AgentModelCapabilities
from app.domain.model_gateway import GatewayCapabilities, GatewayRequest, GatewayRoute, GatewayUsage
from app.domain.model_suppliers import chat_options
from app.domain.versions import digest
from app.persistence.agent_limits import AgentAction
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.models import WorkflowRun
from app.providers.network import validate_endpoint


def check_limits(db: Session, loop: AgentLoop, kind: str) -> None:
    # Bound one Pi loop, including reentry. Root accounting spans many independent
    # scenes, critiques and child runs. The gateway enforces the shared budget.
    limits = AgentRunLimits()
    counts = {
        key: count
        for key, count in db.execute(
            select(AgentAction.kind, func.count())
            .where(
                AgentAction.run_id == loop.run_id,
                AgentAction.step_key.startswith(f"loop:{loop.operation_sha256}:"),
            )
            .group_by(AgentAction.kind)
        )
    }
    maximum = limits.max_model_calls if kind == "MODEL" else limits.max_tool_calls
    if counts.get(kind, 0) >= maximum or sum(counts.values()) >= min(
        limits.max_calls, limits.max_agent_calls
    ):
        raise DomainError("AGENT_CALL_LIMIT", "运行调用已达限制", 409)


def connection(settings: Settings, cap: AgentModelCapabilities | None, saved: bool) -> dict:
    options: dict = {}
    profile = chat_options(settings)
    if profile and profile.disable_thinking:
        options["thinking"] = {"type": "disabled"}
    if profile and profile.require_parameters:
        options["provider"] = {"require_parameters": True}
    if profile and profile.reasoning_split:
        options["reasoning_split"] = True
    if settings.llm_protocol not in {
        "openai_chat",
        "qwen_chat",
        "openai_responses",
        "gemini",
        "anthropic",
    }:
        raise DomainError("GATEWAY_CAPABILITY_REJECTED", "未声明的模型协议", 422)
    return {
        "model": settings.llm_model,
        "supplier": settings.llm_supplier,
        "protocol": settings.llm_protocol,
        "apiKey": settings.llm_api_key.get_secret_value(),
        "baseUrl": validate_endpoint(settings.llm_base_url, allow_private=saved),
        "savedEndpoint": saved,
        "responseFormat": settings.llm_response_format,
        "chatOptions": options,
        "structuredWithVisualTools": cap.structured_output_with_visual_tools if cap else False,
        "assistantFields": list(profile.assistant_fields) if profile else [],
        "timeoutMs": int(settings.llm_timeout_seconds * 1000),
        "capabilities": {
            "tools": cap.tools if cap else False,
            "maxInputImages": cap.max_input_images if cap else 0,
            "maxImageBytes": cap.max_image_bytes if cap else None,
            "maxTotalImageBytes": cap.max_total_image_bytes if cap else None,
        },
    }


def identity(loop: AgentLoop, data: dict) -> tuple[str, dict]:
    step, turn, checksum = data["stepKey"], data["turn"], data["requestSha256"]
    if (
        step != loop.seed_json["operation_key"]
        or data["runId"] != str(loop.run_id)
        or type(turn) is not int
        or turn < 0
        or not re.fullmatch("[0-9a-f]{64}", checksum)
    ):
        raise denied()
    return f"model:{turn}", {"requestSha256": checksum, "stepKey": step, "turn": turn}


def image_ids(db: Session, loop: AgentLoop, *, before: str | None = None) -> list[str]:
    ids = [i for m in loop.seed_json["messages"] for i in m.get("image_file_ids", [])]
    for row in db.scalars(
        select(AgentLoopAction)
        .where(AgentLoopAction.loop_id == loop.id, AgentLoopAction.kind == "TOOL")
        .order_by(AgentLoopAction.created_at, AgentLoopAction.id)
    ):
        if row.action_key == before:
            break
        if row.result_json and row.result_json.get("status") == "SUCCEEDED":
            ids.extend((row.result_json["result"] or {}).get("image_file_ids", []))
    return list(dict.fromkeys(ids))


def admit(db: Session, settings: Settings, run: WorkflowRun, loop: AgentLoop, data: dict) -> dict:
    key, payload = identity(loop, data)
    prior = action(db, loop, key)
    ids = image_ids(db, loop) if not prior else prior.request_json.get("images", [])
    payload["images"] = ids
    row = plan(db, loop, key, "MODEL", payload)
    while row.gateway_call_id:
        receipt = latest_receipt(db, row.gateway_call_id)
        if (
            receipt
            and receipt.status == "FAILED"
            and row.result_json
            and row.result_json.get("feedback")
        ):
            return {"replayedCorrection": row.result_json["feedback"]}
        if (
            receipt
            and receipt.status == "SUCCEEDED"
            and row.result_json
            and row.result_json.get("message")
        ):
            return {"replayedMessage": row.result_json["message"]}
        if not receipt or receipt.status != "NOT_ACCEPTED" or receipt.actual_cost != 0:
            raise DomainError("GATEWAY_RECONCILIATION_REQUIRED", "模型调用结果需要对账", 409)
        # Reconciled zero-cost attempts remain immutable, including their unknown result.
        row = plan(db, loop, "retry:" + str(row.gateway_call_id), "MODEL", payload)
    check_limits(db, loop, "MODEL")
    contract = action(db, loop, "contract")
    text = bool(contract and contract.request_json["delivery"] == "text")
    if text and data["turn"] != 0:
        raise denied()
    snapshot = run.input_json.get("_text_service")
    selected = run_settings(text_settings(db, loop.project_id, run, settings), snapshot, db)
    cap = selected.llm_agent_capabilities
    if snapshot and snapshot.get("agent_capabilities"):
        cap = AgentModelCapabilities.model_validate(snapshot["agent_capabilities"])
    if (
        not selected.llm_api_key.get_secret_value()
        or (not text and (cap is None or not cap.tools))
        or (cap and (cap.supplier != selected.llm_supplier or cap.model != selected.llm_model))
    ):
        raise DomainError("GATEWAY_CAPABILITY_REJECTED", "未声明所需的模型路由或工具能力", 422)
    from app.application.model_services import recheck_text_credential

    recheck_text_credential(db, run.id, snapshot, selected)
    wire = connection(selected, cap, bool(snapshot))
    if contract and text and not contract.request_json["schema"]:
        wire["responseFormat"] = "text"
    stage = loop.seed_json["stage"]
    parameters = (
        {
            "input_images": len(ids),
            **{
                k: loop.seed_json[k]
                for k in ("agent_version", "prompt_version", "result_schema_version")
            },
            "result_schema_sha256": digest(contract.request_json["schema"])
            if contract
            else loop.result_schema_sha256,
        }
        if not text
        else {}
    )
    route = GatewayRoute(
        provider=selected.llm_supplier,
        model=selected.llm_model,
        config_version=digest({k: v for k, v in wire.items() if k != "apiKey"}),
        credential_source="ACCOUNT_SNAPSHOT" if snapshot else "SERVER",
        capabilities=GatewayCapabilities(
            version=loop.seed_json["protocol_version"],
            tasks=frozenset({stage}),
            parameters=frozenset(parameters),
            agent=cap,
        ),
    )
    execution = AgentExecutionContext(
        run_id=run.id,
        agent_name=loop.seed_json["agent_name"],
        stage=stage,
        step_key=f"loop:{loop.operation_sha256}:{data['turn']}",
    )
    request = GatewayRequest(
        project_id=loop.project_id,
        episode_id=run.episode_id,
        actor=loop.actor_id,
        workflow_id=run.id,
        operation_key=(
            f"text:{run.id}:{loop.seed_json['operation_key'][5:]}"
            if text
            else f"pi:{loop.id}:{key}"
        ),
        task=stage,
        input_sha256=payload["requestSha256"],
        execution=execution,
        parameters=parameters,
        authorized_routes=frozenset({model_gateway.route_id(route)}),
    )
    call = model_gateway.admit(db, request, route, selected.model_gateway_policy)
    row.gateway_call_id = call.id
    return {"callId": str(call.id), "connection": wire}


def _invalid_delivery(
    db: Session, settings: Settings, loop: AgentLoop, message: dict
) -> str | None:
    from jsonschema import Draft202012Validator
    from pydantic import ValidationError
    from referencing import Registry

    from app.application.harness_delivery import registered
    from app.domain.generation_requests import safe_metadata
    from app.providers.schema_diagnostics import schema_validation_issues

    contract = action(db, loop, "contract")
    if not contract or not contract.request_json.get("result"):
        return None
    delivery = contract.request_json["delivery"]
    schema = contract.request_json["schema"]
    for part in message["content"]:
        if part.get("type") != "toolCall" or part.get("name") != delivery:
            continue
        args = part.get("arguments")
        active = registered(loop.id)
        model = active.wire() if active else None
        if not active and delivery in {"submit_scene_draft", "submit_director_plan"}:
            from app.application.harness_delivery import director_submission

            run = db.get(WorkflowRun, loop.run_id)
            assert run
            submission = director_submission(db, settings, run, loop, delivery)
            if submission:
                model = submission.model
        try:
            safe_metadata(args)
            if model:
                model.model_validate_json(json.dumps(args), strict=True)
            if not Draft202012Validator(schema, registry=Registry()).is_valid(args):
                return "FINAL_SCHEMA"
            if delivery == "submit_continuity_report":
                # A valid UUID alone cannot prove the latest comparison came from this loop.
                from app.application.continuity_report import REVIEW_OUTPUT
                from app.application.harness_delivery import project

                project(db, loop, REVIEW_OUTPUT, args)
        except ValidationError as exc:
            issues = schema_validation_issues(
                schema, exc.errors(include_input=False, include_context=False, include_url=False)
            )
            if delivery in {"submit_scene_draft", "submit_director_plan"}:
                if (
                    isinstance(args, dict)
                    and {"decision", "human_request", "result"} <= args.keys()
                ):
                    return "FINAL_SCHEMA $:value_error"
                issues = tuple(issue.replace("$", "$.result", 1) for issue in issues)
            return "FINAL_SCHEMA " + " ".join(issues)
        except ValueError:
            return "FINAL_SCHEMA $:value_error"
    return None


def settle(db: Session, settings: Settings, loop: AgentLoop, data: dict) -> dict | None:
    _, payload = identity(loop, data)
    call_id = UUID(data["callId"])
    row = db.scalar(
        select(AgentLoopAction).where(
            AgentLoopAction.loop_id == loop.id,
            AgentLoopAction.gateway_call_id == call_id,
            AgentLoopAction.kind == "MODEL",
        )
    )
    if row:
        payload["images"] = row.request_json.get("images", [])
    if not row or row.gateway_call_id != call_id or row.request_json != payload:
        raise conflict()
    message, error = data.get("message"), data.get("errorCode")
    raw = data["usage"]
    if not isinstance(raw, dict) or (message is None) == (error is None):
        raise conflict()
    checksum = digest({"usage": raw, "message": message, "errorCode": error})
    if row.result_json is not None:
        if row.result_json.get("settlement") != checksum:
            raise conflict()
        return None
    if error is not None and not re.fullmatch("[A-Z_]{2,64}", error):
        raise conflict()
    if message is not None and (
        not isinstance(message, dict)
        or message.get("role") != "assistant"
        or not isinstance(message.get("content"), list)
        or message.get("usage", raw) != raw
    ):
        raise conflict()
    diagnostic = data.get("diagnostic")
    if diagnostic not in {None, "CHAT_ENVELOPE", "TOOL_CALLS", "FINAL_JSON", "FINAL_SCHEMA"}:
        raise conflict()
    if message and (issues := _invalid_delivery(db, settings, loop, message)):
        diagnostic = issues
        error = "INVALID_RESPONSE"
        message = None
    rejected = {
        "PROVIDER_AUTHENTICATION_FAILED",
        "PROVIDER_INSUFFICIENT_BALANCE",
        "PROVIDER_ACCESS_DENIED",
        "PROVIDER_RATE_LIMITED",
        "PROVIDER_QUOTA_EXHAUSTED",
        "PROVIDER_REJECTED",
    }
    if error in rejected and not (raw.get("input") or raw.get("output")):
        status = "NOT_ACCEPTED"
        usage = GatewayUsage(actual_cost=Decimal("0"))
    elif error == "UNKNOWN_OUTCOME":
        status = "RESULT_UNKNOWN"
        usage = GatewayUsage()
    else:
        status = "FAILED" if error else "SUCCEEDED"
        cost = raw.get("cost", {}).get("total") or None
        usage = GatewayUsage(
            input_tokens=raw.get("input"),
            output_tokens=raw.get("output"),
            cache_read_tokens=raw.get("cacheRead") or None,
            cache_write_tokens=raw.get("cacheWrite") or None,
            actual_cost=Decimal(str(cost)).quantize(Decimal("0.000001"))
            if cost is not None
            else None,
        )
    run = db.get(WorkflowRun, loop.run_id)
    assert run is not None
    policy = text_settings(db, loop.project_id, run, settings).model_gateway_policy
    model_gateway.finish(
        db,
        call_id,
        status,
        usage,
        policy,
        "PROVIDER_UNAVAILABLE" if error == "UNKNOWN_OUTCOME" else error,
        invalid_response_evidence=diagnostic,
    )
    feedback = None
    if error == "INVALID_RESPONSE" and diagnostic and diagnostic != "CHAT_ENVELOPE":
        from app.application.harness_delivery import correction

        feedback = correction(
            db,
            settings,
            run,
            loop,
            "GATEWAY_INVALID_RESPONSE",
            diagnostic.removeprefix("FINAL_SCHEMA "),
        )
    row.result_json = {
        "feedback": feedback,
        "status": status,
        "settlement": checksum,
        "message": message,
        "errorCode": error,
    }
    if feedback:
        return {"errorCode": error, "feedback": feedback}
    if error and not data.get("errorCode"):
        return {"errorCode": error}
    return None
