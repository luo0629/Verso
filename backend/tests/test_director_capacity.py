"""Long director drafts must survive scene creation, scoped checks and publication."""

import json
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from test_agent_model import model_service as model_service
from test_contexts import approved_board
from test_director_creation import approved_script, start
from test_director_planning import install_model, plan_value, prepare
from test_director_revision import (
    checks,
    install_revision,
    revise_visual_description_without_fixing_missing_dialogue,
)
from test_screenwriter_creation import approve, run_once
from test_series_performance_contracts import performance_scene
from test_short_drama_delivery import authorized_run

from app.agents.contracts import ScriptContent, StoryboardContent, StoryboardContentV3
from app.application.commands import start_run
from app.application.director_checks import merge_patch, project_director_observation, revision_view
from app.application.director_execution import director_validation_stage
from app.application.director_performance import performance_contract_issues
from app.application.director_planning import plan_director
from app.application.director_validation import publication_content
from app.application.director_working import assemble_working
from app.core.errors import DomainError
from app.domain.agent_tools import AgentToolCall, AgentToolFeedback
from app.domain.director_performance import (
    PerformanceCheckParameters,
    PerformanceRevisionSeed,
    PerformanceWorkingStoryboard,
)
from app.domain.director_planning import (
    RESEARCH_TOOL,
    DirectorPlan,
    InvestigateProductionParameters,
)
from app.domain.director_revision import (
    CHECK_TOOL,
    DirectorCheckParameters,
    DirectorRevisionSeed,
    DirectorWorkingFragment,
    DirectorWorkingStoryboard,
)
from app.domain.versions import digest

DURATIONS = [
    [3000, 800, 1100, 1100],
    [1300, 1700, 1000, 2000, 900, 850, 750, 1500],
    [1200, 800, 1450, 1550, 1000, 1300, 700, 2200, 2400, 600, 800],
    [1200, 800, 1000, 600, 1000, 1000, 1100, 1300, 667, 633, 700],
]


def detailed_shot(number, duration):
    return {
        "shot_no": number,
        "duration_ms": duration,
        "visual_description": "景" * 110,
        "characters": ["AA", "BB"],
        "character_details": [
            {"character": name, "action": "动" * 35, "expression": "神" * 10, "gaze": "望" * 10}
            for name in ("AA", "BB")
        ],
        "motion": {
            "start": "起" * 35,
            "action": "动" * 55,
            "end": "止" * 35,
            "continuity_mode": "independent",
        },
        "composition": "构" * 38,
    }


def test_long_approved_script_reaches_director_planning_intact(
    client, episode, settings, model_service
):
    def configure(script):
        for scene in script["scenes"]:
            scene["action"] = "场" * 2000

    script = approved_script(client, episode, count=51, configure=configure)
    content = script["content_json"]
    assert len(json.dumps(content, ensure_ascii=False).encode()) > 262144
    run_id, actor, _ = prepare(client, episode, settings, source=script)
    sent, errors = install_model(model_service)
    outcome = plan_director(client.app.state.session_factory, settings, run_id, actor)
    assert outcome.status == "COMPLETED", (outcome.stop_code, errors)
    assert "场" * 2000 not in json.dumps(sent[0], ensure_ascii=False)
    assert "场" * 2000 in json.dumps(sent[-1], ensure_ascii=False)
    assert outcome.result.script_sha256 == digest(content)
    assert [scene.scene_id for scene in outcome.result.scenes] == [
        scene["scene_id"] for scene in content["scenes"]
    ]


