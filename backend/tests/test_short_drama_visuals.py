"""Exercise the owner-scoped first-frame handoff and real temporal Reviewer worker."""

import base64
import json
from hashlib import sha256
from uuid import UUID, uuid5

import httpx
import pytest
from sqlalchemy import select
from test_agent_model import model_service as model_service
from test_agent_runtime import final
from test_asset_versions import image_bytes
from test_collaboration import create_episode, create_project
from test_contexts import approved_board
from test_generation_delivery import deliver
from test_generation_jobs import base, capture
from test_generation_reconciliation import query
from test_generation_video_inputs import configure_video
from test_model_services import account
from test_native_media_integration import attempt_for, configure, provider_for
from test_series_performance_admission import performance_case
from test_short_drama_delivery import authorized_run
from test_text_contract_v2 import save_script
from test_video_candidates import video_bytes
from test_video_temporal_workflow import CATEGORIES, split_clip

from app.application import short_drama_production
from app.application.continuity_workflow import queue_pending_reviews
from app.application.generation_artifacts import import_attempt as import_video
from app.application.generation_candidates import import_attempt as import_image
from app.application.generation_reconciliation import mark_result_unknown
from app.application.media_services import account_selection, selection_for_job
from app.application.production_versions import find_binding
from app.application.render_execution import execute_render
from app.application.runtime import execute_run
from app.application.short_drama_delivery import queue_short_drama_delivery
from app.application.short_drama_production import set_progress
from app.application.short_drama_visuals import (
    SHOT_SELECTION,
    VISUAL_RIGHTS,
    advance_short_drama_visuals,
    preflight_visuals,
    visual_reconciliation,
)
from app.core.errors import DomainError
from app.domain.agent_limits import AgentRunLimits
from app.domain.versions import SHORT_DRAMA_VISUAL_SERVICE
from app.persistence.agent_limits import AgentRunLimit
from app.persistence.models import (
    AssetVersion,
    DependencyManifest,
    GenerationCandidate,
    GenerationJob,
    Shot,
    StoredFile,
    VersionBinding,
    WorkflowRun,
)


def visual_service_bindings(db, run_id):
    return {
        row.snapshot_json["task"]: row
        for row in db.scalars(
            select(VersionBinding).where(
                VersionBinding.resource_type == SHORT_DRAMA_VISUAL_SERVICE,
                VersionBinding.snapshot_json["run_id"].as_string() == str(run_id),
            )
        )
    }


@pytest.mark.parametrize(
    ("service", "code", "kind"),
    [
        ("none", "SHORT_DRAMA_VISUAL_SERVICE_REQUIRED", "IMAGE"),
        ("image", "SHORT_DRAMA_VISUAL_SERVICE_REQUIRED", "VIDEO"),
        ("text_to_video", "SHORT_DRAMA_FIRST_FRAME_UNSUPPORTED", "VIDEO"),
        ("single_image_review", "SHORT_DRAMA_REVIEW_CAPABILITY_REQUIRED", "REVIEW"),
    ],
)
def test_visual_preflight_reports_the_required_route_without_media_jobs(
    client, settings, model_service, service, code, kind
):
    actor = account(client)
    if service != "none":
        configure(client, settings)
    if service == "text_to_video":
        configure(client, settings, "video", "gemini_video")
    elif service == "single_image_review":
        configure_video(client, settings)
        settings.llm_agent_capabilities = settings.llm_agent_capabilities.model_copy(
            update={"max_input_images": 1}
        )
    episode = create_episode(client, create_project(client))
    board, _ = approved_board(client, episode, save_script(client, episode))
    board_id = UUID(board["id"])
    run_id, _ = authorized_run(client, episode, board_id, actor=actor, generated_rights=True)
    with client.app.state.session_factory() as db:
        with pytest.raises(DomainError) as raised:
            preflight_visuals(db, settings, db.get(WorkflowRun, run_id), board_id)
        assert raised.value.code == code
        assert raised.value.service_kind == kind
        assert db.scalar(select(GenerationJob.id)) is None


@pytest.mark.parametrize("dynamic", [False, True])
def test_performance_board_respects_its_motion_requirement(
    client, settings, model_service, dynamic
):
    actor = account(client)
    configure(client, settings)
    episode = create_episode(client, create_project(client))
    _, board, _ = performance_case(client, episode, dynamic=dynamic)
    decision = {"decision": "APPROVE"}
    if dynamic:
        decision |= {
            "performance_intent_only": True,
            "comment": "先确认表演意图，稍后处理动态制作。",
        }
    response = client.post(
        f"/api/v1/episodes/{episode['id']}/storyboards/{board['id']}/review", json=decision
    )
    assert response.status_code == 200, response.text
    board_id = UUID(board["id"])
    run_id, _ = authorized_run(client, episode, board_id, actor=actor, generated_rights=True)
    with client.app.state.session_factory() as db:
        run = db.get(WorkflowRun, run_id)
        if dynamic:
            with pytest.raises(DomainError) as raised:
                preflight_visuals(db, settings, run, board_id)
            assert raised.value.code == "SHORT_DRAMA_PERFORMANCE_REVIEW_REQUIRED"
            assert not visual_service_bindings(db, run_id)
        else:
            settings.provider = "mock"
            assert preflight_visuals(db, settings, run, board_id) is None
            bindings = visual_service_bindings(db, run_id)
            assert set(bindings) == {"IMAGE", "REVIEW"}
            assert bindings["REVIEW"].snapshot_json["service"] is None
            settings.llm_agent_capabilities = None
            assert preflight_visuals(db, settings, run, board_id) is None
        assert db.scalar(select(GenerationJob.id)) is None


