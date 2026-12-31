import json
from copy import deepcopy
from uuid import uuid4

from sqlalchemy import select
from test_agent_model import model_request
from test_agent_model import model_service as model_service
from test_director_creation import approved_script, start
from test_director_planning import activate
from test_harness_tools import execute, grant, upstream

from app.agents.contracts import read_script_content
from app.application.agent_limits import configure_agent_run
from app.application.director_checks import merge_patch
from app.application.director_research import approved_input, investigate_production
from app.application.director_revision import checked_receipt
from app.application.director_validation import check_work
from app.application.harness_client import local_harness_runtime
from app.application.harness_control import prepare_loop
from app.domain.director_planning import DirectorPlan, InvestigateProductionParameters
from app.domain.director_revision import (
    CHECK_TOOL,
    REVISION_VERSION,
    DirectorCheckParameters,
    DirectorRevisionDecision,
    DirectorRevisionSeed,
    DirectorWorkingStoryboard,
)
from app.domain.versions import digest
from app.persistence.agent_loops import AgentLoop, AgentLoopAction
from app.persistence.models import AgentToolInvocation, WorkflowRun
from app.providers.text import MockTextProvider


def draft(client, episode, settings):
    def dialogue(content):
        lines = content["scenes"][0]["dialogue"]
        lines.extend([dict(lines[0], line_id=str(uuid4())) for _ in range(2)])

    source = approved_script(client, episode, count=1, configure=dialogue)
    run_id, _ = start(client, episode, source, director_revision_rounds=3)
    actor = activate(client, episode, settings, run_id)
    with client.app.state.session_factory.begin() as db:
        configure_agent_run(db, run_id, actor)
        run = db.get(WorkflowRun, run_id)
        script, _ = approved_input(db, run, actor, settings)
        content = read_script_content(script.content_json)
        evidence = []
        for query in [
            {"path": "script"},
            {"path": "visual"},
            {"path": "capabilities", "provider": "mock", "model": "mock"},
        ]:
            result = investigate_production(
                db,
                settings,
                run,
                actor,
                InvestigateProductionParameters.model_validate({"query": query}),
            )
            evidence.extend(
                {k: v for k, v in item.items() if k != "content"} for item in result["materials"]
            )
        identity = content.scenes[0].scene_id
        duration = run.input_json["target_duration_ms"]
        plan = DirectorPlan.model_validate(
            {
                "objective": "送信",
                "script_version_id": script.id,
                "script_sha256": digest(script.content_json),
                "target_duration_ms": duration,
                "estimated_duration_ms": duration,
                "evidence": evidence,
                "open_questions": [],
                "scenes": [
                    {
                        "scene_id": identity,
                        "dramatic_goal": "找到失主",
                        "emotion": "期待",
                        "staging": ["走向河边"],
                        "rhythm": ["先慢后快"],
                        "estimated_duration_ms": duration,
                    }
                ],
            }
        )
        shots = MockTextProvider().storyboard(content, duration).model_dump(mode="json")["shots"]
        shots[1]["motion"].update(continuity_mode="continuous", start="突然出现在桥上")
        work = DirectorWorkingStoryboard.model_validate(
            {"scenes": [{"scene_id": identity, "scene_no": 1, "shots": shots}]}
        )
    return run_id, content, plan, work


def test_located_repair_evidence(client, episode, settings, monkeypatch):
    run_id, script, plan, work = draft(client, episode, settings)
    scene = work.scenes[0]
    shots = scene.shots
    lines = shots[0].dialogue_line_ids
    shots[0].dialogue_line_ids = [lines[1], lines[0], lines[0], str(uuid4())]
    shots[1].duration_ms = 1
    shots[2].sound_effects = ["unavailable"]
    monkeypatch.setattr("app.application.short_drama_director.root_for_workflow", lambda *_: run_id)
    with client.app.state.session_factory.begin() as db:
        run = db.get(WorkflowRun, run_id)
        result = check_work(db, run, work, plan, settings, "0" * 64)
        issues = {i.code: i for i in result.issues}
        motion = issues["DIRECTOR_MOTION"].repair
        assert motion.actual == shots[1].motion.start and motion.expected == shots[0].motion.end
        assert motion.basis.model_dump() == {
            "field": "motion.end",
            "slot": 0,
            "scene_id": scene.scene_id,
        }
        assert motion.allowed_fields == ["motion.start"] and motion.recheck_slots == [0, 1, 2]
        assert motion.linked_fields == ["visual_description", "motion.action", "motion.end"]
        slots = list(range(len(shots)))
        shot = issues["DIRECTOR_SHOT_DURATION"].repair
        assert shot.linked_slots == [i for i in slots if i != 1] and shot.recheck_slots == [1]
        total = issues["DIRECTOR_SCENE_DURATION"].repair
        assert total.linked_slots == total.recheck_slots == slots
        assert total.expected == plan.estimated_duration_ms
        assert (
            total.allowed_fields
            == total.linked_fields
            == shot.allowed_fields
            == shot.linked_fields
            == ["duration_ms"]
        )
        for code in ("MISSING", "DUPLICATE", "REFERENCE", "ORDER"):
            repair = issues["DIRECTOR_DIALOGUE_" + code].repair
            assert repair.expected == [item.line_id for item in script.scenes[0].dialogue]
            assert repair.allowed_fields == ["dialogue_line_ids"]
            assert repair.linked_slots == repair.recheck_slots == slots
        sound = issues["SHORT_DRAMA_SFX_REQUIRED"].repair
        assert sound.allowed_fields == ["sound_effects"] and sound.recheck_slots == [2]
        shots[0].transition_out = "fade"
        invalid = check_work(db, run, work, plan, settings, "0" * 64)
        assert all(i.repair is None for i in invalid.issues if i.code == "DIRECTOR_MOTION")


