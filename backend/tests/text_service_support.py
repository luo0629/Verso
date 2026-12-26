"""Use a synthetic frozen account route in adapter and Agent integration tests."""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.application import model_services
from app.application.service_credentials import store_credential
from app.domain.service_models import ServiceModelPolicy, matching_policy


def use_test_text_service(settings, monkeypatch):
    """Keep fixture project ownership while supplying a real credential snapshot."""
    if not settings.service_encryption_key.get_secret_value():
        settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    select_account = model_services.text_snapshot

    def select_fixture(db, actor):
        selected = select_account(db, actor)
        if selected is not None or settings.provider != "openai_compatible":
            return selected
        profile = {
            "supplier": settings.llm_supplier,
            "base_url": settings.llm_base_url,
            "model": settings.llm_model,
            "protocol": settings.llm_protocol,
        }
        configuration = {"kind": "text", **profile}
        existing = matching_policy(settings.service_model_policies, configuration)
        settings.service_model_policies = [
            item for item in settings.service_model_policies if item is not existing
        ] + [
            ServiceModelPolicy(**configuration, agent_capabilities=settings.llm_agent_capabilities)
        ]
        key = settings.llm_api_key.get_secret_value() or "synthetic-text-key"
        credential = store_credential(db, settings, key)
        return {
            **profile,
            "supplier_name": "",
            "response_format": settings.llm_response_format,
            "credential_id": str(credential.id),
        }

    monkeypatch.setattr(model_services, "text_snapshot", select_fixture)


def stream_body(payload, reply):
    """Frame synthetic provider completions as native stream events."""
    if not reply.is_success or "text/event-stream" in reply.headers.get("content-type", ""):
        return reply.content, reply.headers.get("content-type", "application/json")
    try:
        body = reply.json()
    except ValueError:
        return reply.content, "application/json"
    events = []
    if "choices" in body:
        choices = []
        for choice in body["choices"]:
            msg = choice.get("message", {})
            if msg.get("refusal") or choice.get("finish_reason") not in ("stop", None):
                choices.append(
                    {
                        "index": 0,
                        "delta": dict(
                            msg,
                            tool_calls=[
                                dict(c, index=i) for i, c in enumerate(msg.get("tool_calls", []))
                            ],
                        ),
                        "finish_reason": choice.get("finish_reason"),
                    }
                )
                continue
            delivery = next(
                (
                    t["function"]["name"]
                    for t in payload.get("tools", [])
                    if t.get("function", {}).get("name", "").startswith("submit_")
                ),
                None,
            )
            if delivery and msg.get("content") and not msg.get("tool_calls"):
                try:
                    args = json.loads(msg["content"])
                except ValueError:
                    args = None
                if isinstance(args, dict):
                    name = delivery
                    if (
                        args.get("decision") == "HUMAN_REVIEW"
                        and args.get("result") is None
                        and args.get("human_request")
                    ):
                        name = "request_human_decision"
                        args = args["human_request"]
                    elif (
                        args.get("decision") == "COMPLETE"
                        and args.get("human_request") is None
                        and isinstance(args.get("result"), dict)
                    ):
                        args = args["result"]
                    msg = {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call_" + uuid4().hex,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(args, ensure_ascii=False),
                                },
                            }
                        ],
                    }
                    choice["finish_reason"] = "tool_calls"
            for i, call in enumerate(msg.get("tool_calls") or []):
                msg["tool_calls"][i] = dict(call, index=i)
            choices.append(
                {"index": 0, "delta": msg, "finish_reason": choice.get("finish_reason", "stop")}
            )
        events.append(
            {
                "id": "chatcmpl-" + uuid4().hex,
                "object": "chat.completion.chunk",
                "created": 1,
                "model": payload.get("model", "fixture"),
                "choices": choices,
                "usage": body.get("usage"),
            }
        )
    elif "candidates" in body:
        events.append(body)
    elif body.get("type") == "message":
        events.append({"type": "message_start", "message": {**body, "content": []}})
        for index, part in enumerate(body["content"]):
            events.extend(
                [
                    {"type": "content_block_start", "index": index, "content_block": part},
                    {"type": "content_block_stop", "index": index},
                ]
            )
        events.extend(
            [
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": body.get("stop_reason", "end_turn")},
                    "usage": body.get("usage", {}),
                },
                {"type": "message_stop"},
            ]
        )
    else:
        return reply.content, "application/json"
    framed = "".join(
        (f"event: {event['type']}\n" if "type" in event else "")
        + "data: "
        + json.dumps(event, ensure_ascii=False)
        + "\n\n"
        for event in events
    )
    if "choices" in body:
        framed += "data: [DONE]\n\n"
    return framed.encode(), "text/event-stream"


