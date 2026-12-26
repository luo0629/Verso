import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import UUID, uuid4

import httpx
import pytest
from art_direction_support import draft_from_feedback, reference_set
from sqlalchemy import select
from test_agent_loop_recovery import crash_pi
from test_agent_model import call_response
from test_agent_runtime import final, tool_feedback
from test_audio_voice_profiles import ledger, scene_mapping, version_profile_url, voice
from test_collaboration import create_episode, create_project, register
from test_director_revision import install_revision
from test_native_media_integration import catalog_version, configure
from test_producer_planning import model_service as model_service
from test_short_drama_delivery import (
    approve_recordings,
    authorized_run,
    bind_delivery_visuals,
    delivery_font,
)
from test_short_drama_delivery import (
    review_case as review_case,
)
from test_short_drama_delivery import (
    timeline_case as timeline_case,
)
from test_text_contract_v2 import legacy_script, make_asset, save_script
from test_visual_bible import edit, lock
from test_visual_bible import path as visual_bible_path

from app.application import art_direction
from app.application.agent_limits import action_usage
from app.application.agent_workflows import WorkflowRecoveryFailed
from app.application.audio_voice_catalog import query_voice_catalog, read_voice_catalog_source
from app.application.gateway_accounting import latest_receipt
from app.application.generation_queue_reads import queue_overview
from app.application.producer_interaction import command_rows
from app.application.production_versions import find_binding
from app.application.render_execution import execute_render
from app.application.render_inputs import SourceObject
from app.application.runtime import execute_run
from app.application.short_drama_audio import (
    DIALOGUE_PLAN,
    publish_voice_casting,
    read_voice_casting_input,
)
from app.application.short_drama_delivery import DeliveryPlan, queue_short_drama_delivery
from app.application.short_drama_diagnostics import DETAIL, ShortDramaFailure
from app.application.short_drama_production import advance_pending, set_progress, stage_delivery
from app.core.errors import DomainError
from app.domain.art_generation import DELIVERY_KEY, DELIVERY_KIND
from app.domain.model_gateway import GatewayPolicy
from app.domain.timelines import TimelineCreate
from app.domain.versions import SHORT_DRAMA_VOICE_INPUT, digest
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.agent_loops import AgentLoop, AgentLoopAction, AgentLoopQuestion
from app.persistence.art_proposals import ArtApprovedVersion, ArtProposalVersion
from app.persistence.audio_voices import AudioVoiceVersion
from app.persistence.base import utcnow
from app.persistence.human_reviews import HumanReviewDecision, HumanReviewRequest
from app.persistence.model_gateway import GatewayCall
from app.persistence.models import (
    AgentToolInvocation,
    AuditEvent,
    OutboxEvent,
    Project,
    Script,
    Storyboard,
    WorkflowRecoveryCounter,
    WorkflowRun,
)
from app.persistence.render_jobs import RenderJob
from app.persistence.render_manifests import RenderArtifact
from app.workers import tasks as worker_tasks
from app.workers.tasks import pending_workflow_events


def create_short_drama(client, episode, script, *, key=None, **overrides):
    return client.post(
        f"/api/v1/episodes/{episode['id']}/short-drama",
        headers={"Idempotency-Key": key or uuid4().hex},
        json={
            "script_version_id": script["id"],
            "generated_media_rights_confirmed": True,
            **overrides,
        },
    )


def progress(client, episode):
    return client.get(f"/api/v1/episodes/{episode['id']}/short-drama").json()


@pytest.fixture
def configured_episode(client, settings):
    register(client, "short-drama-configured@example.com")
    episode = create_episode(client, create_project(client))
    configure(client, settings)
    return episode


def test_preflight_identifies_missing_models_before_any_work(client, settings):
    register(client, "short-drama-preflight@example.com")
    episode = create_episode(client, create_project(client))
    content = legacy_script()
    content["scenes"][0]["dialogue"] = []
    script = save_script(client, episode, content=content, approve=False)
    settings.provider = "account"

    readiness = client.get(
        f"/api/v1/episodes/{episode['id']}/short-drama/preflight",
        params={"script_version_id": script["id"]},
    )
    assert readiness.status_code == 200, readiness.text
    assert [
        (issue["phase"], issue["service_kind"], issue["code"])
        for issue in readiness.json()["issues"]
    ] == [
        ("PLANNING", "TEXT", "SHORT_DRAMA_TEXT_SERVICE_REQUIRED"),
        ("SHOTS", "IMAGE", "SHORT_DRAMA_VISUAL_SERVICE_REQUIRED"),
    ]
    denied = create_short_drama(client, episode, script)
    assert denied.status_code == 422, denied.text
    assert denied.json()["error"]["code"] == "SHORT_DRAMA_TEXT_SERVICE_REQUIRED"
    assert progress(client, episode) is None
    with client.app.state.session_factory() as db:
        assert db.get(Script, UUID(script["id"])).status == "READY_FOR_REVIEW"


def test_audio_receipt_failure_preserves_only_public_diagnostics():
    for code, expected in [
        ("AUDIO_RESULT_NOT_READY", "AUDIO_RESULT_NOT_READY"),
        ("PRIVATE_AUDIO_FAILURE", "INTERNAL_ERROR"),
    ]:
        failure = ShortDramaFailure(DomainError(code, "private details"), service_kind="AUDIO")
        record = failure.record("AUDIO")
        assert record["code"] == expected
        assert "private details" not in json.dumps(record)


def test_saved_failure_details_are_visible_only_to_the_service_owner(client, configured_episode):
    episode = configured_episode
    auth = client.headers["Authorization"]
    content = legacy_script()
    content["scenes"][0]["dialogue"] = []
    script = save_script(client, episode, content=content)
    queued = create_short_drama(client, episode, script)
    assert queued.status_code == 202, queued.text
    run_id = UUID(queued.json()["run_id"])
    with client.app.state.session_factory.begin() as db:
        run = db.get(WorkflowRun, run_id)
        issue = ShortDramaFailure(
            DomainError("GATEWAY_PROVIDER_AUTHENTICATION_FAILED", "internal provider details"),
            service_kind="IMAGE",
            service={"supplier": "private-supplier", "model": "private-model"},
            service_owner=run.input_json["created_by"],
        )
        run.status, run.error_code = "FAILED", issue.code
        set_progress(db, run, "FAILED", stopped_phase="SHOTS", **{DETAIL: issue.record("SHOTS")})
    assert progress(client, episode)["issue"] == {
        "phase": "SHOTS",
        "code": "GATEWAY_PROVIDER_AUTHENTICATION_FAILED",
        "service_kind": "IMAGE",
        "supplier": "private-supplier",
        "model": "private-model",
    }
    member_email = "short-drama-diagnostic-viewer@example.com"
    member = register(client, member_email)
    client.headers["Authorization"] = auth
    added = client.post(
        f"/api/v1/projects/{episode['project_id']}/members",
        json={"email": member_email, "role": "viewer"},
    )
    assert added.status_code == 201, added.text
    client.headers["Authorization"] = "Bearer " + member["access_token"]
    issue = progress(client, episode)["issue"]
    assert issue["code"] == "GATEWAY_PROVIDER_AUTHENTICATION_FAILED"
    assert issue["supplier"] is None and issue["model"] is None
    events = client.get(f"/api/v1/runs/{run_id}/events")
    assert events.status_code == 200, events.text
    assert "private-model" not in events.text and DETAIL not in events.text


