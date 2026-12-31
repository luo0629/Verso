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
from app.domain.versions import digest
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
        "domainTools": [],
    }


@pytest.mark.parametrize("narrative", [False, True])
def test_real_node_catalog_and_call(client, episode, settings, model_service, narrative):
    script = approved_script(client, episode)

    def respond(data, turn):
        if turn == 1:
            return READ, {"episode_id": episode["id"], "version_id": script["id"]}
        return "submit_result", {"answer": "ok"}

    with upstream(settings, respond) as requests, local_harness_runtime(client.app, settings) as pi:
        scope = prepare(client, episode, narrative=narrative, tools=[READ, FACTS])
        grant(client, scope, [READ, FACTS])
        outcome = pi.execute(execute(scope) | {"domainTools": sorted([READ, FACTS])}, scope)
        assert outcome == {"status": "COMPLETED", "result": {"answer": "ok"}}
        names = {tool["function"]["name"] for tool in requests[0]["tools"]}
        assert (FACTS in names) == narrative and READ in names
        assert "version_sha256" in str(requests[1]["messages"][-1])
    with client.app.state.session_factory() as db:
        assert db.scalars(select(AgentToolInvocation)).one().status == "SUCCEEDED"
        assert db.get(AgentLoop, scope.loop_id).session_state_json["turn"] == 2


def invocation(name, args, call_id="call|item"):
    return {
        "name": name,
        "arguments": args,
        "callId": call_id,
        "idempotency_key": "loop-" + digest(["step", call_id]),
    }


def settle_calls(control, calls, turn=0):
    request = {
        "runId": control.run,
        "stepKey": "step",
        "turn": turn,
        "requestSha256": digest(calls),
    }
    admit = control.send("gateway/admit", **request)
    assert admit.status_code == 200, admit.text
    message = {
        "role": "assistant",
        "content": [
            {"type": "toolCall", "id": c["callId"], "name": c["name"], "arguments": c["arguments"]}
            for c in calls
        ],
    }
    response = control.send(
        "gateway/settle",
        **request,
        callId=admit.json()["callId"],
        message=message,
        usage={"input": 1, "output": 1},
    )
    assert response.status_code == 204, response.text


def test_replay_grant_and_call_identity(client, episode, model_service):
    script = approved_script(client, episode)
    scope = prepare(client, episode, tools=[READ, FACTS])
    grant(client, scope, [READ, FACTS])
    c = Control(client, scope)
    c.claim()
    args = {"episode_id": episode["id"], "version_id": script["id"], "scene_no": 1}
    call = invocation(READ, args, "x" * 510 + "|y")
    catalog = c.send("tool-catalog").json()
    assert [t["name"] for t in catalog["tools"]] == [READ]
    assert catalog["catalogSha256"] == digest({"tools": catalog["tools"]})
    assert c.send("tool-catalog").json() == catalog
    assert c.send("invoke-tool", **call).status_code == 409
    failed = invocation(READ, args | {"scene_no": False}, "bad")
    large = invocation(READ, {"bad": "a" * 33000}, "large")
    settle_calls(c, [call, failed, large])
    for delta in (
        {"arguments": args | {"scene_no": True}},
        {"name": FACTS},
        {"callId": "other"},
        {"idempotency_key": "loop-" + "a" * 64},
    ):
        response = c.send("invoke-tool", **(call | delta))
        assert (
            response.status_code == 409
            and response.json()["error"]["code"] == "AGENT_ACTION_CONFLICT"
        )
    assert c.send("invoke-tool", **large).json()["details"]["code"] == "INVALID_ARGUMENTS"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: c.send("invoke-tool", **call), range(2)))
    assert [v.status_code for v in results] == [200, 200]
    first = results[0].json()
    assert not first["isError"] and results[1].json() == first
    assert (
        json.loads(first["content"][0]["text"])["version_sha256"]
        == first["details"]["version_sha256"]
    )
    error = c.send("invoke-tool", **failed).json()
    assert error["isError"] and error["details"]["code"] == "INVALID_ARGUMENTS"
    assert c.send("invoke-tool", **failed).json() == error
    with client.app.state.session_factory() as db:
        assert len(db.scalars(select(AgentToolInvocation)).all()) == 2
        rows = db.scalars(select(AgentLoopAction).where(AgentLoopAction.kind == "TOOL")).all()
        assert len(rows) == 2 and all("callId" not in row.request_json for row in rows)
        assert (
            db.scalars(select(AgentLoopAction).where(AgentLoopAction.kind == "TOOL_CATALOG"))
            .one()
            .request_sha256
            == catalog["catalogSha256"]
        )
    grant(client, scope, [])
    assert c.send("tool-catalog").status_code == 403
    assert c.send("invoke-tool", **call).json()["details"]["code"] == "AGENT_NOT_ALLOWED"


