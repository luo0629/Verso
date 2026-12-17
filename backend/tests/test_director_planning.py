"""DIRECT-01 executes the persistent Runtime; only provider HTTP is replaced."""

import json
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select
from test_agent_loop_recovery import answer
from test_agent_model import call_response
from test_agent_model import model_service as model_service
from test_agent_runtime import final, tool_feedback
from test_collaboration import create_episode, create_project, register
from test_director_workflow import script
from test_native_media_integration import configure

from app.application import director_planning as planning
from app.application import short_drama_director
from app.application.agent_limits import configure_agent_run
from app.application.agent_runtime_state import scope_for_run
from app.application.agent_tools import build_agent_tool_registry, grant_agent_tools
from app.application.director_research import investigate_production
from app.application.gateway_text import execution_actor
from app.domain.agent_state import transition_agent_step
from app.domain.agent_tools import AgentToolGrantRequest
from app.domain.director_planning import CapabilityQuery, InvestigateProductionParameters
from app.domain.model_gateway import GatewayPolicy
from app.domain.versions import digest
from app.persistence.agent_loops import AgentLoop
from app.persistence.models import ModelService, Review, Script, Storyboard, WorkflowRun


def prepare(client, episode, settings, source=None):
    settings.model_gateway_policy = GatewayPolicy()
    source = source or script(client, f"/api/v1/episodes/{episode['id']}")
    response = client.post(
        f"/api/v1/episodes/{episode['id']}/storyboard-runs",
        headers={"Idempotency-Key": uuid4().hex},
        json={"script_version_id": source["id"]},
    )
    assert response.status_code == 202, response.text
    run_id = UUID(response.json()["run_id"])
    actor = activate(client, episode, settings, run_id)
    return run_id, actor, source


def activate(client, episode, settings, run_id):
    with client.app.state.session_factory.begin() as db:
        run = db.get(WorkflowRun, run_id)
        state = run.agent_state_json
        run.agent_state_json = transition_agent_step(
            state,
            scope_for_run(run, UUID(episode["project_id"])),
            expected_revision=state["revision"],
            step_id="storyboard",
            target="RUNNING",
        ).model_dump(mode="json")
        run.status = "RUNNING"
        actor = execution_actor(db, run)
        grant_agent_tools(
            db,
            AgentToolGrantRequest(
                run_id=run.id,
                agent_name="director",
                allowed_tools=["investigate_production"],
            ),
            actor,
            build_agent_tool_registry(settings=settings),
        )
    return actor


def test_short_drama_director_discovers_media_identities(client, settings, monkeypatch):
    register(client)
    episode = create_episode(client, create_project(client))
    run_id, actor, _ = prepare(client, episode, settings)
    factory = client.app.state.session_factory
    seed = {"phase": "PLANNING_ONLY"}
    with factory.begin() as db:
        configure_agent_run(db, run_id, actor)
        run = db.get(WorkflowRun, run_id)
        prompt, messages = short_drama_director.director_model_input(db, run, "plan", seed)
        assert prompt == "plan" and len(messages) == 1
        monkeypatch.setattr(
            short_drama_director, "root_for_workflow", lambda db, key: db.get(WorkflowRun, key)
        )
        prompt, messages = short_drama_director.director_model_input(db, run, "plan", seed)
        assert 'investigate_production（path="capabilities"）' in prompt
        assert messages[-1].data["media_services"] == [
            {"task_type": "IMAGE", "provider": "mock", "model": "mock"}
        ]

    configure(client, settings, "image", "cogview", model="image-model")
    configure(client, settings, "video", "wan", model="wan2.7-t2v")
    configure(client, settings, "speech", "openai_tts", model="speech-model")
    with factory() as db:
        _, messages = short_drama_director.director_model_input(
            db, db.get(WorkflowRun, run_id), "plan", seed
        )
        assert messages[-1].data["media_services"] == [
            {"task_type": "IMAGE", "provider": "cogview", "model": "image-model"},
            {"task_type": "VIDEO", "provider": "wan", "model": "wan2.7-t2v"},
            {"task_type": "AUDIO", "provider": "openai_tts", "model": "speech-model"},
        ]