def test_confirmation_is_atomic_and_replay_preserves_exact_grant(
    client, configured_episode, settings
):
    episode = configured_episode
    script = save_script(client, episode, approve=False)
    font_id = delivery_font(client, episode, script)
    options = {"font_file_id": str(font_id)}
    denied = create_short_drama(
        client, episode, script, generated_media_rights_confirmed=False, **options
    )
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "SHORT_DRAMA_RIGHTS_REQUIRED"
    denied = create_short_drama(client, episode, script, **options)
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "SHORT_DRAMA_SPEECH_SERVICE_REQUIRED"
    assert progress(client, episode) is None
    factory = client.app.state.session_factory
    with factory() as db:
        assert db.get(Script, UUID(script["id"])).status == "READY_FOR_REVIEW"
        assert db.scalar(select(WorkflowRun.id)) is None

    content = legacy_script()
    content["scenes"][0]["dialogue"] = []
    edited = client.post(
        f"/api/v1/episodes/{episode['id']}/scripts",
        json={"expected_version_no": 1, "content": {"estimated_duration_ms": 30000, **content}},
    )
    assert edited.status_code == 201, edited.text
    script = edited.json()
    key = uuid4().hex
    queued = create_short_drama(client, episode, script, key=key)
    assert queued.status_code == 202, queued.text
    assert create_short_drama(client, episode, script, key=key).json() == queued.json()
    conflict = create_short_drama(client, episode, script, key=key, font_file_id=str(uuid4()))
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    run_id = UUID(queued.json()["run_id"])
    with factory() as db:
        run = db.get(WorkflowRun, run_id)
        assert db.get(Script, UUID(script["id"])).status == "APPROVED"
        commands = command_rows(db, run, UUID(episode["project_id"]))
        assert [command.snapshot_json["payload"] for command in commands] == [{"action": "PLAN"}]
        grant = db.scalar(select(AuditEvent).where(AuditEvent.action == "short_drama.authorized"))
        assert grant.details_json == run.input_json["short_drama"]
    assert progress(client, episode)["phase"] == "PLANNING"
    advance_pending(factory, settings)
    assert progress(client, episode)["phase"] == "PLANNING"


def save_voice(client, project_id, speaker, voice):
    saved = client.post(
        f"/api/v1/projects/{project_id}/audio-voices",
        json={
            "creation_key": str(uuid4()),
            "speaker": speaker,
            "expected_version_no": 0,
            "model_config_version": catalog_version(client, project_id),
            "parameters": {"voice": voice},
        },
    )
    assert saved.status_code == 201, saved.text
    return saved.json()["id"]


def test_changed_speech_model_recasts_saved_voices_on_the_frozen_route(
    client, configured_episode, settings
):
    episode = configured_episode
    project_id = UUID(episode["project_id"])
    script = save_script(client, episode)
    lines = script["content_json"]["scenes"][0]["dialogue"]
    configure(client, settings, "speech", "openai_tts", model="old-tts-model")
    original = {
        speaker: save_voice(client, project_id, speaker, "test-voice")
        for speaker in ("主角", "旁白")
    }
    configure(client, settings, "speech", "openai_tts", revision=1, model="new-tts-model")
    preflight = client.get(
        f"/api/v1/episodes/{episode['id']}/short-drama/preflight",
        params={"script_version_id": script["id"]},
    )
    assert preflight.status_code == 200, preflight.text
    ready = preflight.json()
    assert ready["issues"] == ready["blocked_voices"] == []
    assert ready["needed_voices"] == [
        {"speaker": speaker, "character_asset_id": None} for speaker in original
    ]
    queued = create_short_drama(client, episode, script)
    assert queued.status_code == 202, queued.text
    run_id = UUID(queued.json()["run_id"])
    factory = client.app.state.session_factory
    with factory() as db:
        run = db.get(WorkflowRun, run_id)
        casting = read_voice_casting_input(db, project_id, run_id)
        assert casting.speech_service["configuration"]["model"] == "new-tts-model"
        assert {role.speaker for role in casting.roles} == original.keys()
        catalog = query_voice_catalog(
            read_voice_catalog_source(db, settings, project_id, run.input_json["created_by"])
        )
        assert catalog.model == "new-tts-model"
        assert find_binding(db, project_id, DIALOGUE_PLAN, run_id) is None

    # The account changes back during casting. Neither check may drift to the old model.
    configure(client, settings, "speech", "openai_tts", revision=2, model="old-tts-model")
    with factory.begin() as db:
        run = db.get(WorkflowRun, run_id, with_for_update=True)
        choices = {role.role_id: "another-voice" for role in casting.roles}
        publish_voice_casting(db, settings, run, choices, catalog=catalog)
        plan = find_binding(db, project_id, DIALOGUE_PLAN, run_id).snapshot_json
        for line in lines:
            speaker = line["speaker"]
            identity = plan["voices"][line["line_id"]]["voice_version_id"]
            current = db.get(AudioVoiceVersion, UUID(identity))
            assert current.speaker == speaker and current.version_no == 2
            assert current.configuration_json["model"] == "new-tts-model"
            assert current.service_snapshot_json == casting.speech_service
            previous = db.get(AudioVoiceVersion, UUID(original[speaker]))
            assert (
                previous.version_no == 1 and previous.configuration_json["model"] == "old-tts-model"
            )


def test_changed_speech_model_blocks_explicit_character_profile(
    client, configured_episode, settings
):
    episode = configured_episode
    project_id = episode["project_id"]
    configure(client, settings, "speech", "openai_tts", model="old-tts-model")
    with client.app.state.session_factory.begin() as db:
        character = make_asset(db, project_id, "CHARACTER")
    content = legacy_script()
    content["character_assets"] = [{"character": "主角", "asset": character}]
    content["scenes"][0]["dialogue"] = content["scenes"][0]["dialogue"][:1]
    script = save_script(client, episode, content)
    mapping = scene_mapping(episode, script, script["content_json"]["scenes"][0], 10)
    approved = ledger(client, episode, [mapping])
    saved = voice(client, project_id, character, "主角", "test-voice", 0)
    profile = client.post(
        version_profile_url(project_id, character),
        json={
            "creation_key": str(uuid4()),
            "expected_version_no": 0,
            "ledger_version_id": approved["head"]["approved_version_id"],
            "default_voice_version_id": saved["id"],
        },
    )
    assert profile.status_code == 201, profile.text
    configure(client, settings, "speech", "openai_tts", revision=1, model="new-tts-model")
    response = client.get(
        f"/api/v1/episodes/{episode['id']}/short-drama/preflight",
        params={"script_version_id": script["id"]},
    )
    assert response.status_code == 200, response.text
    ready = response.json()
    assert ready["needed_voices"] == []
    assert ready["blocked_voices"] == [
        {"speaker": "主角", "reason": "已保存音色与其语音模型配置不一致，请重新选择音色。"}
    ]
    assert [issue["code"] for issue in ready["issues"]] == ["MEDIA_SERVICE_CONFIG_CHANGED"]
    denied = create_short_drama(client, episode, script)
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "MEDIA_SERVICE_CONFIG_CHANGED"