def test_explicit_scene_selection_keeps_coverage_without_repeating_script_content():
    ids = [str(uuid4()) for _ in range(1000)]
    call = AgentToolCall(
        run_id=uuid4(),
        tool_name=RESEARCH_TOOL,
        idempotency_key="select",
        arguments={"query": {"path": "script", "scene_ids": ids}},
    )
    parameters = InvestigateProductionParameters.model_validate(call.arguments)
    assert parameters.query.scene_ids == ids
    script = {"scenes": [{"scene_id": identity, "action": "起身"} for identity in ids]}
    material = {"source_kind": "SCRIPT", "content": script, "content_sha256": digest(script)}
    observation = {
        "task_context": {"required": {"local": {"script": script}}},
        "startup": {"startup_input": {"script": script}},
        "evidence": [{"director_investigation": {"result": {"materials": [material]}}}],
    }
    project_director_observation(observation, "DIRECT_WORKING_SCENE")
    assert material == {"source_kind": "SCRIPT", "scene_ids": ids, "content_sha256": digest(script)}
    assert "起身" not in json.dumps(observation, ensure_ascii=False)


def test_four_scene_34_shot_draft_runs_through_real_check_and_review(
    client, episode, settings, model_service, monkeypatch
):
    def configure(script):
        script["characters"] = ["AA", "BB"]
        script["estimated_duration_ms"] = 40000
        for scene in script["scenes"]:
            scene["dialogue"][0]["speaker"] = "AA"

    def timed_plan(payload):
        plan = plan_value(payload)
        for scene, times in zip(plan["scenes"], DURATIONS, strict=True):
            scene["estimated_duration_ms"] = sum(times)
        return plan

    def generate(result, seed):
        scene = seed["scene"]
        index = scene["scene_no"] - 1
        offset = sum(map(len, DURATIONS[:index]))
        result["shots"] = [
            detailed_shot(offset + number, time) for number, time in enumerate(DURATIONS[index], 1)
        ]
        result["shots"][0]["dialogue_line_ids"] = [scene["dialogue"][0]["line_id"]]
        result["shots"][-1]["notes"] = "保留这场的完整动作" * 20

    prefix = f"/api/v1/episodes/{episode['id']}"
    assert client.patch(prefix, json={"target_duration_ms": 40000}).status_code == 200
    script = approved_script(client, episode, count=4, configure=configure)
    monkeypatch.setattr("test_director_creation.plan_value", timed_plan)
    sent, errors, base_errors = install_revision(
        model_service, monkeypatch, settings, mutate=generate
    )
    run_id, _ = start(client, episode, script, director_revision_rounds=3)
    run = run_once(client, settings, run_id)
    assert run["status"] == "WAITING_REVIEW", (run, errors, base_errors)
    (report,) = checks(client, run_id)
    draft = report["director_revision"]["working_storyboard"]
    assert len(json.dumps(draft, ensure_ascii=False).encode()) > 65536
    assert report["director_revision"]["initial_check"]["valid"]
    assert report["result"]["source_sha256"] == digest(draft)
    view = json.loads(sent[-1]["messages"][1]["content"])["data"]
    assert [scene["shot_count"] for scene in view["source"]["scenes"]] == [4, 8, 11, 11]
    assert all("shots" not in scene for scene in view["source"]["scenes"])
    (board,) = client.get(prefix + "/storyboards").json()
    shots = board["content_json"]["shots"]
    assert [shot["shot_no"] for shot in shots] == list(range(1, 35))
    assert [shot["duration_ms"] for shot in shots] == [
        duration for scene in DURATIONS for duration in scene
    ]
    assert [line for shot in shots for line in shot["dialogue_line_ids"]] == [
        scene["dialogue"][0]["line_id"] for scene in script["content_json"]["scenes"]
    ]
    assert shots[-1]["notes"] == "保留这场的完整动作" * 20
    for payload in sent:
        observation = json.loads(payload["messages"][2]["content"])["data"]["observation"]
        assert "script" not in observation["task_context"]["required"]["local"]
        assert "script" not in observation["startup"]["startup_input"]
    approve(client, run)
    calls = len(sent)
    assert run_once(client, settings, run_id)["status"] == "SUCCEEDED"
    assert len(sent) == calls