def test_director_capability_evidence_uses_verified_limit_only_for_matching_model(client, settings):
    register(client)
    episode = create_episode(client, create_project(client))
    run_id, actor, _ = prepare(client, episode, settings)
    model = "@cf/example/image"
    configure(client, settings, "image", "cloudflare_image", model=model)
    with client.app.state.session_factory.begin() as db:
        service = db.scalar(
            select(ModelService).where(
                ModelService.user_id == UUID(actor), ModelService.kind == "image"
            )
        )
        service.verified_capabilities = {"max_reference_images": 3}
        db.flush()
        run = db.get(WorkflowRun, run_id)
        for requested, expected in [(model, 3), ("@cf/example/other", 0)]:
            query = CapabilityQuery(
                path="capabilities", provider="cloudflare_image", model=requested
            )
            result = investigate_production(
                db, settings, run, actor, InvestigateProductionParameters(query=query)
            )
            (material,) = result["materials"]
            assert material["source_kind"] == "CAPABILITY"
            assert material["content"]["declaration"]["max_reference_images"] == expected
            assert material["content_sha256"] == digest(material["content"])


def plan_value(payload):
    task = json.loads(payload["messages"][1]["content"])["data"]["constraints"]
    evidence = [
        {key: value for key, value in material.items() if key != "content"}
        for feedback in tool_feedback(payload)
        if feedback["status"] == "SUCCEEDED"
        for material in feedback["result"]["materials"]
    ]
    count = len(task["scene_ids"])
    duration, remainder = divmod(task["target_duration_ms"], count)
    return {
        "schema_version": "director-plan/1",
        "objective": "让场景目标可见并保持已批准内容",
        "script_version_id": task["script_version_id"],
        "script_sha256": task["script_sha256"],
        "target_duration_ms": task["target_duration_ms"],
        "estimated_duration_ms": task["target_duration_ms"],
        "scenes": [
            {
                "scene_id": identity,
                "dramatic_goal": "发现矛盾后做出选择",
                "emotion": "期待转为坚定",
                "staging": ["人物从画面左侧走向河边，停下观察"],
                "rhythm": ["先留出观察，再加速行动"],
                "estimated_duration_ms": duration + (remainder if index == 0 else 0),
            }
            for index, identity in enumerate(task["scene_ids"])
        ],
        "evidence": evidence,
        "open_questions": [],
    }


def install_model(model_service, *, extra=None, patch=None, human=False, on_http=None):
    sent, errors = [], []

    def respond(request):
        try:
            payload = json.loads(request.content)
            sent.append(payload)
            if on_http:
                on_http(payload)
            assert {tool["function"]["name"] for tool in payload.get("tools", [])} <= {
                "investigate_production"
            }
            feedback = tool_feedback(payload)
            answered = any(
                message["role"] == "user" and "human_decision" in message.get("content", "")
                for message in payload["messages"]
            )
            if not feedback:
                result = call_response(
                    *[
                        (f"research-{index}", "investigate_production", {"query": query})
                        for index, query in enumerate(
                            [
                                {"path": "script"},
                                {"path": "visual"},
                                {"path": "capabilities", "provider": "mock", "model": "mock-image"},
                            ]
                        )
                    ]
                )
            elif extra and len(feedback) == 3:
                result = call_response(("branch", "investigate_production", {"query": extra}))
            elif human and not answered:
                result = final("HUMAN_REVIEW")
            else:
                value = plan_value(payload)
                if patch:
                    patch(value)
                result = final(result=value)
            return httpx.Response(200, json=result)
        except Exception as error:
            errors.append(repr(error))
            raise

    model_service(respond)
    return sent, errors


