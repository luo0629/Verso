import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from conftest import serve_asgi
from fastapi import FastAPI
from fastapi.responses import Response
from sqlalchemy import select
from test_agent_model import model_service as model_service
from test_director_creation import approved_script
from test_internal_harness_control import SCHEMA, Control, prepare, signed

from app.application import harness_control
from app.application.agent_tools import build_agent_tool_registry, grant_agent_tools
from app.application.generation_leases import LeasePolicy
from app.application.harness_client import local_harness_runtime
from app.application.shared_agent_reads import with_project_reads
from app.domain.agent_tools import AgentToolGrantRequest
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.models import AgentToolInvocation, WorkflowRun

READ = "verso_read_content"
FACTS = "verso_query_story_facts"


def grant(client, scope, names):
    with client.app.state.session_factory.begin() as db:
        grant_agent_tools(
            db,
            AgentToolGrantRequest(
                run_id=scope.run_id, agent_name=scope.agent_name, allowed_tools=names
            ),
            scope.actor_id,
            with_project_reads(build_agent_tool_registry(settings=client.app.state.settings)),
        )


@contextmanager
def upstream(settings, respond):
    app = FastAPI()
    requests = []

    @app.post("/v1/chat/completions")
    def chat(data: dict):
        requests.append(data)
        result = respond(data, len(requests))

        def chunk(delta, reason=None, usage=None):
            return (
                "data: "
                + json.dumps(
                    {
                        "id": "chat",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": settings.llm_model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
                        "usage": usage,
                    }
                )
                + "\n\n"
            )

        output = chunk({"role": "assistant", "content": result if isinstance(result, str) else ""})
        if isinstance(result, tuple):
            name, args = result
            output += chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call{len(requests)}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ]
                }
            )
        output += chunk(
            {},
            "tool_calls" if isinstance(result, tuple) else "stop",
            {
                "prompt_tokens": 20,
                "completion_tokens": 5,
                "total_tokens": 25,
                "prompt_tokens_details": {"cached_tokens": 7},
            },
        )
        return Response(output + "data: [DONE]\n\n", media_type="text/event-stream")

    with serve_asgi(app) as address:
        settings.llm_base_url = address + "/v1"
        yield requests


def execute(scope):
    return {
        "runId": str(scope.run_id),
        "loopId": str(scope.loop_id),
        "stepKey": "step",
        "agent": scope.agent_name,
        "stage": scope.stage,
        "phase": "PLANNING_ONLY",
        "seed": "inspect",
        "delivery": "submit_result",
        "schema": SCHEMA,
        "maxTurns": 5,
    }


@pytest.mark.parametrize("narrative", [False, True])
def test_real_node_catalog_and_call(client, episode, settings, model_service, narrative):
    script = approved_script(client, episode)

    def respond(data, turn):
        if turn == 1:
            return READ, {"episode_id": episode["id"], "version_id": script["id"]}
        return "submit_result", {"answer": "ok"}

    with upstream(settings, respond) as requests, local_harness_runtime(client.app, settings) as pi:
        scope = prepare(client, episode, narrative=narrative)
        grant(client, scope, [READ, FACTS])
        outcome = pi.execute(execute(scope), scope)
        assert outcome == {"status": "COMPLETED", "result": {"answer": "ok"}}
        names = {tool["function"]["name"] for tool in requests[0]["tools"]}
        assert (FACTS in names) == narrative and READ in names
        assert "version_sha256" in str(requests[1]["messages"][-1])
    with client.app.state.session_factory() as db:
        assert db.scalars(select(AgentToolInvocation)).one().status == "SUCCEEDED"
        assert db.get(AgentLoop, scope.loop_id).session_state_json["turn"] == 2


def test_rpc_replay_grant_scope_and_negotiation(client, episode):
    script = approved_script(client, episode)
    scope = prepare(client, episode)
    grant(client, scope, [READ, FACTS])
    control = Control(client, scope)
    control.claim()
    args = {"episode_id": episode["id"], "version_id": script["id"]}
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": READ,
            "arguments": args,
            "_meta": {"idempotency_key": "loop-" + "a" * 64},
        },
    }

    def rpc(data, **kwargs):
        return signed(client, scope, "/internal/mcp", data, lease=control.lease, **kwargs)

    assert signed(client, scope, "/internal/mcp", call).status_code == 401
    event = rpc(call | {"method": "tools/list"}, accept="text/event-stream")
    assert event.text.startswith("event: message") and FACTS not in event.text
    first = rpc(call).json()["result"]
    assert not first["isError"] and rpc(call).json()["result"] == first
    with client.app.state.session_factory() as db:
        assert len(db.scalars(select(AgentToolInvocation)).all()) == 1
    args["episode_id"] = str(uuid4())
    assert rpc(call).json()["result"]["isError"]
    call["params"]["_meta"]["idempotency_key"] = "loop-" + "b" * 64
    assert rpc(call).json()["result"]["isError"]
    grant(client, scope, [])
    assert rpc(call | {"method": "tools/list"}).json()["result"]["tools"] == []
    assert rpc(call).json()["result"]["structuredContent"]["code"] == "AGENT_NOT_ALLOWED"
    assert rpc(None, method="DELETE").status_code == 204


