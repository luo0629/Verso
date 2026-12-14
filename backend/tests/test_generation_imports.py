"""Exercise the durable local import coordinator with real generation receipts."""

from datetime import timedelta
from threading import BoundedSemaphore, Event
from uuid import UUID

import httpx
import pytest
from test_audio_production import wave_bytes
from test_audio_tts import create_ok
from test_audio_tts import tts_case as tts_case
from test_generation_candidates import candidates, generate
from test_generation_delivery import deliver
from test_generation_video_inputs import video_case as video_case
from test_native_media_integration import attempt_for, provider_for
from test_video_candidates import finish_video, video_bytes

from app.application import generation_artifacts, generation_candidates, generation_imports
from app.application.generation_leases import utc
from app.core.errors import DomainError
from app.persistence.base import utcnow
from app.persistence.generation import GenerationJob
from app.persistence.generation_candidates import GenerationMediaImport
from app.persistence.session import session_factory
from app.providers.media_io import ProviderIOCapacity, bounded_call
from app.providers.media_outputs import MockMediaOutputProvider


def queued_imports(factory):
    messages = []
    generation_imports.publish_import(
        factory, lambda attempt_id, token: messages.append((attempt_id, token))
    )
    return messages


def import_row(factory, attempt_id):
    with factory() as db:
        row = db.get(GenerationMediaImport, attempt_id)
        assert row is not None
        return row


def validation_timeout():
    return DomainError("MEDIA_VALIDATION_TIMEOUT", "本地媒体校验超时", 504)


def test_four_executions_keep_backoff_across_worker_restarts(
    client, episode, settings, monkeypatch
):
    job, attempt = generate(client, episode["project_id"])
    factory = client.app.state.session_factory
    engine = factory.kw["bind"]
    now = utcnow()
    monkeypatch.setattr(generation_imports, "utcnow", lambda: now)
    executions = []

    def fail(execution):
        executions.append(execution.facts["retry_count"])
        raise validation_timeout()

    for execution_number, delay in enumerate((5, 15, 30, None), 1):
        factory = session_factory(engine, settings)
        [(attempt_id, token)] = queued_imports(factory)
        assert attempt_id == attempt
        assert queued_imports(factory) == []
        assert generation_imports.run_import(factory, attempt_id, token, fail) == 0
        assert generation_imports.run_import(factory, attempt_id, token, fail) == 0
        row = import_row(factory, attempt_id)
        assert row.executions == execution_number
        assert row.error_code == "MEDIA_VALIDATION_TIMEOUT" and row.token is None
        if delay is None:
            assert row.state == "FAILED"
        else:
            due = now + timedelta(seconds=delay)
            assert row.state == "RETRY_WAIT" and utc(row.ready_at) == due
            now = due - timedelta(seconds=1)
            assert queued_imports(factory) == []
            now = due

    now += timedelta(days=1)
    assert queued_imports(factory) == []
    assert executions == [0, 1, 2, 3]
    with factory() as db:
        assert db.get(GenerationJob, UUID(job["id"])).attempt_count == 1
    assert candidates(client, episode["project_id"], job) == []