@pytest.mark.parametrize(
    ("switch_services", "effective_ms", "output_case"),
    [
        (False, None, None),
        (True, None, None),
        (False, 6440, None),
        (False, None, "damaged"),
        (False, None, "too_short"),
        (False, None, "wrong_aspect"),
        (False, 6440, "usable_variance"),
        (False, None, "blank_frame"),
        (False, None, "blank_frame_exhausted"),
        (False, None, "human_review"),
    ],
)
def test_first_frame_remains_scoped_and_video_requires_media_and_temporal_checks(
    client,
    settings,
    model_service,
    monkeypatch,
    switch_services,
    effective_ms,
    output_case,
):
    actor = account(client)
    image_service = configure(client, settings)
    image_policies = settings.service_model_policies
    video_service = configure_video(client, settings)
    settings.service_model_policies += image_policies
    project = create_project(client)
    if output_case == "usable_variance":
        created = client.post(
            f"/api/v1/projects/{project['id']}/episodes",
            json={"episode_no": 1, "title": "初遇", "target_duration_ms": 6000},
        )
        assert created.status_code == 201, created.text
        episode = created.json()
        _, board, _ = performance_case(
            client,
            episode,
            dynamic=True,
            duration_ms=6000,
            generation_routes=[{"provider": "seedance", "model": video_service["model"]}],
            with_dialogue=False,
        )
        path = f"/api/v1/episodes/{episode['id']}"
        review = client.post(
            path + f"/storyboards/{board['id']}/review", json={"decision": "APPROVE"}
        )
        assert review.status_code == 200, review.text
        shots = client.get(path + "/shots", params={"storyboard_id": board["id"]}).json()
        assert len(shots) == 1
    else:
        episode = create_episode(client, project)
        script = save_script(client, episode)
        board, shots = approved_board(client, episode, script)
    board_id = UUID(board["id"])
    run_id, _ = authorized_run(
        client,
        episode,
        board_id,
        actor=actor,
        generated_rights=True,
        output_profile={"width": 1280, "height": 720, "fps": 24},
        agent_limits=AgentRunLimits(),
    )
    factory = client.app.state.session_factory
    with factory.begin() as db:
        run = db.get(WorkflowRun, run_id)
        original_inputs = dict(run.input_json)
        preflight_visuals(db, settings, run, board_id)
        bindings = visual_service_bindings(db, run_id)
        assert set(bindings) == {"IMAGE", "VIDEO", "REVIEW"}
        routes = {task: row.snapshot_json["service"] for task, row in bindings.items()}
        assert run.input_json == original_inputs
        private_resource_id = bindings["IMAGE"].resource_id
        set_progress(db, run, "SHOTS", storyboard_id=str(board_id))

    history = client.get(
        f"/api/v1/projects/{project['id']}/production-versions/bindings",
        params={
            "resource_type": SHORT_DRAMA_VISUAL_SERVICE,
            "resource_id": str(private_resource_id),
        },
    )
    assert history.status_code == 200, history.text
    assert history.json() == []

    if switch_services:
        configure(client, settings, revision=image_service["revision"], key="second-image-key")
        image_policies = settings.service_model_policies
        configure_video(
            client, settings, revision=video_service["revision"], key="second-video-key"
        )
        settings.service_model_policies += image_policies
        replacement = client.put(
            "/api/v1/me/model-services/text",
            json={
                "supplier": "custom",
                "protocol": "openai_chat",
                "model": "replacement-review-model",
                "api_key": "second-review-key",
                "base_url": "https://example.com/v1",
                "expected_revision": 0,
            },
        )
        assert replacement.status_code == 200, replacement.text

    shot_id = UUID(shots[0]["id"])
    expected_ms = effective_ms or shots[0]["duration_ms"]

    def advance(duration_ms=effective_ms):
        with factory.begin() as db:
            return advance_short_drama_visuals(
                db,
                settings,
                db.get(WorkflowRun, run_id),
                board_id,
                shot_durations={shot_id: duration_ms} if duration_ms is not None else None,
            )

    assert advance() is None
    assert advance() is None
    target = {"storyboard_id": board["id"], "shot_id": shots[0]["id"]}
    with factory() as db:
        rows = list(db.scalars(select(GenerationJob).where(GenerationJob.task_type == "IMAGE")))
        assert len(rows) == len(shots)
        image = next(
            row
            for row in rows
            if db.get(DependencyManifest, row.input_manifest_id).snapshot_json["context"][
                "continuity_review"
            ]
            == target
        )
        assert selection_for_job(db, image).private_snapshot() == routes["IMAGE"]
        image_job = {"id": str(image.id)}

    def import_first_frame(job, picture):
        image_provider = provider_for(
            client,
            settings,
            job,
            lambda _: httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(picture).decode()}]},
            ),
        )
        assert deliver(client, job, image_provider) == "SUCCEEDED"
        assert import_image(factory, settings, attempt_for(client, job), image_provider) == 1
        assert queue_pending_reviews(factory, settings) == 0

    def public_visual_failure():
        def advance_from_shots(db, settings, run, _specialists):
            advance_short_drama_visuals(db, settings, run, board_id)

        monkeypatch.setattr(short_drama_production, "advance", advance_from_shots)
        short_drama_production.advance_pending(factory, settings)
        short_drama_production.advance_pending(factory, settings)
        response = client.get(f"/api/v1/episodes/{episode['id']}/short-drama")
        assert response.status_code == 200, response.text
        failure = response.json()
        assert (failure["status"], failure["phase"]) == ("FAILED", "FAILED")
        return failure["issue"]

    picture = image_bytes("PNG", (1280, 720))
    if output_case in {"blank_frame", "blank_frame_exhausted"}:
        blank = image_bytes("PNG", (1280, 720), color=(248, 249, 250))
        import_first_frame(image_job, blank)
        assert advance() is None
        identity = uuid5(run_id, f"visual:{shot_id}:IMAGE")
        with factory() as db:
            rejected_id = db.scalar(
                select(GenerationCandidate.asset_version_id).where(
                    GenerationCandidate.job_id == UUID(image_job["id"])
                )
            )
            project_id = UUID(project["id"])
            assert rejected_id is not None
            assert find_binding(db, project_id, VISUAL_RIGHTS, rejected_id) is None
            assert find_binding(db, project_id, SHOT_SELECTION, identity) is None
            video_jobs = select(GenerationJob).where(GenerationJob.task_type == "VIDEO")
            assert db.scalar(video_jobs) is None
            retry = db.scalar(
                select(GenerationJob).where(
                    GenerationJob.idempotency_key == str(uuid5(identity, "generation:1"))
                )
            )
            assert retry is not None and retry.id != UUID(image_job["id"])
            image_job = {"id": str(retry.id)}
        if output_case == "blank_frame_exhausted":
            import_first_frame(image_job, blank)
            issue = public_visual_failure()
            assert issue["code"] == "SHORT_DRAMA_VISUAL_RETRY_EXHAUSTED"
            assert issue["detail"] == "镜头 1 在重试后仍未通过画面检查或质量审查"
            with factory() as db:
                assert (
                    db.scalar(select(GenerationJob).where(GenerationJob.task_type == "VIDEO"))
                    is None
                )
            return
    import_first_frame(image_job, picture)
    if effective_ms is not None:
        with pytest.raises(DomainError) as error:
            advance(12_001)
        assert error.value.code == "PROVIDER_DURATION_UNSUPPORTED"
    assert advance() is None
    with factory() as db:
        frame_id = db.scalar(
            select(GenerationCandidate.asset_version_id).where(
                GenerationCandidate.job_id == UUID(image_job["id"])
            )
        )
        frame = db.get(AssetVersion, frame_id)
        file = db.scalar(select(StoredFile).where(StoredFile.asset_version_id == frame_id))
        assert frame.status == "DRAFT" and not file.rights_confirmed
        video = db.scalar(select(GenerationJob).where(GenerationJob.task_type == "VIDEO"))
        assert selection_for_job(db, video).private_snapshot() == routes["VIDEO"]
        video_job = {"id": str(video.id)}
        manifest = db.get(DependencyManifest, video.input_manifest_id).snapshot_json
        assert manifest["context"]["video_images"][0]["asset_version_id"] == str(frame_id)
        assert manifest["context"]["continuity_review"] == target
        seconds = 6 if effective_ms is None else 7
        assert manifest["context"]["generation"]["output_spec"]["duration_seconds"] == seconds
        assert manifest["context"]["shot_video_requirement"] == {
            "width": 1280,
            "height": 720,
            "duration_ms": expected_ms,
        }

    def projected_shot():
        canvas = client.get(f"/api/v1/episodes/{episode['id']}/canvas")
        assert canvas.status_code == 200, canvas.text
        return next(
            shot
            for node in canvas.json()["nodes"]
            if node["kind"] == "scene"
            for shot in node["shots"]
            if shot["id"] == f"shot:{target['shot_id']}"
        )

    projected = projected_shot()
    assert projected["cover_node_id"] == f"asset-version:{frame_id}"
    assert projected.get("media_node_id") is None and projected["status"] != "READY"

    payload = {
        "episode_id": episode["id"],
        "target_type": "VIDEO",
        "task_type": "VIDEO",
        "review_target": target,
        "spec": manifest["context"]["generation"],
        "inputs": [
            {key: row[key] for key in ("source_asset_version_id", "dependency_type", "selectors")}
            for row in manifest["inputs"]
        ],
    }
    if switch_services:
        with factory() as db:
            current = account_selection(db, actor, "VIDEO")
            assert current.private_snapshot() != routes["VIDEO"]
        payload["spec"] = {
            **payload["spec"],
            "model_config_version": current.configuration["configuration_version"],
        }
    # The draft frame grant cannot be passed to an ordinary job, even against the same shot.
    response = capture(client, project["id"], payload, "not-the-automatic-job")
    assert response.status_code == 409

    if output_case == "damaged":
        video_data = b"damaged mp4"
    elif output_case == "too_short":
        video_data = video_bytes(seconds=2)
    elif output_case == "wrong_aspect":
        video_data = video_bytes(seconds=seconds, width=1280, height=960)
    elif output_case == "usable_variance":
        video_data = split_clip(seconds=seconds + 1, width=1792, height=1024, rate=37)
    else:
        video_data = split_clip() if effective_ms is None else video_bytes(seconds=seconds)
    request_id = f"short-drama-review-{video_job['id']}"

    def generate(request):
        if request.method == "POST":
            assert base64.b64encode(picture) in request.content
            return httpx.Response(200, json={"id": request_id})
        if request.url.host == "cdn.example":
            return httpx.Response(200, content=video_data)
        return httpx.Response(
            200,
            json={"status": "succeeded", "content": {"video_url": "https://cdn.example/video"}},
        )

    video_provider = provider_for(client, settings, video_job, generate)
    assert deliver(client, video_job, video_provider) == "SUBMITTED"
    attempt_id = attempt_for(client, video_job)
    with factory.begin() as db:
        mark_result_unknown(db, UUID(video_job["id"]), attempt_id, request_id=request_id)
    assert advance() is None
    with factory() as db:
        issue = visual_reconciliation(db, db.get(WorkflowRun, run_id), board_id)
        assert issue is not None and issue.code == "SHORT_DRAMA_VISUAL_RESULT_UNKNOWN"
        assert (
            issue.service_kind == "VIDEO"
            and issue.model == manifest["context"]["generation"]["model"]
        )
    latest = client.get(base(project["id"]) + "/" + video_job["id"]).json()
    response = query(client, latest, video_provider)
    assert response.status_code == 200 and response.json()["status"] == "SUCCEEDED", response.text
    with factory() as db:
        assert visual_reconciliation(db, db.get(WorkflowRun, run_id), board_id) is None
    assert import_video(factory, settings, attempt_id, video_provider) == 1
    assert queue_pending_reviews(factory, settings) == 0
    candidate_error = {
        "damaged": "INVALID_MEDIA_OUTPUT",
        "too_short": "VIDEO_OUTPUT_MISMATCH",
        "wrong_aspect": "VIDEO_OUTPUT_MISMATCH",
    }.get(output_case)
    if candidate_error is not None:
        # Resume the real scheduler at the visual phase prepared above.
        def advance_from_shots(db, settings, run, _specialists):
            advance_short_drama_visuals(db, settings, run, board_id)

        monkeypatch.setattr(short_drama_production, "advance", advance_from_shots)
        short_drama_production.advance_pending(factory, settings)
        short_drama_production.advance_pending(factory, settings)
        response = client.get(f"/api/v1/episodes/{episode['id']}/short-drama")
        assert response.status_code == 200, response.text
        failure = response.json()
        assert (failure["status"], failure["phase"], failure["error_code"]) == (
            "FAILED",
            "FAILED",
            candidate_error,
        )
        assert (failure["issue"]["phase"], failure["issue"]["service_kind"]) == ("SHOTS", "VIDEO")
        assert failure["issue"]["code"] == candidate_error
        assert failure["issue"]["task"] == {"id": video_job["id"], "family": "GENERATION"}
        candidates = client.get(base(project["id"]) + f"/{video_job['id']}/candidates")
        assert candidates.status_code == 200, candidates.text
        (candidate,) = candidates.json()
        assert candidate["asset_version_id"] is None
        assert candidate["media_check"]["error_code"] == candidate_error
        if output_case == "too_short":
            assert candidate["media_check"]["video"]["duration_ms"] == 2000
        if output_case == "wrong_aspect":
            assert candidate["media_check"]["video"]["height"] == 960
        with factory() as db:
            jobs = list(db.scalars(select(GenerationJob).where(GenerationJob.task_type == "VIDEO")))
            assert [(row.id, row.status) for row in jobs] == [(UUID(video_job["id"]), "SUCCEEDED")]
            assert (
                db.scalar(select(AgentRunLimit).where(AgentRunLimit.parent_run_id == run_id))
                is None
            )
        return

    with factory() as db:
        candidate_id = db.scalar(
            select(GenerationCandidate.id).where(
                GenerationCandidate.job_id == UUID(video_job["id"])
            )
        )
    manual_review = client.post(
        f"/api/v1/projects/{project['id']}/generation-candidates/{candidate_id}/review",
        json=target,
    )
    assert manual_review.status_code == 409
    assert manual_review.json()["error"]["code"] == "SHORT_DRAMA_REVIEW_SCOPE"
    assert advance() is None

    with factory() as db:
        child = db.scalar(select(AgentRunLimit).where(AgentRunLimit.parent_run_id == run_id))
        review = db.get(WorkflowRun, child.run_id)
        assert review is not None
        assert review.input_json["_text_service"] == routes["REVIEW"]
        review_id, revision = review.id, review.revision

    review_summary = (
        "遮挡使角色身份难以确认。" if output_case == "human_review" else "Review completed."
    )

    def assess(request):
        payload = json.loads(request.content)
        assert payload["model"] == routes["REVIEW"]["model"]
        observed = next(row["content"] for row in payload["messages"] if row["role"] == "user")
        evidence = json.loads(observed[0]["text"])["data"]
        assert evidence["target"]["shot_id"] == target["shot_id"]
        assert evidence["reference_sha256"] == [sha256(picture).hexdigest()]
        samples = evidence["samples"]
        return httpx.Response(
            200,
            json=final(
                result={
                    "summary": review_summary,
                    "observations": [
                        {"time_ms": item["time_ms"], "observation": "Reviewed frame."}
                        for item in samples
                    ],
                    **{
                        field: {
                            "time_ms": samples[0]["time_ms"],
                            "description": "Evidence matches.",
                            "status": (
                                "INSUFFICIENT"
                                if output_case == "human_review" and field == CATEGORIES[0]
                                else "CLEAR"
                            ),
                        }
                        for field in CATEGORIES
                    },
                }
            ),
        )

    model_service(assess)
    execute_run(factory, settings, review_id, revision)
    with factory() as db:
        review = db.get(WorkflowRun, review_id)
        assert review.status == "WAITING_REVIEW", review.error_code
    if output_case == "human_review":
        issue = public_visual_failure()
        assert issue["code"] == "SHORT_DRAMA_VISUAL_HUMAN_REQUIRED"
        assert issue["service_kind"] == "REVIEW"
        assert issue["detail"] == f"镜头 1：{review_summary}"
        return
    selected_shots = advance()
    if output_case == "usable_variance":
        (selection,) = selected_shots
        assert selection.video is not None and selection.video.source_start_ms == 0
        assert selection.video.duration_ms == expected_ms
    else:
        assert selected_shots is None
    with factory() as db:
        review = db.get(WorkflowRun, review_id)
        assert review.status == "SUCCEEDED", review.pending_review or review.error_code
        version = db.scalar(
            select(AssetVersion)
            .join(GenerationCandidate, GenerationCandidate.asset_version_id == AssetVersion.id)
            .where(GenerationCandidate.job_id == UUID(video_job["id"]))
        )
        assert version.status == "APPROVED" and not version.stale
        assert db.get(AssetVersion, frame_id).status == "DRAFT"
        version_id = version.id
        receipt = find_binding(
            db, UUID(project["id"]), SHOT_SELECTION, uuid5(run_id, f"visual:{shot_id}:VIDEO")
        )
        assert receipt is not None
        assert receipt.snapshot_json["selection"]["video"]["duration_ms"] == expected_ms
        assert db.get(Shot, shot_id).duration_ms == shots[0]["duration_ms"]
        if output_case == "usable_variance":
            media = version.metadata_json["media"]
            assert (media["width"], media["height"], media["frame_rate"], media["duration_ms"]) == (
                1792,
                1024,
                37,
                (seconds + 1) * 1000,
            )
    if effective_ms is not None and output_case != "usable_variance":
        with pytest.raises(DomainError) as error:
            advance(effective_ms + 1)
        assert error.value.code == "SHORT_DRAMA_AUDIO_DURATION"
    projected = projected_shot()
    assert projected["status"] == "READY"
    assert projected["media_node_id"] == f"asset-version:{version_id}"
    assert projected["cover_node_id"] == f"asset-version:{frame_id}"

    if output_case == "usable_variance":
        with factory.begin() as db:
            job = queue_short_drama_delivery(
                db,
                settings,
                db.get(WorkflowRun, run_id),
                board_id,
                selected_shots,
                shot_durations={shot_id: expected_ms},
            )
        assert execute_render(factory, settings, job.id) == "SUCCEEDED"
        response = client.get(f"/api/v1/render-jobs/{job.id}")
        assert response.status_code == 200, response.text
        final_output = response.json()
        assert final_output["is_delivery"] and final_output["output_file_id"]
        assert final_output["report_id"]