@contextmanager
def serve_provider():
    errors = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *args):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            try:
                request = httpx.Request(
                    "POST", server.url + self.path, headers=dict(self.headers), content=data
                )
                request.extensions["frozen_endpoint"] = server.route
                reply = server.handler(request)
                reply.read()
                content, kind = stream_body(json.loads(data), reply)
            except httpx.TransportError:
                self.close_connection = True
                return
            except BaseException as exc:
                errors.append(exc)
                self.send_error(500)
                return
            self.send_response(reply.status_code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
    if errors:
        raise errors[0]


def synthetic_turn(
    settings, *, schema, messages=None, tools=False, instruction="private-instruction"
):
    """Run one synthetic signed Pi turn, with no workflow material or ledger."""
    from app.application import harness_gateway
    from app.application.harness_client import HarnessClient
    from app.domain.agent_model import AgentModelCapabilities
    from app.providers.model_capability_probe import _TOOL

    cap = settings.llm_agent_capabilities or AgentModelCapabilities(
        version="synthetic:1",
        model=settings.llm_model,
        supplier=settings.llm_supplier,
        tools=tools,
        response_formats={settings.llm_response_format},
    )
    wire = harness_gateway.connection(settings, cap, True)
    return HarnessClient(settings).probe_turn(
        {
            "connection": wire,
            "schema": schema,
            "context": {
                "systemPrompt": instruction,
                "messages": messages
                or [{"role": "user", "content": "private-input", "timestamp": 0}],
                "tools": [_TOOL.model_dump(mode="json")] if tools else [],
            },
        }
    )


def limit_phase(monkeypatch, phase, turns):
    """Freeze the bound before Pi claims the selected operation."""
    from app.application.harness_client import HarnessClient

    execute = HarnessClient.execute

    def limited(self, request, scope):
        if request["phase"] == phase:
            request = request | {"maxTurns": turns}
        return execute(self, request, scope)

    monkeypatch.setattr(HarnessClient, "execute", limited)


def reject_changed_input(client, run_id, monkeypatch):
    from types import SimpleNamespace

    import pytest
    from sqlalchemy.exc import DBAPIError

    from app.application.agent_runtime import store
    from app.persistence.models import WorkflowRun

    factory = client.app.state.session_factory
    with pytest.raises(DBAPIError, match="IMMUTABLE_HISTORY"), factory.begin() as db:
        run = db.get(WorkflowRun, run_id)
        original = run.input_json
        run.input_json = original | {"target_duration_ms": 60000}
    with factory() as db:
        assert db.get(WorkflowRun, run_id).input_json == original
    # Also exercise the post-I/O scope check without disabling the trigger.
    scope_for_run = store.scope_for_run

    def changed_scope(run, project_id):
        changed = SimpleNamespace(
            id=run.id,
            workflow_type=run.workflow_type,
            workflow_version=run.workflow_version,
            input_json=original | {"target_duration_ms": 60000},
        )
        return scope_for_run(changed, project_id)

    monkeypatch.setattr(store, "scope_for_run", changed_scope)
