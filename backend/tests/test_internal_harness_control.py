import json
import time
from uuid import UUID, uuid4

import pytest
from alembic import command
from cryptography.fernet import Fernet
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import DBAPIError
from test_agent_model import model_request
from test_agent_model import model_service as model_service
from test_collaboration import create_episode, create_project, register

from app.application.agent_runtime_state import scope_for_run
from app.application.gateway_accounting import reconcile
from app.application.harness_auth import decode_run_scope, encode_run_scope, sign_harness_headers
from app.application.harness_control import prepare_loop
from app.application.model_services import require_text_snapshot
from app.core.config import Settings
from app.domain.agent_state import initial_agent_state, transition_agent_step
from app.domain.model_gateway import GatewayUsage
from app.persistence.agent_loops import AgentLoop, AgentLoopAction, AgentLoopQuestion
from app.persistence.model_gateway import GatewayCall, GatewayReceipt
from app.persistence.models import Project, WorkflowRun

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def prepare(client, episode, *, delivery="submit_result", delegates=(), narrative=False, tools=()):
    settings = client.app.state.settings
    with client.app.state.session_factory.begin() as db:
        project = db.get(Project, UUID(episode["project_id"]))
        data = {"narrative_context": {"id": "fixture"}} if narrative else {}
        if settings.provider == "openai_compatible":
            data["_text_service"] = require_text_snapshot(db, project.owner_id, settings)
        identity = uuid4().hex
        run = WorkflowRun(
            id=uuid4(),
            episode_id=UUID(episode["id"]),
            workflow_type="storyboard",
            workflow_version="director/2.0",
            status="RUNNING",
            input_json=data,
            trace_id=identity,
            idempotency_key=identity,
            request_fingerprint=identity,
        )
        scope = scope_for_run(run, project.id)
        run.agent_state_json = transition_agent_step(
            initial_agent_state(scope),
            scope,
            expected_revision=0,
            step_id="storyboard",
            target="RUNNING",
        ).model_dump(mode="json")
        db.add(run)
        db.flush()
        seed = model_request(
            run.id, agent_name="director", stage="storyboard", operation_key="step"
        )
        return prepare_loop(
            db, seed, delivery, SCHEMA, delegates=delegates, tool_names=tuple(tools)
        )


def signed(
    client,
    scope,
    path,
    body=None,
    method="POST",
    lease=None,
    *,
    age=0,
    tamper=False,
    accept="application/json",
):
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    secret = client.app.state.settings.internal_harness_secret
    token = scope if isinstance(scope, str) else encode_run_scope(secret, scope)
    headers = sign_harness_headers(secret, token, method, path, raw, int(time.time()) - age, lease)
    return client.request(
        method,
        path,
        content=raw + (b" " if tamper else b""),
        headers=headers | {"Content-Type": "application/json", "Accept": accept},
    )


class Control:
    def __init__(self, client, scope):
        self.client = client
        self.scope = scope
        self.loop = str(scope.loop_id)
        self.run = str(scope.run_id)
        self.lease = None

    def send(self, op, method="POST", **body):
        path = "/internal/harness/" + (op if "/" in op else f"loops/{self.loop}/{op}")
        if method != "GET":
            body["loopId"] = self.loop
            if self.lease:
                body["leaseId"] = self.lease
        return signed(self.client, self.scope, path, body or None, method, self.lease)

    def claim(self):
        r = self.send("claim", runId=self.run, stepKey="step", agent="director", binding="a" * 64)
        assert r.status_code == 200, r.text
        assert r.json()["leaseSeconds"] > 0
        self.lease = r.json()["leaseId"]


def test_production_secret_and_omitted_cache_metrics(monkeypatch):
    values = dict(
        _env_file=None,
        environment="production",
        provider="account",
        service_encryption_key=Fernet.generate_key().decode(),
        jwt_secret="a" * 32,
        api_token="b" * 32,
        file_gateway_secret="c" * 32,
    )
    for invalid in (
        "short",
        "local-development-harness-secret-change-me",
        "a" * 32,
        "b" * 32,
        "c" * 32,
    ):
        with pytest.raises(ValueError, match="Harness"):
            Settings(**values, internal_harness_secret=invalid)
    monkeypatch.setenv("VERSO_PI_HARNESS_URL", "http://pi:8090")
    monkeypatch.setenv("VERSO_INTERNAL_HARNESS_SECRET", "d" * 32)
    assert Settings(**values).pi_harness_url == "http://pi:8090"
    assert not {"cache_read_tokens", "cache_write_tokens"} & GatewayUsage().model_dump().keys()