@pytest.mark.parametrize(
    ("failure", "field"),
    [
        ("hash", "$.result.evidence[].content_sha256:string_pattern_mismatch"),
        ("sum", "$.result:value_error"),
        ("missing", "$.result.scenes[].rhythm:missing"),
        ("extra", "$.result:extra_forbidden"),
        ("evidence", None),
        ("duration", None),
    ],
)
def test_director_corrects_only_the_plan_and_reuses_research(
    client, episode, settings, model_service, failure, field
):
    run_id, actor, _ = prepare(client, episode, settings)
    factory = client.app.state.session_factory

    def patch(value):
        if len(sent) != 2:
            return
        if failure == "hash":
            value["evidence"][0]["content_sha256"] = "private-invalid-value"
        elif failure == "sum":
            value["estimated_duration_ms"] += 1
        elif failure == "missing":
            del value["scenes"][0]["rhythm"]
        elif failure == "extra":
            value["private-invalid-value"] = []
        elif failure == "evidence":
            value["evidence"][0]["content_sha256"] = "0" * 64
        else:
            value["scenes"][0]["estimated_duration_ms"] += value["target_duration_ms"]
            value["estimated_duration_ms"] *= 2

    sent, errors = install_model(model_service, patch=patch)
    result = planning.plan_director(factory, settings, run_id, actor)
    assert result.status == "COMPLETED", (result, errors)
    assert result.model_turns == 3
    assert tool_feedback(sent[-1]) == tool_feedback(sent[1])
    correction = json.loads(sent[-1]["messages"][-1]["content"])["data"]["plan_correction"]
    assert correction["attempt"] == 1 and correction["field"] == field
    assert "private-invalid-value" not in json.dumps(sent[-1])
    assert planning.resume_director_plan(factory, settings, result.loop_id, actor) == result
    assert planning.plan_director(factory, settings, run_id, actor) == result
    assert len(sent) == 3 and not errors


@pytest.mark.parametrize("stage", ["TOOL_CALLS", "FINAL_JSON", "CHAT_ENVELOPE", "UNKNOWN"])
def test_director_repairs_only_settled_model_output(
    client, episode, settings, model_service, stage
):
    run_id, actor, _ = prepare(client, episode, settings)
    handlers = []
    sent, errors = install_model(handlers.append)
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        if len(calls) > 1:
            return handlers[0](request)
        if stage == "UNKNOWN":
            raise httpx.ReadTimeout("outcome unknown")
        body = final()
        if stage == "FINAL_JSON":
            body["choices"][0]["message"]["content"] = "{"
        elif stage == "TOOL_CALLS":
            body = call_response(("invalid", "undeclared", {}))
        else:
            body["choices"] = []
        return httpx.Response(200, json=body)

    model_service(respond)
    factory = client.app.state.session_factory
    result = planning.plan_director(factory, settings, run_id, actor)
    assert not errors
    if stage in {"TOOL_CALLS", "FINAL_JSON"}:
        assert result.status == "COMPLETED" and len(calls) == 3
        correction = json.loads(sent[0]["messages"][-1]["content"])["data"]["plan_correction"]
        assert correction["field"] == stage
    else:
        assert result.status == "STOPPED" and len(calls) == 1
        assert result.stop_code == (
            "GATEWAY_RECONCILIATION_REQUIRED" if stage == "UNKNOWN" else "GATEWAY_INVALID_RESPONSE"
        )


@pytest.mark.parametrize("decision", ["COMPLETE", "HUMAN_REVIEW"])
def test_conflicting_plan_decision_survives_restart_without_resending(
    client, episode, settings, model_service, monkeypatch, decision
):
    from app.application.agent_runtime.store import AgentLoopStore
    from app.domain.agent_runtime import DECISION_INSTRUCTIONS

    class WorkerDied(BaseException):
        pass

    run_id, actor, _ = prepare(client, episode, settings)
    factory = client.app.state.session_factory
    handlers = []
    sent, errors = install_model(handlers.append)

    def respond(request):
        response = handlers[0](request)
        if len(sent) != 2:
            return response
        body = response.json()
        message = body["choices"][0]["message"]
        value = json.loads(message["content"])
        value["decision"] = decision
        if decision == "COMPLETE":
            value["result"] = None
        message["content"] = json.dumps(value)
        return httpx.Response(200, json=body)

    def crash_before_feedback(store, request):
        raise WorkerDied

    model_service(respond)
    with monkeypatch.context() as patch:
        patch.setattr(AgentLoopStore, "submission_errors", crash_before_feedback)
        with pytest.raises(WorkerDied):
            planning.plan_director(factory, settings, run_id, actor)
    assert len(sent) == 2 and not errors
    with factory() as db:
        loop_id = db.scalar(select(AgentLoop.id).where(AgentLoop.run_id == run_id))
    result = planning.resume_director_plan(factory, settings, loop_id, actor)
    assert result.status == "COMPLETED", (result, errors)
    assert result.loop_id == loop_id and result.model_turns == 3 and len(sent) == 3
    assert DECISION_INSTRUCTIONS in sent[0]["messages"][0]["content"]
    feedback = json.loads(sent[-1]["messages"][-1]["content"])["data"]["plan_correction"]
    assert feedback["field"] == "$:value_error" and feedback["correction"] == DECISION_INSTRUCTIONS
    assert planning.plan_director(factory, settings, run_id, actor) == result
    assert len(sent) == 3