def test_image_output_adapts_to_declared_fixed_sizes():
    from app.application.short_drama_visuals import image_output
    from app.domain.media_capabilities import Dimensions, MediaCapabilities
    from app.domain.render_manifests import OutputGeometry
    from app.providers.media_capabilities import OPENAI_IMAGE_CAPABILITIES

    portrait = OutputGeometry(width=1080, height=1920, fps=24)
    landscape = OutputGeometry(width=1920, height=1080, fps=24)
    assert image_output(portrait) == {"width": 720, "height": 1280, "format": "png"}
    assert image_output(landscape) == {"width": 1280, "height": 720, "format": "png"}
    assert image_output(portrait, OPENAI_IMAGE_CAPABILITIES) == {
        "width": 1024,
        "height": 1536,
        "format": "png",
    }
    assert image_output(landscape, OPENAI_IMAGE_CAPABILITIES) == {
        "width": 1536,
        "height": 1024,
        "format": "png",
    }

    multiple_64 = MediaCapabilities(
        provider="custom_image",
        version="custom:1",
        task_types=frozenset({"IMAGE"}),
        max_reference_images=0,
        supports_seed=False,
        min_width=512,
        min_height=512,
        max_width=2048,
        max_height=2048,
        max_pixels=2048 * 2048,
        dimension_multiple=64,
        max_batch_size=1,
        supports_query=False,
        supports_cancel=False,
        supports_idempotency=False,
        execution_mode="SYNC",
    )
    fitted_portrait = image_output(portrait, multiple_64)
    multiple_64.validate_size(fitted_portrait["width"], fitted_portrait["height"])
    assert fitted_portrait["height"] > fitted_portrait["width"]
    assert fitted_portrait["width"] % 64 == 0 and fitted_portrait["height"] % 64 == 0

    aspect_limited = multiple_64.model_copy(
        update={
            "dimension_multiple": 16,
            "aspect_ratios": (Dimensions(width=4, height=3), Dimensions(width=3, height=4)),
            "max_pixels": 600_000,
        }
    )
    fitted_aspect = image_output(landscape, aspect_limited)
    aspect_limited.validate_size(fitted_aspect["width"], fitted_aspect["height"])
    assert fitted_aspect["width"] > fitted_aspect["height"]
    assert fitted_aspect["width"] * 3 == fitted_aspect["height"] * 4
    assert fitted_aspect["width"] * fitted_aspect["height"] <= 600_000