def test_admission_freezes_only_missing_voice_roles(client, configured_episode, settings):
    episode = configured_episode
    project_id = UUID(episode["project_id"])
    configure(client, settings, "speech", "openai_tts")
    content = legacy_script()
    content["characters"].append("访客")
    content["scenes"][0]["dialogue"].append({"speaker": "访客", "text": "等候多时。"})
    script = save_script(client, episode, content=content, approve=False)

    existing = save_voice(client, project_id, "主角", "test-voice")
    key = uuid4().hex
    queued = create_short_drama(client, episode, script, key=key)
    assert queued.status_code == 202, queued.text
    replay = create_short_drama(client, episode, script, key=key)
    assert replay.json() == queued.json()
    run_id = UUID(queued.json()["run_id"])
    factory = client.app.state.session_factory
    with factory() as db:
        run = db.get(WorkflowRun, run_id)
        casting = read_voice_casting_input(db, project_id, run_id)
        assert {(role.speaker, role.character_asset_id) for role in casting.roles} == {
            ("旁白", None),
            ("访客", None),
        }
        binding = find_binding(db, project_id, SHORT_DRAMA_VOICE_INPUT, run_id)
        assert binding is not None
        frozen = binding.snapshot_json["dialogue"]
        assert {voice["voice_version_id"] for voice in frozen["voices"].values()} == {existing}
        assert find_binding(db, project_id, DIALOGUE_PLAN, run_id) is None
        assert [row.snapshot_json["action"] for row in command_rows(db, run, project_id)] == [
            "PLAN"
        ]
        catalog = query_voice_catalog(
            read_voice_catalog_source(db, settings, project_id, run.input_json["created_by"])
        )

    private = client.get(
        f"/api/v1/projects/{project_id}/production-versions/bindings",
        params={"resource_id": str(run_id), "resource_type": SHORT_DRAMA_VOICE_INPUT},
    )
    assert private.status_code == 200, private.text
    assert private.json() == []

    configure(client, settings, "speech", "openai_tts", revision=1, key="rotated-casting-test")
    manual = save_voice(client, project_id, "旁白", "test-voice")
    choices = {role.role_id: "another-voice" for role in casting.roles}
    for _ in range(2):
        with factory.begin() as db:
            run = db.get(WorkflowRun, run_id, with_for_update=True)
            publish_voice_casting(db, settings, run, choices, catalog=catalog)
            versions = {
                row.speaker: row
                for row in db.scalars(
                    select(AudioVoiceVersion).where(AudioVoiceVersion.project_id == project_id)
                )
            }
            assert set(versions) == {"主角", "旁白", "访客"}
            assert {row.version_no for row in versions.values()} == {1}
            assert str(versions["主角"].id) == existing
            assert str(versions["旁白"].id) == manual
            assert versions["访客"].configuration_json["parameters"] == {"voice": "another-voice"}
            assert (
                versions["访客"].configuration_json["model_config_version"]
                == catalog.configuration_version
            )
            exact = find_binding(db, project_id, DIALOGUE_PLAN, run_id).snapshot_json
            for scene in script["content_json"]["scenes"]:
                for line in scene["dialogue"]:
                    assert exact["voices"][line["line_id"]]["voice_version_id"] == str(
                        versions[line["speaker"]].id
                    )


def test_only_project_owner_can_authorize_short_drama(client):
    owner = register(client, "short-drama-owner@example.com")
    project = create_project(client)
    episode = create_episode(client, project)
    script = save_script(client, episode, approve=False)
    editor = register(client, "short-drama-editor@example.com")
    client.headers["Authorization"] = "Bearer " + owner["access_token"]
    member = client.post(
        f"/api/v1/projects/{project['id']}/members",
        json={"email": "short-drama-editor@example.com", "role": "editor"},
    )
    assert member.status_code == 201, member.text
    client.headers["Authorization"] = "Bearer " + editor["access_token"]
    rejected = create_short_drama(client, episode, script)
    assert rejected.status_code == 403, rejected.text
    assert progress(client, episode) is None


def test_repeated_recovery_failures_pause_original_delivery_across_broker_messages(
    client, configured_episode, settings, monkeypatch
):
    from app.application import producer_execution

    episode = configured_episode
    content = legacy_script()
    content["scenes"][0]["dialogue"] = []
    script = save_script(client, episode, content=content)
    accepted = create_short_drama(client, episode, script)
    assert accepted.status_code == 202, accepted.text
    run_id = UUID(accepted.json()["run_id"])
    factory = client.app.state.session_factory
    with factory() as db:
        original = db.scalar(select(OutboxEvent).where(OutboxEvent.run_id == run_id))
        revision, outbox_id = original.revision, original.id
    failures = []

    def unavailable(*_):
        failures.append(1)
        raise RuntimeError("synthetic recovery failure")

    monkeypatch.setattr(worker_tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_tasks, "session_factory", lambda *_: factory)
    monkeypatch.setattr(producer_execution, "_invoke", unavailable)
    for _ in range(worker_tasks.MAX_WORKFLOW_RECOVERY_FAILURES - 1):
        with pytest.raises(WorkflowRecoveryFailed):
            worker_tasks.execute_workflow.run(str(run_id), revision)
    worker_tasks.execute_workflow.run(str(run_id), revision)
    worker_tasks.execute_workflow.run(str(run_id), revision)
    assert len(failures) == worker_tasks.MAX_WORKFLOW_RECOVERY_FAILURES
    with factory() as db:
        assert db.get(WorkflowRecoveryCounter, outbox_id).failure_count == len(failures)
        assert all(event.run_id != run_id for event in pending_workflow_events(db))
    advance_pending(factory, settings)
    assert progress(client, episode)["error_code"] == "WORKFLOW_RECOVERY_LIMIT"
    producer = client.get(f"/api/v1/runs/{run_id}/producer").json()
    assert producer["pending_command"]["error_code"] == "WORKFLOW_RECOVERY_LIMIT"
    assert producer["can_recover"]
    recovered = client.post(
        f"/api/v1/runs/{run_id}/producer/commands",
        headers={"Idempotency-Key": uuid4().hex},
        json={
            "action": "RECOVER",
            "expected_revision": revision,
            "command_id": producer["pending_command"]["command_id"],
        },
    )
    assert recovered.status_code == 202, recovered.text
    with factory() as db:
        assert db.get(WorkflowRecoveryCounter, outbox_id) is None
        assert [event.id for event in pending_workflow_events(db) if event.run_id == run_id] == [
            outbox_id
        ]


def start_automatic_art(client, episode, settings, model_service):
    content = legacy_script()
    content["scenes"][0]["dialogue"] = []
    script = save_script(client, episode, content=content)
    settings.model_gateway_policy = GatewayPolicy()
    settings.llm_response_format = "json_schema"
    queued = create_short_drama(client, episode, script)
    assert queued.status_code == 202, queued.text
    root = UUID(queued.json()["run_id"])
    factory = client.app.state.session_factory

    def plan_model(request):
        assert not tool_feedback(json.loads(request.content))
        return httpx.Response(
            200,
            json=call_response(
                ("overview", "investigate_project", {"query": {"path": "overview"}}),
                ("reviews", "investigate_project", {"query": {"path": "reviews"}}),
                ("status", "verso_read_production_status", {"run_id": str(root)}),
            ),
        )

    model_service(plan_model)
    execute_run(factory, settings, root, progress(client, episode)["revision"])
    advance_pending(factory, settings)
    state = progress(client, episode)
    assert state["phase"] == "ART", state
    execute_run(factory, settings, root, state["revision"])
    with factory() as db:
        (child_id,) = db.scalars(
            select(AgentRunLimit.run_id).where(AgentRunLimit.parent_run_id == root)
        ).all()
        child = db.get(WorkflowRun, child_id)
        assert child.status == "QUEUED"
        return script, root, child_id, child.revision