def test_large_scene_and_many_scenes_keep_all_shots_and_support_large_patches():
    plan_id = uuid4()
    evidence = [
        dict(
            manifest_id=uuid4(),
            source_id=uuid4(),
            bound_manifest_id=uuid4(),
            source_kind=kind,
            content_sha256="a" * 64,
        )
        for kind in ["SCRIPT", "VISUAL", "CAPABILITY"]
    ]
    scenes, fragments, script_scenes = [], [], []
    for number in range(1, 52):
        identity = {"scene_id": str(uuid4()), "scene_no": number}
        count = 101 if number == 51 else 1
        scenes.append(
            dict(
                scene_id=identity["scene_id"],
                dramatic_goal="出发",
                emotion="紧张",
                staging=["向前"],
                rhythm=["快"],
                estimated_duration_ms=1000 * count,
            )
        )
        script_scenes.append(identity | {"title": "河边", "action": "出发"})
        fragments.append(
            DirectorWorkingFragment.model_validate(
                identity
                | {
                    "plan_loop_id": plan_id,
                    "evidence": evidence,
                    "shots": [detailed_shot(i, 1000) | identity for i in range(1, count + 1)],
                }
            )
        )
    plan = DirectorPlan(
        objective="寻人",
        script_version_id=uuid4(),
        script_sha256="a" * 64,
        target_duration_ms=151000,
        estimated_duration_ms=151000,
        scenes=scenes,
        evidence=evidence,
        open_questions=[],
    )
    script = ScriptContent(
        title="寻找",
        summary="河边寻人",
        characters=["AA", "BB"],
        scenes=script_scenes,
        estimated_duration_ms=151000,
    )
    work = assemble_working(plan_id, plan, fragments)
    assert DirectorWorkingStoryboard.model_validate_json(work.model_dump_json()) == work
    board = publication_content(work).validate_against(script)
    assert len(board.shots) == 151 and board.shots[-1].scene_no == 51
    last = work.scenes[-1].model_dump(mode="json")
    params = {
        "operation_key": "check-scene",
        "source_sha256": digest(work.model_dump(mode="json")),
        "patch": {"scene_id": last["scene_id"], "start": 0, "end": 101, "shots": last["shots"]},
    }
    params["patch"]["shots"][-1]["notes"] = "已修正"
    call = AgentToolCall(
        run_id=uuid4(), tool_name=CHECK_TOOL, idempotency_key="check", arguments=params
    )
    seed = DirectorRevisionSeed(
        operation_key="check-scene",
        round=0,
        remaining_patches=1,
        source_sha256=params["source_sha256"],
        source=work,
        script=script,
        plan=plan,
        checks={
            "accepted": True,
            "valid": True,
            "check_sha256": "f" * 64,
            "issue_count": 0,
            "issues_truncated": False,
            "issues": [],
        },
    )
    patched = merge_patch(seed, DirectorCheckParameters.model_validate(call.arguments))
    assert patched.scenes[:-1] == work.scenes[:-1]
    assert patched.scenes[-1].shots[-1].notes == "已修正"
    assert work.scenes[-1].shots[-1].notes == ""
    assert (
        AgentToolFeedback(
            run_id=call.run_id,
            tool_name="request_art_opinion",
            idempotency_key="opinion",
            status="SUCCEEDED",
            result=last,
        ).result
        == last
    )


def test_performance_insertion_updates_only_derived_sequence_references():
    _, board = performance_scene()
    scene = {"scene_no": 1, "scene_id": board["shots"][0]["scene_id"], "shots": board["shots"]}
    source = PerformanceWorkingStoryboard.model_validate({"scenes": [scene]})
    original = source.model_dump(mode="json")
    scope = {"operation_key": "insert", "source_sha256": digest(original)}
    seed = PerformanceRevisionSeed.model_construct(**scope, source=source, remaining_patches=1)
    parameters = PerformanceCheckParameters.model_validate(
        scope
        | {
            "patch": {
                "scene_id": scene["scene_id"],
                "start": 1,
                "end": 1,
                "shots": [scene["shots"][0]],
            }
        }
    )
    updated = merge_patch(seed, parameters)
    assert [shot.performance.continuity_from_shot for shot in updated.scenes[0].shots] == [
        None,
        1,
        2,
        3,
    ]
    assert source.model_dump(mode="json") == original