def test_tool_limit_and_underlying_key_conflict_are_fatal(
    client, episode, model_service, monkeypatch
):
    from app.application import harness_gateway, harness_tools
    from app.application.agent_tools import execute_agent_tool
    from app.domain.agent_limits import AgentRunLimits
    from app.domain.agent_tools import AgentToolCall

    script = approved_script(client, episode)
    scope = prepare(client, episode, tools=[READ])
    grant(client, scope, [READ])
    c = Control(client, scope)
    c.claim()
    assert c.send("tool-catalog").status_code == 200
    args = {"episode_id": episode["id"], "version_id": script["id"]}
    first = invocation(READ, args)
    second = invocation(READ, args, "other")
    settle_calls(c, [first, second])
    saved = c.send("invoke-tool", **first)
    assert saved.status_code == 200 and not saved.json()["isError"]
    with monkeypatch.context() as patch:
        patch.setattr(harness_gateway, "AgentRunLimits", lambda: AgentRunLimits(max_tool_calls=1))
        assert c.send("invoke-tool", **first).json() == saved.json()
        response = c.send("invoke-tool", **second)
        assert (
            response.status_code == 409 and response.json()["error"]["code"] == "AGENT_CALL_LIMIT"
        )
    with client.app.state.session_factory.begin() as db:
        assert len(db.scalars(select(AgentToolInvocation)).all()) == 1
        registry = with_project_reads(build_agent_tool_registry(settings=client.app.state.settings))
        mismatched = AgentToolCall(
            run_id=scope.run_id,
            tool_name=READ,
            idempotency_key=second["idempotency_key"],
            arguments=args | {"scene_no": 1},
        )
        assert execute_agent_tool(db, registry, scope.agent_name, mismatched).status == "SUCCEEDED"
    response = c.send("invoke-tool", **second)
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "AGENT_ACTION_CONFLICT"
    )
    with client.app.state.session_factory() as db:
        assert not harness_control.action(
            db, db.get(AgentLoop, scope.loop_id), second["idempotency_key"]
        )
    assert (
        harness_tools.declaration(registry.get("check_director_storyboard"))["deduplicateReads"]
        is False
    )


@pytest.mark.parametrize(
    ("names", "code"),
    [
        (["a", "a"], "DUPLICATE_TOOL"),
        (["load_skill"], "RESERVED_TOOL"),
        (["submit_action"], "RESERVED_TOOL"),
        (["A"], "INVALID_TOOL_CATALOG"),
    ],
)
def test_invalid_tool_candidates_rejected(client, episode, names, code):
    from app.core.errors import DomainError

    with pytest.raises(DomainError) as error:
        prepare(client, episode, tools=names)
    assert error.value.code == code