@pytest.mark.parametrize("cancel", [False, True])
def test_art_correction_reenters_after_interruption_without_human_answer(
    client, configured_episode, settings, model_service, monkeypatch, cancel
):
    episode = configured_episode
    factory = client.app.state.session_factory
    script, _, child_id, revision = start_automatic_art(client, episode, settings, model_service)
    calls = []

    def art_model(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 1:
            reply = call_response(
                ("visual", "investigate_art", {"query": {"path": "visual"}}),
                ("model", "investigate_art", {"query": {"path": "model"}}),
                (
                    "script",
                    "verso_read_content",
                    {"episode_id": episode["id"], "version_id": script["id"]},
                ),
            )
        elif len(calls) == 2:
            reply = final("HUMAN_REVIEW")
        else:
            draft = draft_from_feedback(payload)
            assert not draft["proposal"]["references"]
            reply = call_response(("compare", "compare_art_options", {"draft": draft}))
        return httpx.Response(200, json=reply)

    model_service(art_model)
    with crash_pi(
        client,
        settings,
        monkeypatch,
        "feedback",
        when=lambda state: "art_correction" in json.dumps(state["messages"][-1]),
    ):
        execute_run(factory, settings, child_id, revision)
    advance_pending(factory, settings)
    assert progress(client, episode)["phase"] == "ART"
    assert len(calls) == 2
    if cancel:
        path = f"/api/v1/episodes/{episode['id']}/task-cleanup"
        preview = client.get(path).json()
        result = client.post(path, json={"token": preview["token"], "cancel_pending": True})
        assert result.status_code == 200, result.text
    execute_run(factory, settings, child_id, revision)
    if cancel:
        assert progress(client, episode)["status"] == "CANCELLED"
        assert len(calls) == 2
        return
    assert len(calls) == 3
    assert len(tool_feedback(calls[2])) == 3
    assert "art_correction" in json.dumps(calls[2]["messages"][-1])
    with factory() as db:
        loop = db.scalars(select(AgentLoop).where(AgentLoop.run_id == child_id)).one()
        assert loop.status == "COMPLETED"
        assert loop.outcome_json["model_turns"] == 3
        assert db.get(WorkflowRun, child_id).status == "WAITING_REVIEW"
        assert (
            db.scalar(select(AgentLoopQuestion.id).where(AgentLoopQuestion.loop_id == loop.id))
            is None
        )
    advance_pending(factory, settings)
    with factory() as db:
        assert db.get(WorkflowRun, child_id).status == "QUEUED"


@pytest.mark.parametrize(
    "case",
    [
        "unchanged",
        "model_complete",
        "protected_change",
        "explicit_style",
        "unresolved_question",
        "safe_alternative",
        "stale",
    ],
)
def test_short_drama_reuses_only_a_complete_unchanged_art_design(
    client, configured_episode, settings, model_service, monkeypatch, case
):
    episode = configured_episode
    project = {"id": episode["project_id"]}
    created = edit(client, project, art_style="油画")
    assert created.status_code == 201, created.text
    locked = (
        created
        if case == "explicit_style"
        else lock(client, project, created.json()["version_no"], ["art_style"])
    )
    assert locked.status_code == 201, locked.text
    baseline = locked.json()
    factory = client.app.state.session_factory
    script, root, child_id, art_revision = start_automatic_art(
        client, episode, settings, model_service
    )

    if case == "model_complete":
        monkeypatch.setattr(art_direction, "_short_drama_completion", lambda *_: None)
    art_calls = []
    draft = None

    def art_model(request):
        nonlocal draft
        payload = json.loads(request.content)
        art_calls.append(payload)
        feedback = tool_feedback(payload)
        if len(art_calls) == 1:
            assert not feedback
            reply = call_response(
                ("visual", "investigate_art", {"query": {"path": "visual"}}),
                ("model", "investigate_art", {"query": {"path": "model"}}),
                (
                    "script",
                    "verso_read_content",
                    {"episode_id": episode["id"], "version_id": script["id"]},
                ),
            )
        elif len(art_calls) == 2:
            assert [item["status"] for item in feedback] == ["SUCCEEDED"] * 3
            draft = draft_from_feedback(payload, bible=True)
            if case in {"protected_change", "explicit_style"}:
                draft["proposal"]["options"][0]["designs"][0]["fields"]["art_style"] = "水墨"
            elif case == "safe_alternative":
                draft["proposal"]["preferred_option_id"] = draft["proposal"]["options"][1][
                    "option_id"
                ]
            elif case == "unresolved_question":
                draft["proposal"]["questions"] = [
                    {"question_id": str(uuid4()), "question": "需要补充哪一份视觉参考？"}
                ]
            reply = call_response(("compare", "compare_art_options", {"draft": draft}))
        elif case == "model_complete":
            assert len(art_calls) == 3 and feedback[-1]["status"] == "SUCCEEDED"
            reply = final(
                result={
                    "draft": draft,
                    "comparison_sha256": feedback[-1]["result"]["comparison"]["comparison_sha256"],
                }
            )
        else:
            assert 3 <= len(art_calls) <= 6 and case in {
                "protected_change",
                "explicit_style",
                "unresolved_question",
            }
            if len(art_calls) > 3:
                correction = json.loads(payload["messages"][-1]["content"])["data"][
                    "art_correction"
                ]
                assert correction["attempt"] == len(art_calls) - 3
                assert correction["limit"] == 3
                assert correction["previous_request"]["question"] == "是否补充下一份参考？"
                assert not any(
                    "human_decision" in message["content"]
                    for message in payload["messages"]
                    if message["role"] == "user"
                )
            reply = final("HUMAN_REVIEW")
        return httpx.Response(200, json=reply)

    model_service(art_model)
    execute_run(factory, settings, child_id, art_revision)
    has_receipt = case in {"unchanged", "model_complete", "safe_alternative", "stale"}
    with factory() as db:
        child = db.get(WorkflowRun, child_id)
        loop = db.scalars(select(AgentLoop).where(AgentLoop.run_id == child_id)).one()
        compared = db.scalars(
            select(AgentLoopAction).where(
                AgentLoopAction.loop_id == loop.id,
                AgentLoopAction.kind == "TOOL",
                AgentLoopAction.request_json["tool_name"].as_string() == "compare_art_options",
            )
        ).one()
        if case == "unresolved_question":
            assert compared.result_json["error"]["code"] == "ART_CLARIFICATION_REQUIRED"
        else:
            assert compared.result_json["status"] == "SUCCEEDED"
            comparison = compared.result_json["result"]["comparison"]
            selected, alternative = comparison["options"]
            assert alternative["changes"]
            if case == "explicit_style":
                assert [change["before"] for change in selected["changes"]] == ["油画"]
            elif case == "protected_change":
                assert [change["protection"] for change in selected["changes"]] == ["LOCKED"]
            else:
                assert selected["changes"] == []
        if has_receipt:
            assert child.status == "SUCCEEDED", child.error_code
            assert loop.status == "COMPLETED"
        else:
            assert child.status == "FAILED", child.error_code
            assert child.error_code == "ART_RETRY_MISSING_EVIDENCE"
            assert loop.status == "STOPPED"
            assert loop.outcome_json["stop_code"] == child.error_code
            assert loop.outcome_json["question_id"] is None
            assert not db.scalar(
                select(AgentLoopQuestion.id).where(AgentLoopQuestion.loop_id == loop.id)
            )
        loop_id = loop.id

    current_baseline = baseline
    if case == "stale":
        changed = edit(client, project, baseline["version_no"], palette="蓝灰")
        assert changed.status_code == 201, changed.text
        current_baseline = changed.json()
    advance_pending(factory, settings)
    state = progress(client, episode)
    if case == "stale":
        if state["status"] == "RUNNING":
            execute_run(factory, settings, root, state["revision"])
            advance_pending(factory, settings)
            state = progress(client, episode)
        assert state["status"] == "FAILED", state
        with factory() as db:
            assert db.get(WorkflowRun, root).error_code == "ART_REUSE_STALE"
    elif has_receipt:
        assert state["phase"] == "STORYBOARD" and state["art_outcome"] == "REUSED", state
        execute_run(factory, settings, child_id, art_revision)
        advance_pending(factory, settings)
        assert progress(client, episode)["revision"] == state["revision"]
        execute_run(factory, settings, root, state["revision"])
        execute_run(factory, settings, root, state["revision"])
        advance_pending(factory, settings)
        assert progress(client, episode)["art_outcome"] == "REUSED"
    else:
        assert state["status"] == "FAILED" and state["stopped_phase"] == "ART", state
        assert state["issue"]["code"] == "ART_RETRY_MISSING_EVIDENCE"
        assert "是否补充下一份参考" not in json.dumps(state, ensure_ascii=False)
        assert state.get("art_outcome") is None

    expected_calls = 3 if case == "model_complete" else 2
    assert len(art_calls) == (expected_calls if has_receipt else 6)
    with factory() as db:
        deliveries = db.scalars(
            select(AgentLoopAction).where(
                AgentLoopAction.loop_id == loop_id, AgentLoopAction.action_key == DELIVERY_KEY
            )
        ).all()
        children = db.scalars(
            select(WorkflowRun)
            .join(AgentRunLimit, AgentRunLimit.run_id == WorkflowRun.id)
            .where(AgentRunLimit.parent_run_id == root, WorkflowRun.id != child_id)
        ).all()
        if has_receipt:
            (reused,) = deliveries
            assert reused.kind == "ART_DESIGN_REUSE"
            assert reused.result_json["receipt_id"] == str(reused.id)
            assert reused.result_json["root_run_id"] == str(root)
            assert reused.result_json["run_id"] == str(child_id)
            assert reused.result_json["loop_id"] == str(loop_id)
            assert reused.result_json["script_version_id"] == script["id"]
            assert reused.result_json["visual_bible_version_id"] == baseline["id"]
            assert reused.result_json["option_id"] == selected["option_id"]
            assert reused.result_json["comparison_sha256"] == comparison["comparison_sha256"]
        else:
            assert not deliveries
        if has_receipt and case != "stale":
            (director,) = children
            assert director.status == "QUEUED"
            assert director.input_json["script_version_id"] == script["id"]
        else:
            assert not children
        assert (
            db.scalar(select(HumanReviewRequest.id).where(HumanReviewRequest.run_id == child_id))
            is None
        )
        assert db.scalar(select(ArtProposalVersion.id).limit(1)) is None
        assert db.scalar(select(ArtApprovedVersion.id).limit(1)) is None
    assert client.get(visual_bible_path(project)).json() == current_baseline


def test_task_cleanup_stops_active_short_drama(client, configured_episode):
    episode = configured_episode
    reference_set(client, episode, name="已完成设计的其他角色")
    content = legacy_script()
    content["scenes"][0]["dialogue"] = []
    script = save_script(client, episode, content=content)
    queued = create_short_drama(client, episode, script)
    assert queued.status_code == 202, queued.text
    path = f"/api/v1/episodes/{episode['id']}/task-cleanup"
    preview = client.get(path).json()
    assert preview["runs"] >= 1
    result = client.post(path, json={"token": preview["token"], "cancel_pending": True})
    assert result.status_code == 200, result.text
    assert progress(client, episode)["status"] == "CANCELLED"
    assert client.get(path).json()["runs"] == 0


@pytest.mark.parametrize("balance_phase", [None, "PLANNING", "ART", "INVALID_PLAN"])
def test_scheduler_checks_art_and_storyboard_then_cancels_original_child(
    client, configured_episode, settings, model_service, monkeypatch, balance_phase
):
    episode = configured_episode
    reference_set(client, episode, name="已完成设计的其他角色")
    content = legacy_script()
    content["scenes"][0]["dialogue"] = []
    script = save_script(client, episode, content=content)
    settings.model_gateway_policy = GatewayPolicy()
    settings.llm_response_format = "json_schema"
    queued = create_short_drama(client, episode, script)
    assert queued.status_code == 202, queued.text
    root = UUID(queued.json()["run_id"])
    project = UUID(episode["project_id"])
    factory = client.app.state.session_factory

    def revision():
        with factory() as db:
            return db.get(WorkflowRun, root).revision

    initial = revision()
    with factory.begin() as db:
        events = [event for event in pending_workflow_events(db) if event.run_id == root]
        assert len(events) == 1 and events[0].revision == initial
        events[0].published_at = utcnow()
    with factory.begin() as db:
        assert all(event.run_id != root for event in pending_workflow_events(db))
        command = db.get(WorkflowRun, root)
        assert command.status == "RUNNING"
        event = db.scalar(select(OutboxEvent).where(OutboxEvent.run_id == root))
        event.published_at = utcnow() - timedelta(seconds=40)
    with factory.begin() as db:
        assert any(event.run_id == root for event in pending_workflow_events(db))

    def verify_balance_failure(workflow_id, workflow_revision):
        balance_requests = []

        def insufficient_balance(request):
            balance_requests.append(request.content)
            return httpx.Response(402, json={"error": {"code": "insufficient_balance"}})

        model_service(insufficient_balance)
        execute_run(factory, settings, workflow_id, workflow_revision)
        advance_pending(factory, settings)
        failed = progress(client, episode)
        assert failed["status"] == failed["phase"] == "FAILED"
        assert failed["stopped_phase"] == balance_phase
        assert failed["error_code"] == "ACCOUNT_BALANCE_INSUFFICIENT"
        assert failed["issue"]["code"] == "ACCOUNT_BALANCE_INSUFFICIENT"
        assert failed["issue"]["phase"] == balance_phase
        assert "can_retry_balance" not in failed
        execute_run(factory, settings, workflow_id, workflow_revision)
        advance_pending(factory, settings)
        assert progress(client, episode) == failed
        assert len(balance_requests) == 1
        with factory.begin() as db:
            assert all(
                event.run_id not in {root, workflow_id} for event in pending_workflow_events(db)
            )
            call = db.scalars(
                select(GatewayCall).where(GatewayCall.workflow_id == workflow_id)
            ).one()
            billing = latest_receipt(db, call.id)
            assert billing.status == "NOT_ACCEPTED" and billing.actual_cost == 0
            assert billing.error_code == "PROVIDER_INSUFFICIENT_BALANCE"
        removed = client.post(
            f"/api/v1/runs/{root}/short-drama/retry",
            headers={"Idempotency-Key": uuid4().hex},
            json={"expected_revision": failed["revision"]},
        )
        assert removed.status_code == 404
        assert create_short_drama(client, episode, script).status_code == 202

    if balance_phase == "PLANNING":
        verify_balance_failure(root, initial)
        return

    sent = []

    def plan_model(request):
        payload = json.loads(request.content)
        sent.append(payload)
        assert len(sent) == 1
        assert not tool_feedback(payload)
        return httpx.Response(
            200,
            json=call_response(
                ("overview", "investigate_project", {"query": {"path": "overview"}}),
                ("reviews", "investigate_project", {"query": {"path": "reviews"}}),
                ("status", "verso_read_production_status", {"run_id": str(root)}),
            ),
        )

    model_service(plan_model)
    execute_run(factory, settings, root, initial)
    with factory.begin() as db:
        assert all(event.run_id != root for event in pending_workflow_events(db))
    execute_run(factory, settings, root, initial)
    assert len(sent) == 1
    advance_pending(factory, settings)
    state = progress(client, episode)
    assert state["phase"] == "ART", state
    with factory() as db:
        loop = db.scalars(select(AgentLoop).where(AgentLoop.run_id == root)).one()
        assert loop.status == "COMPLETED"
        assert loop.outcome_json["model_turns"] == 1
        actions = list(
            db.scalars(select(AgentLoopAction).where(AgentLoopAction.loop_id == loop.id))
        )
        (model_action,) = (action for action in actions if action.kind == "MODEL")
        assert model_action.result_json["status"] == "SUCCEEDED"
        message = model_action.result_json["message"]
        assert message["stopReason"] == "toolUse"
        assert len([p for p in message["content"] if p["type"] == "toolCall"]) == 3
        tool_actions = {action.action_key: action for action in actions if action.kind == "TOOL"}
        assert len(tool_actions) == 3
        frozen = find_binding(db, project, "WORKFLOW", root)
        assert frozen is not None
        prompt = next(
            entry for entry in frozen.snapshot_json["components"] if entry["kind"] == "PROMPT"
        )
        assert prompt["version"] == loop.seed_json["result_schema_version"]
        assert prompt["digest"] == digest({"instruction": loop.seed_json["system_instruction"]})
        binding = find_binding(db, project, "PRODUCER_PLAN", loop.id)
        assert binding is not None
        plan = binding.snapshot_json["plan"]
        assert plan["goal_sha256"] == db.get(WorkflowRun, root).input_json["goal_sha256"]
        expected_evidence = {}
        for call in (part for part in message["content"] if part["type"] == "toolCall"):
            key = "loop-" + digest([loop.seed_json["operation_key"], call["id"]])
            action = tool_actions[key]
            invocation = db.scalars(
                select(AgentToolInvocation).where(
                    AgentToolInvocation.run_id == root, AgentToolInvocation.idempotency_key == key
                )
            ).one()
            assert invocation.status == "SUCCEEDED"
            assert invocation.tool_name == call["name"]
            assert invocation.feedback_json == action.result_json
            if invocation.tool_name == "investigate_project":
                result = invocation.feedback_json["result"]
                assert result["episode_id"] == episode["id"]
                expected_evidence[key] = result["evidence_sha256"]
        assert set(expected_evidence) == {
            "loop-" + digest([loop.seed_json["operation_key"], call_id])
            for call_id in ("overview", "reviews")
        }
        assert len(plan["evidence"]) == 2
        assert {
            item["tool_call_key"]: item["evidence_sha256"] for item in plan["evidence"]
        } == expected_evidence
        art, director = plan["tasks"]
        assert art["depends_on"] == [] and director["depends_on"] == [art["task_key"]]
        assert art["task"]["kind"] == "art_director"
        assert art["task"]["script_version_id"] == script["id"]
        assert art["task"]["task"]["target_asset_ids"] == []
        assert art["task"]["task"]["minimum_reference_images"] == 0
        assert art["task"]["concept_plan"] is None
        assert director["task"] == {
            "kind": "director",
            "script_version_id": script["id"],
            "director_revision_rounds": 3,
            "art_collaboration": False,
        }
    delegated = revision()
    advance_pending(factory, settings)
    assert revision() == delegated
    execute_run(factory, settings, root, delegated)
    with factory.begin() as db:
        child_id = db.scalar(
            select(AgentRunLimit.run_id).where(AgentRunLimit.parent_run_id == root)
        )
        assert child_id is not None and db.get(WorkflowRun, child_id).status == "QUEUED"
        usage = action_usage(db, root)
        receipts = [
            latest_receipt(db, action.gateway_call_id)
            for action in usage["actions"]
            if action.kind == "MODEL"
        ]
        (accepted,) = receipts
        assert accepted.status == "SUCCEEDED"
        assert accepted.call_id == model_action.gateway_call_id
        assert accepted.usage_json["input_tokens"] == 13
        assert accepted.usage_json["output_tokens"] == 4
    denied = client.post(f"/api/v1/runs/{child_id}/cancel")
    assert denied.status_code == 409, denied.text

    with factory() as db:
        art_revision = db.get(WorkflowRun, child_id).revision
    if balance_phase == "ART":
        verify_balance_failure(child_id, art_revision)
        return

    art_calls = []

    def art_model(request):
        payload = json.loads(request.content)
        art_calls.append(payload)
        feedback = tool_feedback(payload)
        if not feedback:
            prompt = next(
                item["content"] for item in payload["messages"] if item["role"] == "system"
            )
            assert "首轮在同一批读取 visual、model 和冻结的剧本" in prompt.replace("\n", "")
            assert "复用项目已有设计" in prompt
            assert "无需查找候选图片" in prompt
            reply = call_response(
                ("visual", "investigate_art", {"query": {"path": "visual"}}),
                ("model", "investigate_art", {"query": {"path": "model"}}),
                (
                    "script",
                    "verso_read_content",
                    {"episode_id": episode["id"], "version_id": script["id"]},
                ),
            )
        elif len(art_calls) == 2:
            assert [item["status"] for item in feedback] == ["SUCCEEDED"] * 3
            draft = draft_from_feedback(payload)
            assert draft["proposal"]["references"] == []
            reply = call_response(("compare", "compare_art_options", {"draft": draft}))
        else:
            reply = final()
            reply["choices"][0]["message"]["content"] = '{"decision":"COMPLETE",'
        return httpx.Response(200, json=reply)

    model_service(art_model)
    execute_run(factory, settings, child_id, art_revision)
    assert len(art_calls) == 2
    with factory() as db:
        child = db.get(WorkflowRun, child_id)
        assert child.status == "WAITING_REVIEW", child.error_code
        art_loop = db.scalars(select(AgentLoop).where(AgentLoop.run_id == child_id)).one()
        assert art_loop.status == "COMPLETED"
        assert art_loop.outcome_json["model_turns"] == len(art_calls)
        actions = list(
            db.scalars(select(AgentLoopAction).where(AgentLoopAction.loop_id == art_loop.id))
        )
        (delivery,) = (action for action in actions if action.action_key == DELIVERY_KEY)
        assert delivery.kind == DELIVERY_KIND
        model_actions = [action for action in actions if action.kind == "MODEL"]
        assert len(model_actions) == len(art_calls)
        assert all(
            action.result_json["status"] == "SUCCEEDED"
            and action.result_json["message"]["stopReason"] == "toolUse"
            and any(p["type"] == "toolCall" for p in action.result_json["message"]["content"])
            and latest_receipt(db, action.gateway_call_id).status == "SUCCEEDED"
            for action in model_actions
        )
        (compared,) = (
            action
            for action in actions
            if action.kind == "TOOL" and action.request_json["tool_name"] == "compare_art_options"
        )
        assert compared.result_json["status"] == "SUCCEEDED"
        comparison_result = compared.result_json["result"]
        art_result = art_loop.outcome_json["result"]
        assert digest(art_result["draft"]) == comparison_result["draft_sha256"]
        assert (
            art_result["comparison_sha256"] == comparison_result["comparison"]["comparison_sha256"]
        )
        assert any(
            source["resource_type"] == "SCRIPT" and source["resource_id"] == script["id"]
            for source in art_result["draft"]["proposal"]["sources"]
        )
        review = db.scalar(select(HumanReviewRequest).where(HumanReviewRequest.run_id == child_id))
        assert review is not None
        review_id = review.id
    manual_queue = client.get(f"/api/v1/projects/{project}/human-reviews").json()
    assert str(review_id) not in [review["id"] for review in manual_queue]
    read = client.get(f"/api/v1/human-reviews/{review_id}").json()
    assert read["automatic_production_id"] == str(root)
    assert read["blocking_code"] == "SHORT_DRAMA_AUTOMATIC"
    advance_pending(factory, settings)
    with factory() as db:
        child = db.get(WorkflowRun, child_id)
        assert child.status == "QUEUED", progress(client, episode)
        assert child.resume_json["authority"] == "SHORT_DRAMA"
        assert (
            db.scalar(
                select(HumanReviewDecision.id).where(HumanReviewDecision.request_id == review_id)
            )
            is None
        )
        art_revision = child.revision
    execute_run(factory, settings, child_id, art_revision)
    with factory() as db:
        art = db.get(WorkflowRun, child_id)
        assert art.status == "SUCCEEDED", art.error_code
    advance_pending(factory, settings)
    state = progress(client, episode)
    assert state["phase"] == "STORYBOARD", state
    delegated = revision()
    execute_run(factory, settings, root, delegated)
    with factory() as db:
        director_id = db.scalar(
            select(AgentRunLimit.run_id).where(
                AgentRunLimit.parent_run_id == root, AgentRunLimit.run_id != child_id
            )
        )
        assert director_id is not None and db.get(WorkflowRun, director_id).status == "QUEUED"
        director_revision = db.get(WorkflowRun, director_id).revision
        from app.application.short_drama_director import director_model_input
        from app.domain.versions import SHORT_DRAMA_ART

        direction = find_binding(db, project, SHORT_DRAMA_ART, root).snapshot_json
        assert "黑发" in direction["designs"][0]["details"]
        _, messages = director_model_input(db, db.get(WorkflowRun, director_id), "", {})
        assert "黑发" in messages[-1].data["art_direction"]
        assert "已完成设计的其他角色" not in messages[-1].data["art_direction"]
    if balance_phase == "INVALID_PLAN":
        decisions = []

        def invalid_plan(request):
            decisions.append(json.loads(request.content))
            return httpx.Response(200, json=final(result=None))

        model_service(invalid_plan)
        execute_run(factory, settings, director_id, director_revision)
        advance_pending(factory, settings)
        failed = progress(client, episode)
        assert failed["status"] == "FAILED" and failed["stopped_phase"] == "STORYBOARD"
        assert failed["error_code"] == failed["issue"]["code"] == "GATEWAY_INVALID_RESPONSE"
        assert failed["issue"]["task"] == {"id": str(director_id), "family": "WORKFLOW"}
        assert failed["issue"]["detail"] == (
            "分镜规划：模型的完成状态与提交的计划或待确认问题不一致。"
        )
        assert "value_error" not in json.dumps(failed)
        assert "staging" in decisions[0]["messages"][0]["content"]
        assert "visual_description" not in decisions[0]["messages"][0]["content"]
        assert len(decisions) == 3
        execute_run(factory, settings, director_id, director_revision)
        advance_pending(factory, settings)
        assert progress(client, episode) == failed and len(decisions) == 3
        with factory.begin() as db:
            run = db.get(WorkflowRun, root)
            saved = {
                "phase": "STORYBOARD",
                "code": "PROVIDER_FAILED",
                "service_kind": "TEXT",
                "service_owner": run.input_json["created_by"],
            }
            set_progress(db, run, "FAILED", stopped_phase="STORYBOARD", **{DETAIL: saved})
        restored = progress(client, episode)["issue"]
        assert restored["task"] == failed["issue"]["task"]
        assert restored["detail"] == failed["issue"]["detail"]
        assert restored["code"] == failed["error_code"]
        fresh = create_short_drama(client, episode, script)
        assert fresh.status_code == 202 and fresh.json()["run_id"] != str(root)
        with factory() as db:
            assert db.get(WorkflowRun, root).status == "FAILED"
        return
    _, director_errors, plan_errors = install_revision(model_service, monkeypatch, settings)
    execute_run(factory, settings, director_id, director_revision)
    with factory() as db:
        director = db.get(WorkflowRun, director_id)
        assert director.status == "WAITING_REVIEW", (
            director.error_code,
            director_errors,
            plan_errors,
        )
        board_id = director.pending_review["version_id"]
    advance_pending(factory, settings)
    with factory() as db:
        director = db.get(WorkflowRun, director_id)
        assert director.status == "QUEUED", progress(client, episode)
        assert director.resume_json["authority"] == "SHORT_DRAMA"
        assert db.get(Storyboard, UUID(board_id)).status == "APPROVED"
    assert progress(client, episode)["storyboard_id"] == board_id
    stopped = client.post(
        f"/api/v1/runs/{root}/producer/commands",
        headers={"Idempotency-Key": uuid4().hex},
        json={"action": "CANCEL", "expected_revision": delegated},
    )
    assert stopped.status_code == 202, stopped.text
    assert progress(client, episode)["status"] == "CANCELLED"
    with factory() as db:
        child = db.get(WorkflowRun, director_id)
        assert child.status == child.agent_state_json["status"] == "CANCELLED"
    assert create_short_drama(client, episode, script).status_code == 202


def staged_picture(client, episode, timeline_case):
    request = TimelineCreate.model_validate(timeline_case[0])
    factory = client.app.state.session_factory
    project_id = UUID(episode["project_id"])
    root, _ = authorized_run(client, episode, request.storyboard_id, generated_rights=True)
    plan = DeliveryPlan(
        storyboard_id=request.storyboard_id,
        shots=tuple(request.selected_shots),
        voice_asset_versions={},
        sound_clips=(),
        shot_durations={},
    )
    with factory.begin() as db:
        stage_delivery(db, db.get(WorkflowRun, root), project_id, plan)
    return project_id, root


def test_postgres_delivery_skips_project_held_by_cleanup(client, episode, settings, timeline_case):
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL row locks required")
    project_id, root = staged_picture(client, episode, timeline_case)
    factory = client.app.state.session_factory
    with ThreadPoolExecutor(max_workers=1) as pool, factory.begin() as cleanup:
        cleanup.get(Project, project_id, with_for_update=True)
        pool.submit(advance_pending, factory, settings).result(timeout=10)
        run = cleanup.get(WorkflowRun, root, with_for_update={"nowait": True})
        assert run.status == "RUNNING"
        assert cleanup.scalar(select(RenderJob)) is None
    assert progress(client, episode)["phase"] == "RENDERING"


def test_slow_delivery_allows_scheduler_heartbeat_and_cleanup(
    client, episode, settings, timeline_case, monkeypatch
):
    project_id, _ = staged_picture(client, episode, timeline_case)
    factory = client.app.state.session_factory
    entered, release = Event(), Event()
    verify = SourceObject.verify

    def slow_verify(source, configuration):
        entered.set()
        assert release.wait(20)
        verify(source, configuration)

    monkeypatch.setattr(SourceObject, "verify", slow_verify)
    monkeypatch.setattr(worker_tasks, "get_settings", lambda: settings)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(worker_tasks.advance_short_drama.run)
        try:
            assert entered.wait(10)
            worker_tasks.dispatch_outbox.run()
            with factory() as db:
                assert queue_overview(db, project_id)["scheduler_stale"] is False
            assert progress(client, episode)["phase"] == "RENDERING"
            path = f"/api/v1/episodes/{episode['id']}/task-cleanup"
            preview = client.get(path).json()
            response = client.post(path, json={"token": preview["token"], "cancel_pending": True})
            assert response.status_code == 200, response.text
        finally:
            release.set()
        task.result(timeout=10)
    advance_pending(factory, settings)
    assert progress(client, episode)["status"] == "CANCELLED"
    with factory() as db:
        assert db.scalar(select(RenderJob)) is None


@pytest.mark.parametrize("clear_before_delivery", [False, True])
def test_scheduler_delivers_only_after_exact_formal_render(
    client, episode, settings, timeline_case, clear_before_delivery
):
    body, _ = timeline_case
    request = TimelineCreate.model_validate(body)
    factory = client.app.state.session_factory
    with factory.begin() as db:
        script = {"id": str(db.get(Storyboard, request.storyboard_id).script_version_id)}
        db.get(Project, UUID(episode["project_id"])).output_profile = {
            "width": 256,
            "height": 256,
            "fps": 24,
        }
    voices = approve_recordings(client, episode, script)
    root, _ = authorized_run(client, episode, request.storyboard_id, generated_rights=True)
    bind_delivery_visuals(client, root, request.selected_shots)
    with factory.begin() as db:
        run = db.get(WorkflowRun, root)
        render = queue_short_drama_delivery(
            db,
            settings,
            run,
            request.storyboard_id,
            request.selected_shots,
            voice_asset_versions=voices,
        )
        set_progress(db, run, "RENDERING", storyboard_id=str(request.storyboard_id))
    advance_pending(factory, settings)
    assert progress(client, episode)["phase"] == "RENDERING"
    assert "delivery_id" not in progress(client, episode)
    assert execute_render(factory, settings, render.id) == "SUCCEEDED"
    if clear_before_delivery:
        current = client.get(f"/api/v1/runs/{root}").json()
        rejected = client.post(
            f"/api/v1/runs/{root}/producer/commands",
            headers={"Idempotency-Key": uuid4().hex},
            json={"action": "CANCEL", "expected_revision": current["revision"]},
        )
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["error"]["code"] == "SHORT_DRAMA_ALREADY_RENDERED"
        path = f"/api/v1/episodes/{episode['id']}/task-cleanup"
        preview = client.get(path).json()
        response = client.post(path, json={"token": preview["token"], "cancel_pending": True})
        assert response.status_code == 200, response.text
        advance_pending(factory, settings)
        assert progress(client, episode)["status"] == "CANCELLED"
        with factory() as db:
            artifact = db.scalar(select(RenderArtifact).where(RenderArtifact.job_id == render.id))
            assert artifact is not None and artifact.manifest_id == render.manifest_id
        return
    advance_pending(factory, settings)
    result = progress(client, episode)
    assert (result["status"], result["phase"], result["render_progress"]) == (
        "SUCCEEDED",
        "DELIVERED",
        100,
    )
    with factory() as db:
        delivery = db.get(RenderArtifact, UUID(result["delivery_id"]))
        assert delivery.job_id == render.id and delivery.manifest_id == render.manifest_id
    advance_pending(factory, settings)
    assert progress(client, episode) == result


def test_approve_board_invalidates_prior_storyboard_media_instead_of_blocking(
    client, episode, settings, timeline_case
):
    from app.application.content_dependencies import content_approval_impact, register_content
    from app.application.short_drama_reviews import approve_board
    from app.persistence.models import AssetDependency, AssetVersion, Shot

    body, _ = timeline_case
    request = TimelineCreate.model_validate(body)
    factory = client.app.state.session_factory
    root, _ = authorized_run(client, episode, request.storyboard_id, generated_rights=True)
    first_media_id = request.selected_shots[0].asset_version_id
    with factory.begin() as db:
        prior = db.get(Storyboard, request.storyboard_id)
        assert prior is not None
        prior_registry = register_content(db, prior, "owner")
        db.add(
            AssetDependency(
                source_asset_version_id=prior_registry.id,
                target_asset_version_id=first_media_id,
                dependency_type="STORYBOARD_VERSION",
            )
        )
        child = WorkflowRun(
            episode_id=UUID(episode["id"]),
            workflow_type="director",
            status="WAITING_REVIEW",
            trace_id=uuid4().hex,
            idempotency_key=uuid4().hex,
            request_fingerprint=uuid4().hex,
            input_json={"script_version_id": str(prior.script_version_id)},
            pending_review={"resource_type": "storyboard", "version_id": ""},
        )
        db.add(child)
        db.flush()
        root_row = db.get(WorkflowRun, root)
        assert root_row is not None
        db.add(
            AgentRunLimit(
                run_id=child.id,
                project_id=UUID(episode["project_id"]),
                root_run_id=root,
                parent_run_id=root,
                actor_id=root_row.input_json["created_by"],
                input_sha256=digest(child.input_json),
                depth=1,
                deadline_at=utcnow() + timedelta(minutes=10),
            )
        )
        prior_shots = list(
            db.scalars(select(Shot).where(Shot.storyboard_id == prior.id).order_by(Shot.shot_no))
        )
        updated_content = json.loads(json.dumps(prior.content_json))
        updated_content["shots"][0]["visual_description"] = "重新编排后的首帧画面"
        board = Storyboard(
            episode_id=prior.episode_id,
            script_version_id=prior.script_version_id,
            run_id=child.id,
            version_no=prior.version_no + 1,
            status="READY_FOR_REVIEW",
            content_json=updated_content,
        )
        db.add(board)
        db.flush()
        child.pending_review = {"resource_type": "storyboard", "version_id": str(board.id)}
        for shot in prior_shots:
            db.add(
                Shot(
                    storyboard_id=board.id,
                    shot_no=shot.shot_no,
                    duration_ms=shot.duration_ms,
                    description=shot.description,
                    content_json=shot.content_json,
                    status="READY_FOR_REVIEW",
                )
            )
        db.flush()
        assert content_approval_impact(db, board)["affected"]
        root_row = db.get(WorkflowRun, root)
        assert root_row is not None
        assert approve_board(db, settings, root_row, child, UUID(episode["project_id"])) is True
        assert board.status == "APPROVED"
        assert all(
            shot.status == "APPROVED"
            for shot in db.scalars(select(Shot).where(Shot.storyboard_id == board.id))
        )
        dependent = db.get(AssetVersion, first_media_id)
        assert dependent is not None and dependent.stale is True