def test_director_revise_then_clean_accept(client, episode, settings, model_service):
    commands = []

    def respond(data, n):
        name, args = commands[n - 1]
        if name == "submit_revision_decision":
            receipt = json.loads(data["messages"][-1]["content"])
            args["check_sha256"] = receipt["result"]["check_sha256"]
        return name, args

    factory = client.app.state.session_factory
    with upstream(settings, respond) as calls, local_harness_runtime(client.app, settings) as pi:
        run_id, script, plan, work = draft(client, episode, settings)
        for index, decision in enumerate(("REVISE", "ACCEPT")):
            key = f"director-revision/1:round:{index}:check:attempt:0"
            source = digest(work.model_dump(mode="json"))
            args = {"operation_key": key, "source_sha256": source}
            commands.append((CHECK_TOOL, args))
            if not index:
                scene = work.scenes[0]
                fixed = scene.shots[1].model_dump(mode="json")
                fixed["motion"]["start"] = scene.shots[0].motion.end
                fixed["motion"]["action"] = "向前迈步"
                fixed["motion"]["end"] = "停在河岸"
                fixed["visual_description"] = "从场地中心走向河岸"
                patch = {"scene_id": scene.scene_id, "start": 1, "end": 2, "shots": [fixed]}
                invalid = deepcopy(patch)
                invalid["shots"][0]["duration_ms"] += 100
                commands.extend(
                    [(CHECK_TOOL, args | {"patch": invalid}), (CHECK_TOOL, args | {"patch": patch})]
                )
            commands.append(
                (
                    "submit_revision_decision",
                    {
                        "schema_version": REVISION_VERSION,
                        "source_sha256": source,
                        "decision": decision,
                        "reason": "核实完整工作稿",
                    },
                )
            )
            with factory.begin() as db:
                run = db.get(WorkflowRun, run_id)
                params = DirectorCheckParameters.model_validate(args)
                checks = check_work(
                    db, run, work, plan, settings, digest(params.model_dump(mode="json"))
                )
                assert [i.code for i in checks.issues] == ([] if index else ["DIRECTOR_MOTION"])
                seed = DirectorRevisionSeed(
                    operation_key=key,
                    round=index,
                    remaining_patches=1 - index,
                    source_sha256=source,
                    source=work,
                    script=script,
                    plan=plan,
                    checks=checks,
                )
                model = model_request(
                    run_id,
                    agent_name="director",
                    stage="storyboard",
                    operation_key=key,
                    result_schema_version=REVISION_VERSION,
                    messages=[{"role": "user", "data": seed.model_dump(mode="json")}],
                )
                scope = prepare_loop(
                    db,
                    model,
                    "submit_revision_decision",
                    DirectorRevisionDecision.model_json_schema(),
                    tool_names=(CHECK_TOOL,),
                )
            grant(client, scope, [CHECK_TOOL])
            request = execute(scope) | {
                "stepKey": key,
                "delivery": "submit_revision_decision",
                "schema": DirectorRevisionDecision.model_json_schema(),
                "phase": "CHECK_DIRECTOR",
                "seed": seed.model_dump_json(),
                "domainTools": [CHECK_TOOL],
                "revision": {
                    "source": source,
                    "operation": key,
                    "scenes": work.model_dump(mode="json")["scenes"],
                    "remaining": 1 - index,
                },
            }
            outcome = pi.execute(request, scope)
            assert outcome["status"] == "COMPLETED", outcome.get("code")
            assert outcome["result"]["decision"] == decision
            with factory() as db:
                loop = db.get(AgentLoop, scope.loop_id)
                checked, receipt = checked_receipt(db, loop, outcome["result"]["check_sha256"])
                assert receipt.valid and (checked.patch is None) == bool(index)
                work = merge_patch(seed, checked)
                assert digest(work.model_dump(mode="json")) == receipt.content_sha256
        assert len(calls) == 6
        assert "DIRECTOR_FIELD_DENIED" in str(calls[2]["messages"])
        with factory() as db:
            assert (
                len(
                    db.scalars(
                        select(AgentToolInvocation).where(
                            AgentToolInvocation.tool_name == CHECK_TOOL
                        )
                    ).all()
                )
                == 3
            )
            assert (
                db.scalars(select(AgentLoopAction).where(AgentLoopAction.kind == "PROGRESS"))
                .one()
                .request_json["progress"]["noProgress"]
                is False
            )