def test_signed_tool_envelope(client, episode, model_service):
    from app.application.harness_auth import encode_run_scope, sign_harness_headers

    scope = prepare(client, episode)
    c = Control(client, scope)
    c.claim()
    path = f"/internal/harness/loops/{c.loop}/tool-catalog"
    envelope = {"loopId": c.loop, "leaseId": c.lease}
    secret = client.app.state.settings.internal_harness_secret
    token = encode_run_scope(secret, scope)
    raw = json.dumps(envelope).encode()

    def send_raw(data=raw, origin=(), content_type="application/json", duplicate=None):
        headers = sign_harness_headers(secret, token, "POST", path, data, lease_id=c.lease)
        pairs = [*headers.items(), ("content-type", content_type), *(("origin", v) for v in origin)]
        if duplicate:
            pairs.append((duplicate, headers[duplicate]))
        response = client.post(path, content=data, headers=pairs)
        assert response.headers["cache-control"] == "no-store"
        return response.status_code

    for kwargs in ({"age": 301}, {"tamper": True}):
        assert signed(client, scope, path, envelope, lease=c.lease, **kwargs).status_code == 401
    assert signed(client, scope, path, envelope).status_code == 401
    for header in ("X-Verso-Lease", "X-Verso-Run-Scope", "X-Verso-Timestamp", "X-Verso-Signature"):
        assert send_raw(duplicate=header) == 401
    assert signed(client, scope, path + "?bad=1", envelope, lease=c.lease).status_code == 422
    assert send_raw(origin=["http://testserver"] * 2) == 403
    assert send_raw(origin=["https://other.invalid"]) == 403
    for data in (
        b"[]",
        b"null",
        bytes([255]),
        raw[:-1] + b',"loopId":"x"}',
        raw[:-1] + b',"bad":NaN}',
        b"{}",
    ):
        assert send_raw(data) == 422
    for t in ("text/plain", "application/json;charset=gbk"):
        assert send_raw(content_type=t) == 422
    for patch in ({"loopId": str(uuid4())}, {"leaseId": "wrong"}):
        assert signed(client, scope, path, envelope | patch, lease=c.lease).status_code == 403
    assert (
        signed(
            client, scope, path.replace(c.loop, str(uuid4())), envelope, lease=c.lease
        ).status_code
        == 403
    )
    assert (
        signed(client, scope, path, envelope | {"leaseId": "wrong"}, lease="wrong").status_code
        == 409
    )
    assert c.send("tool-catalog", extra=True).status_code == 422
    assert send_raw(origin=["http://testserver"]) == 200
    call = invocation(READ, {})
    for key, values in {
        "name": ["A", "", "a" * 65, "a-b", None],
        "callId": ["", "有", "a b", "a" * 513, 1],
        "arguments": [None, [], False, "{}"],
        "idempotency_key": ["loop-b", "loop-" + "A" * 64, True],
        "extra": [0],
    }.items():
        for v in values:
            assert c.send("invoke-tool", **(call | {key: v})).status_code == 422
    invoke = path.replace("tool-catalog", "invoke-tool")
    for args in ('{"x":1,"x":1}', '{"x":NaN}', '{"x":Infinity}', '{"x":1e999}'):
        data = (
            json.dumps(call | envelope).replace('"arguments": {}', '"arguments": ' + args).encode()
        )
        headers = sign_harness_headers(secret, token, "POST", invoke, data, lease_id=c.lease)
        assert (
            client.post(
                invoke, content=data, headers=headers | {"content-type": "application/json"}
            ).status_code
            == 422
        )
    admit = c.send("gateway/admit", runId=c.run, stepKey="step", turn=0, requestSha256="a" * 64)
    assert admit.status_code == 200
    assert c.send("invoke-tool", **call).status_code == 409
    with client.app.state.session_factory() as db:
        assert not db.scalar(select(AgentToolInvocation))
        assert not db.scalar(select(AgentLoopAction).where(AgentLoopAction.kind == "TOOL"))


def test_frozen_catalog_drift_and_revocation(client, episode, monkeypatch):
    from app.application import harness_tools

    scope = prepare(client, episode, tools=[READ])
    grant(client, scope, [READ])
    c = Control(client, scope)
    c.claim()
    frozen = c.send("tool-catalog").json()
    grant(client, scope, [READ, "verso_read_shot_context"])
    assert c.send("tool-catalog").json() == frozen
    original = harness_tools.declaration
    monkeypatch.setattr(
        harness_tools, "declaration", lambda t: dict(reversed(list(original(t).items())))
    )
    assert c.send("tool-catalog").json() == frozen
    for patch in ({"description": "changed"}, {"inputSchema": {"type": "object"}}):
        monkeypatch.setattr(
            harness_tools, "declaration", lambda t, patch=patch: original(t) | patch
        )
        response = c.send("tool-catalog")
        assert (
            response.status_code == 409
            and response.json()["error"]["code"] == "AGENT_TOOL_CATALOG_CHANGED"
        )
    grant(client, scope, [])
    assert c.send("tool-catalog").status_code == 403


def test_missing_catalog_after_reasoning_rejected(client, episode, model_service):
    c = Control(client, prepare(client, episode))
    c.claim()
    settle_calls(c, [invocation(READ, {})])
    response = c.send("tool-catalog")
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "AGENT_TOOL_CATALOG_CHANGED"
    )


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