def test_actual_plan_persists_exact_input_and_replays_without_domain_publication(
    client, episode, settings, model_service
):
    run_id, actor, source = prepare(client, episode, settings)
    sent, errors = install_model(model_service)
    factory = client.app.state.session_factory
    with factory() as db:
        before = [
            db.scalar(select(func.count()).select_from(model))
            for model in (Script, Storyboard, Review)
        ]
        original = digest(db.get(WorkflowRun, run_id).input_json)
    result = planning.plan_director(factory, settings, run_id, actor)
    assert result.status == "COMPLETED", (result.model_dump_json(), errors)
    assert result.result.script_version_id == UUID(source["id"])
    assert planning.plan_director(factory, settings, run_id, actor) == result
    assert planning.resume_director_plan(factory, settings, result.loop_id, actor) == result
    assert len(sent) == 2
    with factory() as db:
        run = db.get(WorkflowRun, run_id)
        assert digest(run.input_json) == original
        assert run.status == "RUNNING" and run.pending_review is None
        assert run.agent_state_json["extensions"]["director.planning"]["loop_id"] == str(
            result.loop_id
        )
        assert planning.read_director_plan(db, result.loop_id, actor) == result
        assert before == [
            db.scalar(select(func.count()).select_from(model))
            for model in (Script, Storyboard, Review)
        ]
        assert db.get(AgentLoop, result.loop_id).thread_id == f"agent-loop:{result.loop_id}"
    assert settings.llm_api_key.get_secret_value() not in json.dumps(sent)


@pytest.mark.parametrize(
    "field", ["script", "hash", "scene", "target", "duration", "evidence", "blocking"]
)
def test_plan_rejects_scope_timing_forged_evidence_and_unresolved_questions(
    client, episode, settings, model_service, field
):
    run_id, actor, _ = prepare(client, episode, settings)

    def patch(value):
        if field == "script":
            value["script_version_id"] = str(uuid4())
        elif field == "hash":
            value["script_sha256"] = "0" * 64
        elif field == "scene":
            value["scenes"][0]["scene_id"] = str(uuid4())
        elif field == "target":
            value["target_duration_ms"] += 1000
        elif field == "duration":
            value["estimated_duration_ms"] *= 2
            value["scenes"][0]["estimated_duration_ms"] += value["target_duration_ms"]
        elif field == "evidence":
            value["evidence"][0]["content_sha256"] = "0" * 64
        else:
            value["open_questions"] = [
                {"question": "缺少参考", "reason": "MISSING_EVIDENCE", "blocking": True}
            ]

    _, errors = install_model(model_service, patch=patch)
    result = planning.plan_director(client.app.state.session_factory, settings, run_id, actor)
    assert not errors
    assert result.status == "STOPPED"
    assert result.stop_code in {
        "DIRECTOR_PLAN_SCOPE",
        "DIRECTOR_PLAN_DURATION",
        "DIRECTOR_PLAN_EVIDENCE",
        "DIRECTOR_CLARIFICATION_REQUIRED",
    }


def test_missing_material_branch_escalates_and_answer_resumes_same_loop(
    client, episode, settings, model_service
):
    run_id, actor, _ = prepare(client, episode, settings)
    sent, errors = install_model(
        model_service,
        extra={"path": "catalog", "name": "缺失河边", "asset_type": "SCENE"},
        human=True,
    )
    factory = client.app.state.session_factory
    waiting = planning.plan_director(factory, settings, run_id, actor)
    assert waiting.status == "HUMAN_REVIEW", (waiting.model_dump_json(), errors)
    missing = tool_feedback(sent[-1])[-1]["result"]["missing"]
    assert missing[0]["reason"] == "NOT_FOUND"
    resumed = planning.resume_director_plan(
        factory, settings, waiting.loop_id, actor, decision=answer(waiting)
    )
    assert resumed.status == "COMPLETED", (resumed.model_dump_json(), errors)
    assert resumed.loop_id == waiting.loop_id
    assert (
        planning.resume_director_plan(
            factory, settings, waiting.loop_id, actor, decision=answer(waiting)
        )
        == resumed
    )