@pytest.mark.parametrize("kind", ["IMAGE", "AUDIO", "VIDEO"])
def test_local_validation_retry_reuses_generated_result(
    client, settings, monkeypatch, request, kind
):
    if kind == "IMAGE":
        episode = request.getfixturevalue("episode")
        job, attempt_id = generate(client, episode["project_id"])
        provider = MockMediaOutputProvider()
        importer, validator = generation_candidates, "decode_generated_image"
    elif kind == "AUDIO":
        case = request.getfixturevalue("tts_case")
        _, job = create_ok(client, case)
        data = wave_bytes()
        provider = provider_for(
            client,
            settings,
            job,
            lambda request: httpx.Response(
                200, content=data, headers={"content-type": "audio/wav"}
            ),
        )
        assert deliver(client, job, provider) == "SUCCEEDED"
        attempt_id = attempt_for(client, job)
        importer, validator = generation_artifacts, "probe_generated_media"
    else:
        case = request.getfixturevalue("video_case")
        job, attempt_id, provider = finish_video(client, settings, case, video_bytes())
        importer, validator = generation_artifacts, "probe_generated_media"

    factory = client.app.state.session_factory
    now = utcnow()
    monkeypatch.setattr(generation_imports, "utcnow", lambda: now)
    original = getattr(importer, validator)
    validation_calls = 0

    def probe(*args, **kwargs):
        nonlocal validation_calls
        validation_calls += 1
        if validation_calls == 1:
            raise validation_timeout()
        return original(*args, **kwargs)

    def execute(execution):
        return importer.import_attempt(factory, settings, attempt_id, provider, execution=execution)

    monkeypatch.setattr(importer, validator, probe)
    [(queued, token)] = queued_imports(factory)
    assert queued == attempt_id
    assert generation_imports.run_import(factory, attempt_id, token, execute) == 0
    row = import_row(factory, attempt_id)
    assert (row.state, row.error_code, row.executions) == (
        "RETRY_WAIT",
        "MEDIA_VALIDATION_TIMEOUT",
        1,
    )
    now += timedelta(seconds=5)
    [(queued, retry_token)] = queued_imports(factory)
    assert queued == attempt_id and retry_token != token
    assert generation_imports.run_import(factory, attempt_id, retry_token, execute) == 1
    row = import_row(factory, attempt_id)
    assert (row.state, row.error_code, row.executions) == ("SUCCEEDED", None, 2)
    assert queued_imports(factory) == [] and validation_calls == 2
    with factory() as db:
        assert db.get(GenerationJob, UUID(job["id"])).attempt_count == 1


def test_task_cleanup_fences_active_import_and_immediately_frees_slot(client, episode, settings):
    project_id, episode_id = episode["project_id"], episode["id"]
    job, old_attempt = generate(client, project_id, episode_id=episode_id)
    factory = client.app.state.session_factory
    [(attempt_id, old_token)] = queued_imports(factory)
    assert attempt_id == old_attempt
    next_messages = []
    cleanup = f"/api/v1/episodes/{episode_id}/task-cleanup"

    def finish_late(execution):
        assert import_row(factory, old_attempt).state == "VALIDATING"
        preview = client.get(cleanup)
        assert preview.status_code == 200, preview.text
        assert preview.json()["media"] == 1
        cleared = client.post(
            cleanup, json={"token": preview.json()["token"], "cancel_pending": True}
        )
        assert cleared.status_code == 200, cleared.text
        assert import_row(factory, old_attempt).state == "CANCELLED"
        _, next_attempt = generate(client, project_id, episode_id=episode_id)
        next_messages.extend(queued_imports(factory))
        assert next_messages[0][0] == next_attempt
        with factory() as db:
            assert not execution.owns(db)
        return generation_candidates.import_attempt(
            factory, settings, old_attempt, MockMediaOutputProvider(), execution=execution
        )

    assert generation_imports.run_import(factory, old_attempt, old_token, finish_late) == 0
    assert generation_imports.run_import(factory, old_attempt, old_token, finish_late) == 0
    row = import_row(factory, old_attempt)
    assert row.state == "CANCELLED" and row.token is None and row.executions == 1
    assert candidates(client, project_id, job) == []
    [(new_attempt, new_token)] = next_messages
    assert (
        generation_imports.run_import(
            factory,
            new_attempt,
            new_token,
            lambda execution: generation_candidates.import_attempt(
                factory, settings, new_attempt, MockMediaOutputProvider(), execution=execution
            ),
        )
        == 1
    )


def test_missing_outcome_does_not_complete_the_import(client, episode):
    _, attempt = generate(client, episode["project_id"])
    factory = client.app.state.session_factory
    [(queued, token)] = queued_imports(factory)
    assert queued == attempt
    assert generation_imports.run_import(factory, attempt, token, lambda _: 0) == 0
    row = import_row(factory, attempt)
    assert (row.state, row.error_code) == ("RETRY_WAIT", "MEDIA_OUTPUT_UNAVAILABLE")


def test_cancelling_download_releases_waiter_while_transport_unwinds():
    slots = BoundedSemaphore(1)
    started, released = Event(), Event()

    def download():
        started.set()
        assert released.wait(3), "Cancellation must interrupt waiting on the active download"

    try:
        with pytest.raises(DomainError) as error:
            bounded_call(download, 3, slots=slots, cancelled=started.is_set)
        assert error.value.code == "MEDIA_IMPORT_CANCELLED"
        with pytest.raises(ProviderIOCapacity):
            bounded_call(lambda: None, 1, slots=slots)
    finally:
        released.set()