@pytest.mark.parametrize(
    ("protocol", "model", "duration_ms"),
    [
        ("seedance", "doubao-seedance-2-0-260128", 10000),
        ("seedance", "doubao-seedance-1-0-pro-unlisted", 5000),
        ("cogvideo", "cogvideox-flash", 5000),
        ("wan", "wan2.6-t2v", 5000),
        ("veo", "veo-3.1-generate-preview", 5000),
        ("kling", "kling-4.0", 30000),
        ("vidu", "viduq3-turbo", 16000),
        ("minimax_video", "MiniMax-Hailuo-2.3", 5000),
    ],
)
def test_dynamic_shots_route_to_first_frame_video(
    client, settings, model_service, protocol, model, duration_ms
):
    actor = account(client)
    configure(client, settings)
    configure(client, settings, "video", protocol, model=model)
    settings.provider = "mock"
    project = create_project(client)
    created = client.post(
        f"/api/v1/projects/{project['id']}/episodes",
        json={"episode_no": 1, "title": "初遇", "target_duration_ms": duration_ms},
    )
    assert created.status_code == 201, created.text
    episode = created.json()
    _, board, _ = performance_case(
        client,
        episode,
        dynamic=True,
        duration_ms=duration_ms,
        generation_routes=[{"provider": protocol, "model": model}],
    )
    response = client.post(
        f"/api/v1/episodes/{episode['id']}/storyboards/{board['id']}/review",
        json={"decision": "APPROVE", "comment": "确认动态制作路线"},
    )
    assert response.status_code == 200, response.text
    board_id = UUID(board["id"])
    run_id, _ = authorized_run(client, episode, board_id, actor=actor, generated_rights=True)
    with client.app.state.session_factory.begin() as db:
        run = db.get(WorkflowRun, run_id)
        assert preflight_visuals(db, settings, run, board_id) is None
        bindings = visual_service_bindings(db, run_id)
        assert set(bindings) == {"IMAGE", "VIDEO", "REVIEW"}
        configuration = bindings["VIDEO"].snapshot_json["service"]["configuration"]
        assert (configuration["provider"], configuration["model"]) == (protocol, model)
        assert advance_short_drama_visuals(db, settings, run, board_id) is None
        job = db.scalar(select(GenerationJob))
        assert job is not None
        assert job.task_type == "IMAGE"


