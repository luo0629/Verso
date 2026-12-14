"""GEN-16: durable fairness, shared capacity, fenced permits and scoped backlog."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import UUID

import pytest
from alembic import command
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from test_collaboration import create_project, register
from test_concurrency import require_postgres
from test_generation_delivery import Provider
from test_generation_jobs import base, capture, capture_ok, payload
from test_generation_scheduling import configure, execute, fresh

from app.application import generation_leases as leases
from app.application.generation_delivery import consume_dispatch
from app.application.generation_events import publish_dispatches
from app.application.generation_queues import issue_permits
from app.domain.generation_scheduling import ExecutionPolicy
from app.persistence.generation_queues import (
    GenerationLane,
    GenerationPermit,
    GenerationPermitEvent,
    GenerationQueueState,
)
from app.persistence.generation_scheduling import GenerationCall


def new(client, project_id, lane="INTERACTIVE"):
    return capture_ok(client, project_id, payload(scheduling_mode=lane))


def permits(client, job):
    return client.get(base(job["project_id"]) + f"/{job['id']}/permits").json()


def send(client, message, provider=None, policy=None):
    job, event, permit, epoch, _ = message
    return consume_dispatch(
        client.app.state.session_factory,
        job,
        event,
        provider or Provider(),
        permit_id=permit,
        permit_epoch=epoch,
        require_permit=True,
        execution_policy=policy or client.app.state.settings.media_execution_policy,
    )


def messages(client, policy=None):
    result = []
    publish_dispatches(
        client.app.state.session_factory,
        lambda *args: result.append(args),
        policy or client.app.state.settings.media_execution_policy,
    )
    return result


def advance(monkeypatch, seconds):
    original = leases.clock
    monkeypatch.setattr(leases, "clock", lambda db: original(db) + timedelta(seconds=seconds))


@pytest.mark.parametrize("previously_cancel_requested", [False, True])
def test_cleanup_keeps_unknown_receipt_without_resubmission(
    client, episode, previously_cancel_requested
):
    from app.persistence.generation import GenerationJob
    from app.providers.media_submission import SubmissionReceipt

    configure(client, provider_concurrency=1, project_concurrency=1)
    pid = episode["project_id"]
    job = new(client, pid, "BATCH")
    (original_message,) = messages(client)
    provider = Provider(
        receipt=SubmissionReceipt(
            status="RESULT_UNKNOWN", request_id="uncertain-1", error_code="RESULT_UNKNOWN"
        )
    )
    assert send(client, original_message, provider) == "RESULT_UNKNOWN"
    job_path = f"{base(pid)}/{job['id']}"
    if previously_cancel_requested:
        response = client.post(
            job_path + "/cancel", json={"expected_revision": fresh(client, job)["revision"]}
        )
        assert response.status_code == 200, response.text
        assert response.json()["cancel_requested_at"]

    waiting = new(client, create_project(client)["id"], "BATCH")
    assert messages(client) == []
    (attempt_before,) = client.get(job_path + "/attempts").json()
    (dispatch_before,) = client.get(job_path + "/dispatches").json()
    (call_before,) = client.get(job_path + "/calls").json()
    assert attempt_before["status"] == call_before["outcome"] == "RESULT_UNKNOWN"
    assert call_before["released_at"] is None

    path = f"/api/v1/episodes/{episode['id']}/task-cleanup"
    preview = client.get(path).json()
    assert preview["media"] == preview["submitted_media_count"] == 1
    response = client.post(path, json={"token": preview["token"], "cancel_pending": True})
    assert response.status_code == 200, response.text
    assert client.get(base(pid), params=response.json()).json() == []
    original = fresh(client, job)
    assert original["cancel_requested_at"]
    with client.app.state.session_factory() as db:
        row = db.get(GenerationJob, UUID(job["id"]))
        assert row.locally_cleared_at is not None
    assert client.get(job_path + "/attempts").json() == [attempt_before]
    assert client.get(job_path + "/dispatches").json() == [dispatch_before]
    (call_after,) = client.get(job_path + "/calls").json()
    assert call_after["released_at"] is not None
    for key in ("id", "attempt_id", "kind", "started_at", "completed_at", "outcome"):
        assert call_after[key] == call_before[key]
    assert client.get(path).json()["media"] == 0

    (new_message,) = messages(client)
    assert str(new_message[0]) == waiting["id"]
    assert send(client, new_message) == "SUCCEEDED"
    send(client, original_message, provider)
    assert len(provider.requests) == 1
    retry = client.post(job_path + "/retry", json={"expected_revision": original["revision"]})
    assert retry.status_code == 409, retry.text
    assert fresh(client, job)["attempt_count"] == 1
    assert messages(client) == []


def test_cleanup_fences_pending_work_and_filters_project_history(client, episode):
    pid = episode["project_id"]
    path = f"/api/v1/episodes/{episode['id']}"
    cleanup = path + "/task-cleanup"
    first = new(client, pid)
    assert execute(client, first, Provider()) == "SUCCEEDED"
    old = client.get(cleanup).json()
    assert old["media"] == old["submitted_media_count"] == 1
    assert old["runs"] == 0
    assert fresh(client, first)["local_import"]["state"] == "QUEUED"
    pending = new(client, pid, "BATCH")
    assert (
        client.post(
            path + "/script-runs", json={"story": "测试"}, headers={"Idempotency-Key": "cleanup"}
        ).status_code
        == 202
    )
    preview = client.get(cleanup).json()
    assert preview["media"] == 2
    assert preview["runs"] == preview["submitted_media_count"] == 1
    for token, consent in [(old["token"], True), (preview["token"], False)]:
        response = client.post(cleanup, json={"token": token, "cancel_pending": consent})
        assert response.status_code == 409
        assert client.get(cleanup).json() == preview
    response = client.post(cleanup, json={"token": preview["token"], "cancel_pending": True})
    assert response.status_code == 200, response.text
    params = response.json()
    assert client.get(path + "/runs", params=params).json() == []
    assert client.get(path + "/runs").json()[0]["status"] == "CANCELLED"
    assert client.get(base(pid), params=params).json() == []
    assert client.get(base(pid) + "/" + pending["id"]).json()["status"] == "CANCELLED"
    assert fresh(client, first)["local_import"]["state"] == "CANCELLED"
    queue = client.get(base(pid) + "/queue", params=params).json()
    assert all(lane["terminal"] == lane["ready"] == 0 for lane in queue["lanes"])
    assert len(client.get(base(pid)).json()) == 2
    later = new(client, pid)
    assert [row["id"] for row in client.get(base(pid), params=params).json()] == [later["id"]]


def test_cleanup_preview_changes_when_media_submission_starts(client, episode):
    job = new(client, episode["project_id"], "BATCH")
    cleanup = f"/api/v1/episodes/{episode['id']}/task-cleanup"
    preview = client.get(cleanup).json()
    assert preview["media"] == 1 and preview["submitted_media_count"] == 0

    def confirm_old_preview(_):
        active = client.get(cleanup).json()
        assert active["media"] == active["submitted_media_count"] == 1
        before = fresh(client, job)
        response = client.post(cleanup, json={"token": preview["token"], "cancel_pending": True})
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "TASK_LIST_CHANGED"
        assert fresh(client, job) == before
        assert client.get(cleanup).json() == active

    provider = Provider(action=confirm_old_preview)
    assert send(client, messages(client)[0], provider) == "SUCCEEDED"
    assert len(provider.requests) == 1


def test_cleanup_after_dispatch_claim_prevents_gateway_submission(client, episode, monkeypatch):
    from app.application import gateway_media
    from app.persistence.model_gateway import GatewayCall

    job = new(client, episode["project_id"], "BATCH")
    job_path = f"{base(job['project_id'])}/{job['id']}"
    cleanup = f"/api/v1/episodes/{episode['id']}/task-cleanup"
    invoke = gateway_media.invoke

    def cleanup_before_admission(*args, **kwargs):
        (reserved,) = client.get(job_path + "/calls").json()
        assert reserved["kind"] == "SUBMIT" and reserved["released_at"] is None
        preview = client.get(cleanup).json()
        assert preview["media"] == preview["submitted_media_count"] == 1
        response = client.post(cleanup, json={"token": preview["token"], "cancel_pending": True})
        assert response.status_code == 200, response.text
        (released,) = client.get(job_path + "/calls").json()
        assert released["id"] == reserved["id"] and released["released_at"] is not None
        assert released["completed_at"] is None and released["outcome"] is None
        return invoke(*args, **kwargs)

    monkeypatch.setattr(gateway_media, "invoke", cleanup_before_admission)
    provider = Provider()
    send(client, messages(client)[0], provider)
    assert provider.requests == []
    assert client.get(cleanup).json()["media"] == 0
    (attempt,) = client.get(job_path + "/attempts").json()
    with client.app.state.session_factory() as db:
        assert (
            db.scalar(
                select(GatewayCall.id).where(
                    GatewayCall.generation_attempt_id == UUID(attempt["id"])
                )
            )
            is None
        )


def test_full_local_io_records_no_submission_or_charge(client, episode, monkeypatch):
    from decimal import Decimal
    from threading import BoundedSemaphore

    from app.application import model_gateway
    from app.application.gateway_accounting import latest_receipt
    from app.persistence.model_gateway import GatewayCall, GatewayCircuit
    from app.providers.media_io import bounded_call

    occupied = BoundedSemaphore(1)
    assert occupied.acquire(blocking=False)
    monkeypatch.setattr(
        model_gateway,
        "bounded_call",
        lambda call, timeout: bounded_call(call, timeout, slots=occupied),
    )
    pid = episode["project_id"]
    job = new(client, pid, "BATCH")
    (original_message,) = messages(client)
    provider = Provider()
    assert send(client, original_message, provider) == "RETRY_WAIT"
    assert provider.requests == []
    job_path = f"{base(pid)}/{job['id']}"
    (attempt,) = client.get(job_path + "/attempts").json()
    (call,) = client.get(job_path + "/calls").json()
    assert attempt["status"] == "FAILED" and Decimal(attempt["cost"]) == 0
    assert call["released_at"] is not None
    with client.app.state.session_factory() as db:
        gateway_call = db.scalar(
            select(GatewayCall).where(GatewayCall.generation_attempt_id == UUID(attempt["id"]))
        )
        receipt = latest_receipt(db, gateway_call.id)
        assert (receipt.status, receipt.actual_cost) == ("NOT_ACCEPTED", Decimal("0"))
        assert db.get(GatewayCircuit, gateway_call.circuit_id).failures == 0


@pytest.mark.parametrize("execution_mode", ["SYNC", "BOTH"])
def test_cleanup_frees_worker_waiting_for_image_receipt(client, episode, execution_mode):
    from decimal import Decimal

    from app.application.generation_candidates import pending_attempts
    from app.domain.generation_requests import GenerationResult
    from app.persistence.base import utcnow
    from app.persistence.model_gateway import GatewayCall, GatewayCircuit
    from app.providers.media_submission import SubmissionReceipt

    configure(client, provider_concurrency=1, project_concurrency=1)
    project_id = episode["project_id"]
    job = new(client, project_id, "BATCH")
    job_path = f"{base(project_id)}/{job['id']}"
    cleanup_path = f"/api/v1/episodes/{episode['id']}/task-cleanup"
    entered, release = Event(), Event()
    factory = client.app.state.session_factory

    def block_response(_):
        entered.set()
        assert release.wait(timeout=40)

    provider = Provider(
        action=block_response,
        receipt=SubmissionReceipt(
            status="SUCCEEDED",
            request_id="late-image",
            result=GenerationResult(output_handles=["fake/sync/image"]),
            cost=Decimal("0.25"),
        ),
    )
    provider.capabilities = provider.capabilities.model_copy(
        update={"execution_mode": execution_mode}
    )
    (message,) = messages(client)
    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(send, client, message, provider)
        try:
            assert entered.wait(timeout=10), "Image adapter did not start"
            (request,) = provider.requests
            assert request.wait_for_response == (execution_mode == "SYNC") and not future.done()
            with factory.begin() as db:
                call = db.scalar(
                    select(GatewayCall).where(
                        GatewayCall.generation_attempt_id == request.attempt_id
                    )
                )
                circuit = db.get(GatewayCircuit, call.circuit_id)
                circuit_id = circuit.id
                circuit.opened_until = utcnow() - timedelta(seconds=1)
                circuit.probe_call_id = call.id
                circuit.probe_until = None
            preview = client.get(cleanup_path).json()
            assert preview["media"] == preview["submitted_media_count"] == 1
            response = client.post(
                cleanup_path, json={"token": preview["token"], "cancel_pending": True}
            )
            assert response.status_code == 200, response.text
            assert future.result(timeout=10) == "CANCEL_REQUESTED"

            replacement = new(client, project_id, "BATCH")
            (next_message,) = messages(client)
            assert str(next_message[0]) == replacement["id"]
            replacement_provider = Provider()
            replacement_provider.capabilities = provider.capabilities
            assert (
                worker.submit(send, client, next_message, replacement_provider).result(timeout=10)
                == "SUCCEEDED"
            )
            with factory() as db:
                circuit = db.get(GatewayCircuit, circuit_id)
                assert circuit.opened_until is None and circuit.probe_call_id is None
                circuit_revision = circuit.revision
        finally:
            release.set()

    deadline = monotonic() + 10
    while monotonic() < deadline:
        (attempt,) = client.get(job_path + "/attempts").json()
        if attempt["status"] == "SUCCEEDED":
            break
        sleep(0.05)
    else:
        pytest.fail("Late image receipt was not persisted")
    assert len(provider.requests) == 1
    assert attempt["provider_request_id"] == "late-image"
    assert Decimal(attempt["cost"]) == Decimal("0.25")
    assert attempt["result_json"]["output_handles"] == ["fake/sync/image"]
    assert UUID(attempt["id"]) not in pending_attempts(client.app.state.session_factory)
    assert client.get(job_path + "/candidates").json() == []
    with factory() as db:
        assert db.get(GatewayCircuit, circuit_id).revision == circuit_revision


def test_classification_is_frozen_and_old_request_fingerprints_replay(client, episode):
    project_id = episode["project_id"]
    old = capture(client, project_id, payload(), "legacy-compatible")
    explicit = capture(
        client, project_id, payload(scheduling_mode="INTERACTIVE"), "legacy-compatible"
    )
    assert old.json() == explicit.json()
    assert (
        capture(
            client, project_id, payload(scheduling_mode="BATCH"), "legacy-compatible"
        ).status_code
        == 409
    )
    batch_body = payload(scheduling_mode="INTERACTIVE")
    batch_body["spec"]["batch_size"] = 2
    batch = capture_ok(client, project_id, batch_body)
    lane = client.get(base(project_id) + f"/{batch['id']}/queue").json()
    assert lane["lane"] == "BATCH" and lane["origin"] == "BULK_REQUEST"
    assert capture(client, project_id, payload(priority=999)).status_code == 422
    factory = client.app.state.session_factory
    with pytest.raises(DBAPIError, match="IMMUTABLE_HISTORY"), factory.begin() as db:
        db.execute(update(GenerationLane).values(lane="INTERACTIVE"))


@pytest.mark.parametrize("resource", ["provider", "project"])
def test_batch_backlog_leaves_interactive_capacity_at_each_shared_limit(client, episode, resource):
    limits = {
        f"{scope}_concurrency": 2 if scope == resource else 20 for scope in ("provider", "project")
    }
    policy = configure(client, **limits)
    batch = new(client, episode["project_id"], "BATCH")
    new(client, episode["project_id"], "BATCH")
    assert len(messages(client)) == 1
    interactive = new(client, episode["project_id"])
    received = messages(client)
    assert [str(message[0]) for message in received] == [interactive["id"]]
    assert send(client, received[0], policy=policy) == "SUCCEEDED"
    assert permits(client, batch)[0]["state"] == "ISSUED"


def test_raise_project_limit_with_retained_batch_call(client, episode):
    from app.providers.media_submission import SubmissionReceipt

    project_id = episode["project_id"]
    policy = configure(client, provider_concurrency=4, project_limits={project_id: 3})
    old = new(client, project_id, "BATCH")
    old_message = messages(client, policy)[0]
    unknown = Provider(
        receipt=SubmissionReceipt(status="RESULT_UNKNOWN", error_code="RESULT_UNKNOWN")
    )
    assert send(client, old_message, unknown, policy) == "RESULT_UNKNOWN"

    waiting = {new(client, project_id, "BATCH")["id"] for _ in range(3)}
    (first,) = messages(client, policy)
    waiting.remove(str(first[0]))
    running = Provider(receipt=SubmissionReceipt(status="SUBMITTED", request_id="first"))
    assert send(client, first, running, policy) == "SUBMITTED"
    assert messages(client, policy) == []

    increased = configure(client, provider_concurrency=4, project_limits={project_id: 4})
    (second,) = messages(client, increased)
    waiting.remove(str(second[0]))
    running = Provider(receipt=SubmissionReceipt(status="SUBMITTED", request_id="second"))
    assert send(client, second, running, increased) == "SUBMITTED"
    assert messages(client, increased) == []
    assert fresh(client, {"id": waiting.pop(), "project_id": project_id})["attempt_count"] == 0
    assert fresh(client, old)["status"] == "RESULT_UNKNOWN"

    interactive = new(client, project_id)
    (observed,) = messages(client, increased)
    assert str(observed[0]) == interactive["id"]
    assert send(client, observed, policy=increased) == "SUCCEEDED"
    assert send(client, old_message, unknown, increased) == "RESULT_UNKNOWN"
    assert len(unknown.requests) == 1


def test_weighted_successful_admissions_and_restart_safe_cursor(client, episode):
    policy = configure(
        client,
        provider_concurrency=100,
        project_concurrency=100,
        dispatch_window=1,
    )
    for lane in ["INTERACTIVE"] * 9 + ["BATCH"] * 3:
        new(client, episode["project_id"], lane)
    order = []
    for _ in range(12):
        # Every tick opens new sessions: no process-local fairness state survives.
        received = messages(client, policy)
        assert len(received) == 1
        order.append(received[0][-1])
        assert send(client, received[0], policy=policy) == "SUCCEEDED"
    assert order == ["INTERACTIVE"] * 3 + ["BATCH"] + ["INTERACTIVE"] * 3 + ["BATCH"] + [
        "INTERACTIVE"
    ] * 3 + ["BATCH"]
    with client.app.state.session_factory() as db:
        assert db.get(GenerationQueueState, "global").turn == 0


def test_projects_rotate_and_a_full_project_does_not_hide_another(client, episode):
    project_id = episode["project_id"]
    other = create_project(client)
    policy = configure(
        client,
        provider_concurrency=4,
        project_concurrency=1,
    )
    busy = new(client, project_id)
    from app.providers.media_submission import SubmissionReceipt

    assert (
        execute(
            client, busy, Provider(receipt=SubmissionReceipt(status="SUBMITTED", request_id="busy"))
        )
        == "SUBMITTED"
    )
    # More than the old first-100 outbox window must not head-block another project.
    from app.application.generation_jobs import create_job
    from app.domain.generation_requests import GenerationCreate

    with client.app.state.session_factory.begin() as db:
        for number in range(105):
            create_job(
                db,
                UUID(project_id),
                "service-owner",
                f"backlog-{number}",
                GenerationCreate.model_validate(payload()),
                execution_policy=policy,
            )
    ready = new(client, other["id"])
    received = messages(client)
    assert len(received) == 1 and str(received[0][0]) == ready["id"]
    assert messages(client) == []
    assert send(client, received[0]) == "SUCCEEDED"


def test_single_slot_falls_back_to_non_preemptive_weighted_order(client, episode):
    configure(client, provider_concurrency=1, project_concurrency=1)
    new(client, episode["project_id"], "BATCH")
    received = messages(client)
    assert len(received) == 1 and received[0][-1] == "BATCH"
    new(client, episode["project_id"])
    assert messages(client) == []
    assert send(client, received[0]) == "SUCCEEDED"
    assert messages(client)[0][-1] == "INTERACTIVE"


def test_expiry_and_late_epoch_cannot_duplicate_attempt_or_release_unknown_capacity(
    client, episode, monkeypatch
):
    configure(client, provider_concurrency=1, project_concurrency=1)
    job = new(client, episode["project_id"])
    old = messages(client)[0]
    advance(monkeypatch, 31)
    current = messages(client)[0]
    assert current[2] == old[2] and current[3] == old[3] + 1
    provider = Provider()
    assert send(client, old, provider) == "CREATED"
    assert not provider.requests and fresh(client, job)["attempt_count"] == 0
    from app.providers.media_submission import SubmissionReceipt

    unknown = Provider(
        receipt=SubmissionReceipt(status="RESULT_UNKNOWN", error_code="RESULT_UNKNOWN")
    )
    assert send(client, current, unknown) == "RESULT_UNKNOWN"
    advance(monkeypatch, 31)
    waiting = new(client, episode["project_id"])
    assert messages(client) == []
    assert permits(client, job)[0]["state"] == "CONSUMED"
    assert fresh(client, waiting)["attempt_count"] == 0
    assert send(client, current, unknown) == "RESULT_UNKNOWN" and len(unknown.requests) == 1


def test_cancellation_revokes_permit_and_duplicate_worker_does_not_spend(client, episode):
    job = new(client, episode["project_id"])
    received = messages(client)[0]
    response = client.post(
        base(job["project_id"]) + f"/{job['id']}/cancel",
        json={"expected_revision": job["revision"]},
    )
    assert response.status_code == 200
    assert permits(client, job)[0]["state"] == "REVOKED"
    provider = Provider()
    assert send(client, received, provider) == "CANCELLED" and not provider.requests


def test_live_pause_and_revoked_creator_are_rechecked_before_any_attempt(client, episode):
    job = new(client, episode["project_id"])
    message = messages(client)[0]
    configure(client, paused_providers={"mock"})
    provider = Provider()
    assert send(client, message, provider) == "CREATED" and not provider.requests
    assert fresh(client, job)["attempt_count"] == 0


def test_production_worker_refuses_legacy_message_without_permit(
    client, episode, settings, monkeypatch
):
    from test_generation_delivery import event_for

    from app.workers import tasks

    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    provider = Provider()
    monkeypatch.setattr(tasks, "get_media_submission_provider", lambda name, settings: provider)
    job = new(client, episode["project_id"])
    assert tasks.execute_generation(job["id"], str(event_for(client, job))) == "CREATED"
    assert fresh(client, job)["attempt_count"] == 0 and not provider.requests
    assert permits(client, job)[0]["state"] == "WAITING"


def test_projects_rotate_within_each_lane(client, episode):
    other = create_project(client)
    configure(client, provider_concurrency=10, project_concurrency=10, dispatch_window=1)
    for project in (episode["project_id"], other["id"]):
        for _ in range(3):
            new(client, project)
    projects = []
    for _ in range(6):
        message = messages(client)[0]
        with client.app.state.session_factory() as db:
            projects.append(str(db.get(GenerationPermit, message[2]).project_id))
        assert send(client, message) == "SUCCEEDED"
    assert projects[0] != projects[1] and projects[:2] * 3 == projects


def test_legacy_budget_does_not_hide_a_project_from_the_fair_queue(client, episode):
    from decimal import Decimal

    from app.persistence.models import Project

    first = episode["project_id"]
    other = create_project(client)["id"]
    with client.app.state.session_factory.begin() as db:
        db.get(Project, UUID(first)).budget_limit = Decimal("0.01")
    jobs = [new(client, project) for project in (first, other)]
    configure(client, provider_concurrency=4, project_concurrency=4, dispatch_window=1)
    seen = []
    for _ in jobs:
        received = messages(client)
        assert len(received) == 1
        seen.append(str(received[0][0]))
        assert send(client, received[0]) == "SUCCEEDED"
    assert set(seen) == {job["id"] for job in jobs}
    assert messages(client) == []
    assert permits(client, jobs[0])[0]["state"] == "CONSUMED"
    assert fresh(client, jobs[0])["attempt_count"] == 1


def test_duplicate_expiry_and_unknown_submit_once(client, episode, monkeypatch):
    from app.providers.media_submission import SubmissionReceipt

    project = episode["project_id"]
    job = new(client, project)
    old = messages(client)[0]
    advance(monkeypatch, 31)
    current = messages(client)[0]
    unknown = Provider(
        receipt=SubmissionReceipt(status="RESULT_UNKNOWN", error_code="RESULT_UNKNOWN")
    )
    assert send(client, old, unknown) == "CREATED" and not unknown.requests
    assert send(client, current, unknown) == "RESULT_UNKNOWN"
    advance(monkeypatch, 31)
    messages(client)
    assert send(client, current, unknown) == "RESULT_UNKNOWN"
    assert len(unknown.requests) == 1
    assert permits(client, job)[0]["state"] == "CONSUMED"


def test_permission_revocation_after_publication_cannot_create_attempt(client):

    from app.persistence.models import ProjectMember

    owner = register(client, "queue-owner@example.com")
    project = create_project(client)
    editor = register(client, "queue-editor@example.com")
    # Fixture role setup uses the actual permission model, then the real capture API.
    with client.app.state.session_factory.begin() as db:
        db.add(
            ProjectMember(
                project_id=UUID(project["id"]), user_id=UUID(editor["user"]["id"]), role="editor"
            )
        )
    job = new(client, project["id"])
    message = messages(client)[0]
    with client.app.state.session_factory.begin() as db:
        membership = db.scalar(
            select(ProjectMember).where(
                ProjectMember.project_id == UUID(project["id"]),
                ProjectMember.user_id == UUID(editor["user"]["id"]),
            )
        )
        db.delete(membership)
    provider = Provider()
    assert send(client, message, provider) == "FAILED" and not provider.requests
    with client.app.state.session_factory() as db:
        from app.persistence.generation import GenerationJob

        assert db.get(GenerationJob, UUID(job["id"])).attempt_count == 0
    assert owner["user"]["id"] != editor["user"]["id"]


def test_backlog_distinguishes_waiting_execution_and_permission_scope(client, episode):
    job = new(client, episode["project_id"])
    before = client.get(base(job["project_id"]) + "/queue").json()
    assert before["scheduler_stale"] and before["lanes"][0]["ready"] == 1
    message = messages(client)[0]
    queued = client.get(base(job["project_id"]) + "/queue").json()
    assert not queued["scheduler_stale"] and queued["count_unit"] == "business_jobs"
    assert queued["broker_message_count"] is None and queued["lanes"][0]["waiting_permit"] == 1
    assert queued["lanes"][0]["oldest_waiting_at"] is not None
    assert send(client, message) == "SUCCEEDED"
    history = client.get(
        base(job["project_id"]) + f"/{job['id']}/permits/{message[2]}/events"
    ).json()
    assert [row["action"] for row in history] == ["ISSUED", "PUBLISH", "CONSUMED"]
    assert client.get(base(job["project_id"]) + "/queue").json()["lanes"][0]["terminal"] == 1
    register(client, "queue-outsider@example.com")
    assert client.get(base(job["project_id"]) + "/queue").status_code == 404
    assert client.get(base(job["project_id"]) + f"/{job['id']}/permits").status_code == 404


@pytest.mark.usefixtures("legacy_execution_deadlines")
def test_queue_history_and_protective_downgrade(client, episode, migrated):
    job = new(client, episode["project_id"])
    messages(client)
    factory = client.app.state.session_factory
    for model in (GenerationLane, GenerationPermitEvent):
        with pytest.raises(DBAPIError, match="IMMUTABLE_HISTORY"), factory.begin() as db:
            db.execute(update(model).values(created_at=func.current_timestamp()))
        with pytest.raises(DBAPIError, match="IMMUTABLE_HISTORY"), factory.begin() as db:
            table = model.__tablename__
            sql = (
                f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}"
                if db.get_bind().dialect.name == "sqlite"
                else f"TRUNCATE {table} CASCADE"
            )
            db.execute(text(sql))
    with pytest.raises(RuntimeError, match="Generation history exists"):
        command.downgrade(migrated, "0038")
    assert fresh(client, job)["attempt_count"] == 0


def test_wait_percentiles_use_nearest_rank_in_wait_duration_order(client, episode, monkeypatch):
    from datetime import datetime

    with client.app.state.session_factory() as db:
        stamp = leases.clock(db) + timedelta(seconds=100)
    monkeypatch.setattr(leases, "clock", lambda db: stamp)
    jobs = [new(client, episode["project_id"]) for _ in range(2)]
    waits = []
    for job in jobs:
        lane = client.get(base(job["project_id"]) + f"/{job['id']}/queue").json()
        waits.append((stamp - datetime.fromisoformat(lane["created_at"])).total_seconds())
    report = client.get(base(episode["project_id"]) + "/queue").json()["lanes"][0]
    assert report["wait_seconds"]["p50"] == pytest.approx(min(waits))
    assert report["wait_seconds"]["p95"] == pytest.approx(max(waits))


@pytest.mark.parametrize(
    "values",
    [
        {"interactive_weight": 0},
        {"batch_weight": True},
        {"permit_seconds": 301},
        {"permit_seconds": 5, "publish_cooldown_seconds": 5},
        {"dispatch_window": 1001},
    ],
)
def test_queue_policy_rejects_unbounded_or_unrecoverable_configuration(values):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ExecutionPolicy(**values)


def test_upgrade_classifies_legacy_conservatively_without_rewriting_inputs(settings):
    from pathlib import Path
    from uuid import uuid4

    from alembic.config import Config
    from test_generation_schema import add_historical_job

    from app.persistence.base import utcnow
    from app.persistence.generation import GenerationDispatch
    from app.persistence.generation_scheduling import GenerationSchedule
    from app.persistence.models import DependencyManifest, Project
    from app.persistence.session import build_engine, session_factory

    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    config.attributes["database_url"] = settings.database_url
    command.upgrade(config, "0038")
    engine = build_engine(settings)
    factory = session_factory(engine)
    with factory.begin() as db:
        project = Project(name="legacy queue", owner_id="service-owner")
        db.add(project)
        db.flush()
        manifest = DependencyManifest(
            project_id=project.id,
            creation_key=uuid4(),
            request_fingerprint="a" * 64,
            created_by="service-owner",
            snapshot_json={"legacy_input": "preserved"},
        )
        db.add(manifest)
        db.flush()
        job = add_historical_job(
            db,
            {
                "project_id": project.id,
                "target_type": "SHOT_IMAGE",
                "task_type": "IMAGE",
                "provider": "mock",
                "model": "mock-image-v1",
                "input_manifest_id": manifest.id,
                "idempotency_key": "legacy",
                "request_fingerprint": "a" * 64,
                "created_by": "service-owner",
            },
        )
        db.add(
            GenerationSchedule(
                job_id=job.id,
                policy_json=ExecutionPolicy().model_dump(mode="json"),
                next_attempt_at=utcnow(),
                deadline_at=utcnow() + timedelta(seconds=900),
            )
        )
        event = GenerationDispatch(
            job_id=job.id,
            expected_revision=job.revision,
            request_fingerprint=job.request_fingerprint,
        )
        db.add(event)
        db.flush()
        job_id, manifest_id, event_id = job.id, manifest.id, event.id
    with factory() as db:
        before = db.execute(select(DependencyManifest.__table__)).mappings().one()
    command.upgrade(config, "head")
    command.check(config)
    with factory() as db:
        lane = db.scalar(select(GenerationLane).where(GenerationLane.job_id == job_id))
        permit = db.scalar(select(GenerationPermit).where(GenerationPermit.dispatch_id == event_id))
        assert lane.lane == permit.lane == "BATCH" and lane.origin == "LEGACY_UNCLASSIFIED"
        assert permit.state == "WAITING" and permit.epoch == 0
        after = db.execute(select(DependencyManifest.__table__)).mappings().one()
        assert before == after and after["id"] == manifest_id
    engine.dispose()


def test_postgres_schedulers_and_consumers_share_one_atomic_capacity(client, episode, settings):
    require_postgres(settings)
    policy = configure(client, provider_concurrency=2, project_concurrency=2)
    for _ in range(5):
        new(client, episode["project_id"])
    factory = client.app.state.session_factory
    barrier = Barrier(4)

    def schedule(_):
        barrier.wait(timeout=15)
        return issue_permits(factory, policy)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(schedule, range(4))) == 2
    received = messages(client)
    from app.providers.media_submission import SubmissionReceipt

    class AsyncProvider(Provider):
        def submit(self, request):
            super().submit(request)
            return SubmissionReceipt(status="SUBMITTED", request_id=f"atomic:{request.job_id}")

    provider = AsyncProvider()
    barrier = Barrier(4)

    def consume(index):
        barrier.wait(timeout=15)
        if index < 2:
            return send(client, received[index], provider)
        return issue_permits(factory, policy)

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(consume, range(4)))
    assert outcomes[:2] == ["SUBMITTED", "SUBMITTED"] and outcomes[2:] == [0, 0]
    with factory() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(GenerationCall)
                .where(GenerationCall.released_at.is_(None))
            )
            == 2
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(GenerationPermit)
                .where(GenerationPermit.state == "ISSUED")
            )
            == 0
        )
    assert len(provider.requests) == 2


def test_reconciliation_remains_available_during_submission_bursts(client, episode):
    from test_generation_reconciliation import QueryFake, query

    from app.providers.media_query import QueryReceipt
    from app.providers.media_submission import SubmissionReceipt

    configure(client, provider_concurrency=6, project_concurrency=6)
    running = new(client, episode["project_id"], "BATCH")
    message = messages(client)[0]
    assert (
        send(
            client,
            message,
            Provider(
                receipt=SubmissionReceipt(
                    status="RESULT_UNKNOWN",
                    request_id="parallel-review",
                    error_code="RESULT_UNKNOWN",
                )
            ),
        )
        == "RESULT_UNKNOWN"
    )
    new(client, episode["project_id"])
    assert send(client, messages(client)[0]) == "SUCCEEDED"
    additional = [new(client, episode["project_id"]) for _ in range(4)]
    dispatched = messages(client)
    assert {str(message[0]) for message in dispatched} == {job["id"] for job in additional}
    fake = QueryFake(QueryReceipt(status="RUNNING"))
    result = query(client, fresh(client, running), fake)
    assert result.status_code == 200 and len(fake.calls) == 1
    assert all(send(client, message) == "SUCCEEDED" for message in dispatched)


def test_paused_queue_keeps_work_until_resumed(client, episode, monkeypatch):
    job = new(client, episode["project_id"])
    configure(client, paused_providers={"mock"})
    advance(monkeypatch, 901)
    assert messages(client) == []
    assert fresh(client, job)["status"] == "CREATED"
    assert fresh(client, job)["attempt_count"] == 0
    queue = client.get(base(episode["project_id"]) + "/queue").json()
    assert queue["lanes"][0]["dead_letter"] == 0
    configure(client, paused_providers=set())
    assert len(messages(client)) == 1


def test_recovery_scan_is_coalesced_across_scheduler_sessions(client, monkeypatch):
    from app.application.generation_queues import claim_recovery_scan

    factory = client.app.state.session_factory
    assert claim_recovery_scan(factory)
    assert not claim_recovery_scan(factory)
    advance(monkeypatch, 11)
    assert claim_recovery_scan(factory)


def test_unconsumed_window_is_bounded_across_repeated_ticks(client, episode):
    configure(client, provider_concurrency=100, project_concurrency=100, dispatch_window=2)
    for _ in range(5):
        new(client, episode["project_id"])
    first = messages(client)
    assert len(first) == 2
    for _ in range(3):
        assert messages(client) == []
    assert send(client, first[0]) == "SUCCEEDED"
    assert len(messages(client)) == 1


def test_postgres_expiry_cancel_and_old_message_prevent_dispatch(
    client, episode, settings, monkeypatch
):
    require_postgres(settings)
    from app.application.generation_state import find_job, request_cancel

    cancelled = new(client, episode["project_id"])
    remaining = new(client, episode["project_id"])
    received = messages(client)
    advance(monkeypatch, 31)
    factory = client.app.state.session_factory
    barrier = Barrier(3)
    provider = Provider()

    def race(index):
        barrier.wait(timeout=15)
        if index == 0:
            with factory.begin() as db:
                job = find_job(db, UUID(cancelled["id"]), lock=True)
                request_cancel(db, job.id, job.revision, job.created_by)
            return "CANCELLED"
        if index == 1:
            return issue_permits(factory)
        return send(client, received[0], provider)

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = list(pool.map(race, range(3)))
    assert outcomes[0] == "CANCELLED" and not provider.requests
    assert fresh(client, remaining)["attempt_count"] == 0
    assert permits(client, cancelled)[0]["state"] == "REVOKED"


def test_postgres_reissue_expired_permit_while_old_consumer_holds_business_locks(
    client, episode, settings, monkeypatch
):
    require_postgres(settings)
    from app.application import generation_queues, generation_scheduling

    job = new(client, episode["project_id"])
    old_message = messages(client)[0]
    advance(monkeypatch, 31)
    factory = client.app.state.session_factory
    reclaimed, consumer_locked = Event(), Event()
    original_record = generation_queues.record
    original_admit = generation_scheduling.admit

    def observe_reclaim(db, permit, action, reason=None):
        original_record(db, permit, action, reason)
        if action == "EXPIRED":
            reclaimed.set()
            assert consumer_locked.wait(timeout=15)

    def observe_admit(*args, **kwargs):
        # consume_dispatch already holds project/job/dispatch locks at this point.
        consumer_locked.set()
        return original_admit(*args, **kwargs)

    monkeypatch.setattr(generation_queues, "record", observe_reclaim)
    monkeypatch.setattr(generation_scheduling, "admit", observe_admit)
    provider = Provider()
    with ThreadPoolExecutor(max_workers=2) as pool:
        scheduler = pool.submit(issue_permits, factory)
        assert reclaimed.wait(timeout=15)
        consumer = pool.submit(send, client, old_message, provider)
        assert scheduler.result(timeout=30) == 1
        assert consumer.result(timeout=30) == "CREATED"

    current = permits(client, job)[0]
    assert current["state"] == "ISSUED" and current["epoch"] == old_message[3] + 1
    assert fresh(client, job)["attempt_count"] == 0
    assert not provider.requests


def test_expired_permit_reclamation_survives_failed_reissue(client, episode, monkeypatch):
    from app.application import generation_queues

    job = new(client, episode["project_id"])
    old_message = messages(client)[0]
    advance(monkeypatch, 31)
    factory = client.app.state.session_factory

    def interrupted(*args, **kwargs):
        raise RuntimeError("reissue interrupted")

    with monkeypatch.context() as phase:
        phase.setattr(generation_queues, "_candidate_page", interrupted)
        with pytest.raises(RuntimeError, match="reissue interrupted"):
            issue_permits(factory)

    reclaimed = permits(client, job)[0]
    assert reclaimed["state"] == "WAITING" and reclaimed["epoch"] == old_message[3]
    assert issue_permits(factory) == 1
    reissued = permits(client, job)[0]
    assert reissued["state"] == "ISSUED" and reissued["epoch"] == old_message[3] + 1
    provider = Provider()
    assert send(client, old_message, provider) == "CREATED"
    assert not provider.requests and fresh(client, job)["attempt_count"] == 0