def test_continuity_failure_points_to_the_actual_scene_and_preserves_adjacent_shots():
    script, board = performance_scene()
    board["shots"][1]["performance"]["space_start"] = "错位的空间"
    with pytest.raises(ValidationError) as invalid:
        StoryboardContentV3.model_validate(board)
    identity = script.scenes[0].scene_id
    scene = {"scene_id": identity, "scene_no": 1, "shots": board["shots"]}
    draft = PerformanceWorkingStoryboard.model_validate({"scenes": [scene]})
    (issue,) = performance_contract_issues(draft, invalid.value)
    assert (issue.scene_id, issue.slot, issue.field) == (identity, 1, "shots.1")
    assert "空间接续" in issue.message and "错位的空间" not in issue.message
    scenes = [
        {"scene_id": str(uuid4()), "scene_no": 1, "shots": [detailed_shot(1, 1000)]},
        scene | {"scene_no": 2},
        {"scene_id": str(uuid4()), "scene_no": 3, "shots": [detailed_shot(5, 1000)]},
    ]
    data = {
        "source": {"scenes": scenes},
        "script": script.model_dump(mode="json"),
        "plan": {"scenes": [{"scene_id": identity}]},
        "checks": {"issues": [issue.model_dump(mode="json")]},
    }
    frozen = digest(data)
    view = revision_view(data)
    assert digest(data) == frozen
    assert view["repair_scene_id"] == identity
    assert ["shots" in item for item in view["source"]["scenes"]] == [False, True, False]
    assert view["adjacent_shots"] == {
        "previous": scenes[0]["shots"][0],
        "next": scenes[2]["shots"][0],
    }


def test_invalid_assembly_logs_location_without_content(caplog):
    with (
        pytest.raises(DomainError) as error,
        director_validation_stage(uuid4(), "DIRECTOR_ASSEMBLY_INVALID", []),
    ):
        StoryboardContent.model_validate({"shots": [{"duration_ms": "PRIVATE_INPUT"}]})
    assert error.value.code == "DIRECTOR_ASSEMBLY_INVALID"
    assert "shots.0.duration_ms" in caplog.text and "PRIVATE_INPUT" not in caplog.text


def test_unattended_revision_exhaustion_stops_with_durable_work(
    client, episode, settings, model_service, monkeypatch
):
    def missing(result, seed):
        result["shots"][0]["dialogue_line_ids"] = []

    script = approved_script(client, episode, count=1)
    board, _ = approved_board(client, episode, script)
    root_id, _ = authorized_run(client, episode, UUID(board["id"]), generated_rights=True)
    _, errors, plan_errors = install_revision(
        model_service,
        monkeypatch,
        settings,
        mutate=missing,
        make_patch=revise_visual_description_without_fixing_missing_dialogue,
    )
    with client.app.state.session_factory.begin() as db:
        child = start_run(
            db,
            UUID(episode["id"]),
            "service-owner",
            "",
            uuid4().hex,
            uuid4().hex,
            settings=settings,
            script_version_id=UUID(script["id"]),
            professional_director=True,
            director_revision_rounds=3,
            producer_parent_run_id=root_id,
        )
        run_id = child.id
    run = run_once(client, settings, run_id)
    assert run["status"] == "FAILED", (run, errors, plan_errors)
    assert run["error_code"] == "DIRECTOR_REVISION_EXHAUSTED"
    reports = checks(client, run_id)
    assert [report["result"]["decision"] for report in reports] == ["REVISE"] * 3
    assert len(reports[-1]["director_revision"]["working_storyboard"]["scenes"]) == 1