def test_migration_roundtrip(client, episode, migrated):
    scope = prepare(client, episode)
    engine = client.app.state.engine
    command.downgrade(migrated, "0080")
    assert "session_state_json" not in {
        c["name"] for c in inspect(engine).get_columns("agent_loops")
    }
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM agent_loops")) == 1
    command.upgrade(migrated, "head")
    with pytest.raises(DBAPIError, match="IMMUTABLE_HISTORY"), engine.begin() as db:
        db.execute(text("UPDATE agent_loops SET actor_id='changed'"))
    with client.app.state.session_factory() as db:
        loop = db.get(AgentLoop, scope.loop_id)
        assert loop.session_state_json is None and loop.seed_json["operation_key"] == "step"


def test_fencing_and_resume_journal(client, episode):
    scope = prepare(client, episode, delegates=("art_director",))
    c = Control(client, scope)
    path = f"/internal/harness/loops/{c.loop}/claim?x=%2F"
    for opts in [{"age": 304}, {"age": -309}, {"tamper": True}]:
        assert signed(client, scope, path, {}, **opts).status_code == 401
    assert signed(client, c.run, path, {}).status_code == 401
    assert (
        c.send("claim", agent="producer", stepKey="step", runId=c.run, binding="b" * 64).status_code
        == 403
    )
    c.claim()
    assert c.send("heartbeat").json() == {"valid": True}
    assert c.send("state", "PUT", state={"turn": 2, "binding": "a" * 64}).status_code == 204
    for _ in range(2):
        assert (
            c.send("actions", progress={"id": "one"}, idempotency_key="step:progress").status_code
            == 204
        )
    assert (
        c.send("actions", progress={"id": "two"}, idempotency_key="step:progress").status_code
        == 409
    )
    state = c.send("state", "GET").json()
    assert state["state"]["turn"] == 2 and [a["progress"]["id"] for a in state["actions"]] == [
        "one"
    ]
    child = {
        "parentRunId": c.run,
        "rootRunId": c.run,
        "agent": "art_director",
        "task": "review",
        "idempotency_key": "child",
    }
    assert c.send("delegate", **(child | {"agent": "director"})).status_code == 403
    result = c.send("delegate", **child)
    assert result.status_code == 200, result.text
    assert c.send("delegate", **child).json() == result.json()
    identity = decode_run_scope(
        client.app.state.settings.internal_harness_secret, result.json()["scope"]
    )
    assert identity.run_id != scope.run_id and identity.loop_id != scope.loop_id
    assert identity.agent_name == "art_director"
    assert result.json()["request"]["domainTools"] == []
    with client.app.state.session_factory() as db:
        child = db.get(AgentLoop, identity.loop_id)
        from app.application.harness_control import action

        assert action(db, child, "contract").request_json["tools"] == []
    assert signed(client, identity, path, {}).status_code == 403
    old = c.lease
    c.lease = None
    assert c.send("state", "GET").status_code == 401
    c.lease = str(uuid4())
    assert c.send("heartbeat").json() == {"valid": False}
    assert c.send("state", "GET").status_code == 409
    c.lease = old
    q = c.send("questions", idempotency_key="human", question="确认？")
    assert q.status_code == 200
    assert c.send("finish", status="HUMAN_REVIEW").status_code == 204
    with client.app.state.session_factory() as db:
        loop = db.get(AgentLoop, scope.loop_id)
        assert loop.lease_token is None and loop.status == "WAITING_HUMAN"
        assert loop.outcome_json["question_id"] == q.json()["questionId"]
        assert db.scalar(select(AgentLoopQuestion)).question_json["question"] == "确认？"


def test_old_binding_cannot_enter_new_run(client, episode):
    from app.application.harness_control import action
    from app.persistence.base import utcnow

    c = Control(client, prepare(client, episode))
    c.claim()
    with client.app.state.session_factory.begin() as db:
        loop = db.get(AgentLoop, c.scope.loop_id)
        loop.lease_expires_at = utcnow()
        previous = action(db, loop, "binding").request_json
    c.lease = None
    response = c.send("claim", runId=c.run, stepKey="step", agent="director", binding="b" * 64)
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "AGENT_ACTION_CONFLICT"
    )
    with client.app.state.session_factory() as db:
        loop = db.get(AgentLoop, c.scope.loop_id)
        assert action(db, loop, "binding").request_json == previous
        assert action(db, loop, "tool-catalog") is None


def test_submission_validation_and_binding(client, episode):
    c = Control(client, prepare(client, episode))
    c.claim()
    bad = c.send("submit", name="submit_result", args={"answer": 3}, idempotency_key="bad")
    assert (
        bad.status_code == 422
        and bad.json()["recoverable"]
        and bad.json()["errors"][0]["path"] == "$.answer"
    )
    wrong = c.send("submit", name="submit_script", args={}, idempotency_key="wrong")
    assert not wrong.json()["recoverable"]
    args = {"answer": "ok"}
    for _ in range(2):
        assert c.send("submit", name="submit_result", args=args, idempotency_key="done").json() == {
            "accepted": True,
            "result": args,
        }
    assert c.send("finish", status="COMPLETED", result={}).status_code == 409
    assert c.send("finish", status="COMPLETED", result=args).status_code == 204
    assert not c.send("heartbeat").json()["valid"]