def test_text_receipt_replay(client, episode, settings, model_service):
    with (
        upstream(settings, lambda *_: '{"answer":"ok"}') as requests,
        local_harness_runtime(client.app, settings) as pi,
    ):
        scope = prepare(client, episode, delivery="text")
        request = {
            "runId": str(scope.run_id),
            "loopId": str(scope.loop_id),
            "stepKey": "step",
            "schema": SCHEMA,
            "context": {"messages": [{"role": "user", "content": "question", "timestamp": 1}]},
        }
        for _ in range(2):
            response = pi.complete_text(request, scope)
            assert response["usage"]["cacheRead"] == 7 and json.loads(response["text"]) == {
                "answer": "ok"
            }
        assert len(requests) == 1


def test_real_delegation_and_human_pause(client, episode, settings, model_service):
    turns = [
        ("consult_art_director", {"task": "compare lighting"}),
        ("submit_result", {"advice": "keep daylight"}),
        ("request_human_decision", {"question": "Keep daylight?"}),
    ]
    with (
        upstream(settings, lambda _, turn: turns[turn - 1]) as calls,
        local_harness_runtime(client.app, settings) as pi,
    ):
        scope = prepare(client, episode, delegates=("art_director",))
        request = execute(scope) | {"delegates": ["art_director"]}
        outcome = pi.execute(request, scope)
        assert outcome == {"status": "HUMAN_REVIEW"}
        assert len(calls) == 3 and "keep daylight" in str(calls[2]["messages"][-1])
    with client.app.state.session_factory() as db:
        parent = db.get(AgentLoop, scope.loop_id)
        child = db.scalars(select(AgentLoop).where(AgentLoop.id != scope.loop_id)).one()
        assert child.run_id != parent.run_id and child.status == "COMPLETED"
        assert parent.status == "WAITING_HUMAN" and parent.outcome_json["question_id"]
        assert parent.lease_token is child.lease_token is None
        delegated = db.get(WorkflowRun, child.run_id)
        assert delegated.status == delegated.agent_state_json["status"] == "SUCCEEDED"
        assert delegated.pending_review is None
        assert all(t["function"]["name"] != "request_human_decision" for t in calls[1]["tools"])
        record = db.scalars(
            select(AgentLoopAction).where(
                AgentLoopAction.loop_id == parent.id, AgentLoopAction.kind == "DELEGATE"
            )
        ).one()
        replay = harness_control.delegate(
            db,
            parent,
            db.get(WorkflowRun, parent.run_id),
            {
                **record.request_json,
                "idempotency_key": record.action_key,
                "parentRunId": str(parent.run_id),
                "rootRunId": str(parent.run_id),
            },
            settings,
        )
        assert "scope" not in replay
        assert replay["outcome"] == {"status": "COMPLETED", "result": {"advice": "keep daylight"}}


def test_real_heartbeat_steering_and_cancellation(
    client, episode, settings, model_service, monkeypatch
):
    started = threading.Event()
    released = threading.Event()
    renewed = threading.Event()
    original = harness_control.heartbeat

    def heartbeat(db, loop):
        response = original(db, loop)
        renewed.set()
        return response

    monkeypatch.setattr(harness_control, "heartbeat", heartbeat)
    monkeypatch.setattr(
        harness_control, "DEFAULT_POLICY", LeasePolicy(duration_seconds=6, heartbeat_seconds=2)
    )

    def wait_for_cancel(*_):
        started.set()
        released.wait(15)
        return "cancelled"

    with (
        upstream(settings, wait_for_cancel),
        local_harness_runtime(client.app, settings) as pi,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        scope = prepare(client, episode)
        task = pool.submit(pi.execute, execute(scope), scope)
        try:
            assert started.wait(10) and renewed.wait(8)
            url = f"{pi.url}/api/v1/runs/{scope.run_id}/steer"
            with httpx.Client(trust_env=False) as http:
                assert http.post(url, json={"text": "stop"}).status_code == 403
                assert (
                    http.post(
                        url, headers={"authorization": "Bearer test-token"}, json={"text": "stop"}
                    ).status_code
                    == 202
                )
            assert pi.cancel(scope.run_id, scope) == {"cancelled": True}
            assert task.result(10) == {"status": "CANCELLED"}
        finally:
            released.set()
    with client.app.state.session_factory() as db:
        loop = db.get(AgentLoop, scope.loop_id)
        assert loop.status == "CANCELLED" and loop.lease_token is None