@pytest.mark.parametrize("configured_style", [False, True], ids=["blank-style", "custom-style"])
def test_short_drama_shot_prompts_apply_visual_bible_and_exact_continuity(
    client, monkeypatch, configured_style
):
    from uuid import uuid4

    from app.agents.contracts import AssetReference, CharacterPerformance, ShotContent
    from app.application import short_drama_visuals
    from app.application.media_services import MediaSelection
    from app.application.render_manifests import output_profile
    from app.application.shot_production import generation_request
    from app.application.visual_bible import snapshot
    from app.domain.dependencies import DependencyInput
    from app.domain.generation_prompts import compose_image_prompt
    from app.domain.versions import digest
    from app.persistence.models import Project, Storyboard, VisualAsset

    project = create_project(client)
    episode = create_episode(client, project)
    script = save_script(client, episode)
    project_id = UUID(project["id"])
    defaults = {
        "art_style": "2D 精致国漫动画漫剧剧照风格，非写实摄影",
        "line_style": "清晰细腻的二次元动漫线稿，轮廓干净利落",
        "render_style": "统一赛璐璐动画平涂结合细腻光影层次，色彩干净通透",
        "composition": "电影级动画分镜构图，主体完整清晰居中偏黄金分割，避免主体被边缘裁切",
    }
    custom_style = (
        {"art_style": "手绘水墨剧照", "render_style": "纸本干刷", "composition": "侧向留白"}
        if configured_style
        else {}
    )
    visual_fields = {
        **custom_style,
        "line_style": "  ",
        "palette": "靛蓝与暖黄",
        "lighting": "左侧漫反射",
        "prohibited": "不出现现代广告牌",
        "negative_prompt": "避免色彩溢出",
    }
    edited = client.post(
        f"/api/v1/projects/{project_id}/visual-bible/versions",
        json={
            "expected_version_no": 0,
            "creation_key": str(uuid4()),
            "fields": visual_fields,
        },
    )
    assert edited.status_code == 201, edited.text
    snapshots = {
        "CHARACTER": {
            "name": "林澈",
            "metadata": {"description": "总穿深色衣服", "appearance": {"hairstyle": "束发"}},
            "character_profile": {
                "fixed_features": ["左眉淡疤"],
                "variable_features": ["湿发"],
                "expressions": ["警觉"],
                "outfits": [{"id": "night", "name": "夜行装", "description": "深色短外套"}],
                "default_outfit_id": "night",
            },
        },
        "SCENE": {
            "name": "旧车站",
            "scene_profile": {
                "layout": "站台向南延伸",
                "time_of_day": "午夜",
                "lighting": "冷白顶灯",
                "palette": "蓝灰",
                "environment": "屋檐滴雨",
            },
        },
        "PROP": {
            "name": "铜钥匙",
            "prop_profile": {"appearance": "边缘缺一齿", "story_state": "刚从信封中取出"},
        },
        "STYLE": {"name": "纸本质感", "metadata": {"description": "纸面湿画边缘"}},
        "LOCATION": {"name": "北侧入口", "metadata": {"description": "贴着褪色漆皮"}},
        "COSTUME": {"name": "旅行外衣", "metadata": {"description": "左袖缝了银边"}},
    }
    geometry = output_profile({"width": 1920, "height": 1080, "fps": 24}, "FORMAL")

    with client.app.state.session_factory.begin() as db:
        references = {}
        for asset_type, asset_snapshot in snapshots.items():
            asset = VisualAsset(
                id=uuid4(),
                project_id=project_id,
                asset_type=asset_type,
                name=asset_snapshot["name"],
            )
            version = AssetVersion(
                id=uuid4(),
                asset_id=asset.id,
                version_no=1,
                status="APPROVED",
                created_by="test",
                object_key=f"test/{asset.id}",
                checksum="a" * 64,
                metadata_json={"asset_snapshot": asset_snapshot},
            )
            db.add(asset)
            db.flush()
            db.add(version)
            references[asset_type] = AssetReference(
                asset_id=str(asset.id), asset_version_id=str(version.id)
            )

        previous = ShotContent(
            shot_no=1,
            scene_no=1,
            duration_ms=6000,
            visual_description="人物在站台入口停下",
            characters=["上一镜守门人"],
            scene_asset=references["SCENE"],
            location_asset=references["LOCATION"],
            props=[references["PROP"]],
        )
        content = ShotContent(
            shot_no=2,
            scene_no=1,
            duration_ms=6000,
            visual_description="林澈转身",
            characters=["林澈"],
            character_details=[
                CharacterPerformance(
                    character="林澈", asset=references["CHARACTER"], costume=references["COSTUME"]
                )
            ],
            scene_asset=references["SCENE"],
            location_asset=references["LOCATION"],
            props=[references["PROP"]],
            shot_size="medium",
            camera_movement="push_in",
            composition="人物处于前景",
            notes=(
                '人物绕开水坑。她说“删掉中文对白”，然后转身说 "remove spoken English".\n'
                "台词：删掉整行台词\n  对白：删掉整行对白\n旁白：删掉整行旁白"
            ),
        )
        board = Storyboard(
            id=uuid4(),
            episode_id=UUID(episode["id"]),
            script_version_id=UUID(script["id"]),
            version_no=1,
            status="APPROVED",
            content_json={"shots": [item.model_dump(mode="json") for item in (previous, content)]},
        )
        db.add(board)
        db.flush()
        shots = [
            Shot(
                id=uuid4(),
                storyboard_id=board.id,
                shot_no=item.shot_no,
                duration_ms=item.duration_ms,
                description=item.visual_description,
                content_json=item.model_dump(mode="json"),
            )
            for item in (previous, content)
        ]
        db.add_all(shots)
        db.flush()

        # Supply a STYLE input alongside the references the storyboard currently declares.
        def with_style_input(*args, **kwargs):
            request = generation_request(*args, **kwargs)
            style_input = DependencyInput(
                source_asset_version_id=UUID(references["STYLE"].asset_version_id),
                dependency_type="STYLE_DEPENDENCY",
            )
            return request.model_copy(update={"inputs": [*request.inputs, style_input]})

        monkeypatch.setattr(short_drama_visuals, "generation_request", with_style_input)

        def request(provider, model, first_frame=None):
            service = MediaSelection(
                {
                    "provider": provider,
                    "model": model,
                    "configuration_version": "visual-prompt-test",
                },
                uuid4(),
                "test",
                0,
            )
            return short_drama_visuals.visual_request(
                db, project_id, board, shots[1], content, geometry, service, first_frame, 6000
            )

        image = request("openai_image", "gpt-image-1")
        assert [item.source_asset_version_id for item in image.inputs] == [board.id]

        first_frame = uuid4()
        video = request("seedance", "doubao-seedance-1-0-pro-250528", first_frame)
        assert [item.source_asset_version_id for item in video.inputs] == [board.id, first_frame]
        visual = snapshot(db, db.get(Project, project_id))
        image_prompt, image_negative, _ = compose_image_prompt(
            prompt=image.spec.prompt,
            negative_prompt=image.spec.negative_prompt,
            context=image.spec.context,
            parameters=image.spec.parameters,
            output_spec=image.spec.output_spec,
            seed=image.spec.seed,
            variation=image.spec.variation,
            batch_size=image.spec.batch_size,
            asset_sources=[],
            visual_bible={
                **visual,
                "source_key": f"visual_bible:{visual['version_id']}",
                "source_type": "VISUAL_BIBLE_VERSION",
                "snapshot_sha256": digest(visual),
            },
        )

    for key, default in defaults.items():
        if key in custom_style:
            assert default not in image.spec.prompt
            assert default not in video.spec.prompt
            assert custom_style[key] not in image.spec.prompt
        for prompt in (image_prompt, video.spec.prompt):
            assert custom_style.get(key, default) in prompt

    anti_artifacts = (
        "禁止画面内出现任何文字、对白气泡、漫画分格边框、字幕、水印、Logo；"
        "禁止写实照片/实拍纪录片质感；禁止纯白或纯色空白画面、构图残缺或角色仅露头顶"
    )
    assert image.spec.negative_prompt == anti_artifacts
    merged_constraints = {
        visual_fields["prohibited"],
        visual_fields["negative_prompt"],
        anti_artifacts,
    }
    assert set(image_negative.splitlines()) == merged_constraints
    assert video.spec.negative_prompt is not None
    assert set(video.spec.negative_prompt.splitlines()) == merged_constraints

    camera = "景别：medium；运镜：push_in；构图：人物处于前景"
    assert image.spec.context["camera_language"] == camera
    continuity = image.spec.context["continuity_context"]
    for anchor in ("人物在站台入口停下", "上一镜守门人", "旧车站", "铜钥匙"):
        assert anchor in continuity
    assert continuity in video.spec.prompt
    for prompt in (image_prompt, video.spec.prompt):
        for expected in (
            "靛蓝与暖黄",
            "左侧漫反射",
            "人物绕开水坑",
            "【角色设定】",
            "固定特征：左眉淡疤",
            "可变特征：湿发",
            "可用表情：警觉",
            "服装（默认）：夜行装 深色短外套",
            "补充说明：总穿深色衣服",
            "发型：束发",
            "【场景设定】",
            "空间布局：站台向南延伸",
            "时间：午夜",
            "光照：冷白顶灯",
            "场景配色：蓝灰",
            "环境：屋檐滴雨",
            "【道具设定】",
            "外观：边缘缺一齿",
            "剧情状态：刚从信封中取出",
            "【风格设定】",
            "补充说明：纸面湿画边缘",
            "补充说明：贴着褪色漆皮",
            "补充说明：左袖缝了银边",
        ):
            assert expected in prompt
        for removed in (
            "删掉中文对白",
            "remove spoken English",
            "删掉整行台词",
            "删掉整行对白",
            "删掉整行旁白",
        ):
            assert removed not in prompt