def test_admission_settlement_and_unknown(client, episode, model_service):
    c = Control(client, prepare(client, episode))
    c.claim()
    request = {"runId": c.run, "stepKey": "step", "turn": 0, "requestSha256": "b" * 64}
    admit = c.send("gateway/admit", **request)
    assert admit.status_code == 200, admit.status_code
    assert admit.json()["connection"]["capabilities"]["tools"]
    assert c.send("gateway/admit", **request).status_code == 409
    usage = {"input": 12, "output": 3, "cacheRead": 5, "cacheWrite": 1, "cost": {"total": 0.125}}
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": "ok"}],
        "usage": usage,
        "stopReason": "stop",
    }
    settled = request | {"callId": admit.json()["callId"], "message": message, "usage": usage}
    for _ in range(2):
        assert c.send("gateway/settle", **settled).status_code == 204
    assert c.send("gateway/admit", **request).json() == {"replayedMessage": message}
    assert c.send("gateway/admit", **(request | {"requestSha256": "a" * 64})).status_code == 409
    with client.app.state.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(GatewayCall)) == 1
        receipt = db.scalars(select(GatewayReceipt)).one()
        assert (
            receipt.usage_json["cache_read_tokens"] == 5
            and receipt.usage_json["cache_write_tokens"] == 1
        )
        assert receipt.actual_cost == 0.125
        assert all("apiKey" not in str(a.request_json) for a in db.scalars(select(AgentLoopAction)))
    request["turn"] = 1
    call = c.send("gateway/admit", **request).json()["callId"]
    assert (
        c.send(
            "gateway/settle", **request, callId=call, errorCode="UNKNOWN_OUTCOME", usage={}
        ).status_code
        == 204
    )
    unknown = c.send("gateway/admit", **request)
    assert (
        unknown.status_code == 409
        and unknown.json()["error"]["code"] == "GATEWAY_RECONCILIATION_REQUIRED"
    )

    with client.app.state.session_factory.begin() as db:
        record = db.get(GatewayCall, UUID(call))
        reconcile(
            db, record, c.scope.actor_id, "NOT_ACCEPTED", GatewayUsage(actual_cost=0), "fixture"
        )
    retry = c.send("gateway/admit", **request)
    assert retry.status_code == 200 and retry.json()["callId"] != call
    assert (
        c.send(
            "gateway/settle", **request, callId=retry.json()["callId"], usage=usage, message=message
        ).status_code
        == 204
    )
    assert c.send("gateway/admit", **request).json() == {"replayedMessage": message}


def test_verify_run_membership_and_csrf(client):
    owner = register(client)
    project = create_project(client)
    scope = prepare(client, create_episode(client, project))
    viewer = register(client, "viewer@example.org")
    client.headers["Authorization"] = "Bearer " + owner["access_token"]
    run = str(scope.run_id)

    def allowed(action, **data):
        return signed(
            client,
            run,
            "/internal/harness/auth/verify-run",
            {"runId": run, "action": action, "loopId": run, **data},
        ).json()["allowed"]

    auth = "Bearer " + viewer["access_token"]
    assert not allowed("agent-stream", authorization=auth)
    assert (
        client.post(
            f"/api/v1/projects/{project['id']}/members",
            json={"email": "viewer@example.org", "role": "viewer"},
        ).status_code
        == 201
    )
    assert allowed("agent-stream", authorization=auth) and not allowed("steer", authorization=auth)
    cookie = f"verso_access={owner['access_token']}; verso_csrf=nonce"
    assert not allowed("steer", cookie=cookie, origin="http://testserver")
    assert not allowed("steer", cookie=cookie, csrf="nonce", origin="https://other.invalid")
    assert allowed("steer", cookie=cookie, csrf="nonce", origin="http://testserver")


def test_cancelled_workflow_accepts_only_its_existing_inflight_receipt(
    client, episode, model_service
):
    c = Control(client, prepare(client, episode))
    c.claim()
    request = {"runId": c.run, "stepKey": "step", "turn": 0, "requestSha256": "a" * 64}
    call = c.send("gateway/admit", **request).json()["callId"]
    with client.app.state.session_factory.begin() as db:
        db.get(WorkflowRun, UUID(c.run)).status = "CANCELLED"
    reply = request | {
        "callId": call,
        "usage": {"input": 7, "output": 1},
        "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    }
    assert c.send("gateway/settle", **(reply | {"callId": str(uuid4())})).status_code == 409
    assert c.send("gateway/settle", **reply).status_code == 204
    assert c.send("gateway/admit", **(request | {"turn": 1})).status_code == 409
    with client.app.state.session_factory() as db:
        assert db.scalars(select(GatewayReceipt)).one().usage_json["input_tokens"] == 7
        assert db.get(WorkflowRun, UUID(c.run)).status == "CANCELLED"
