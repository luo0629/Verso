"""Physical reclamation against isolated storage, immutable history and real catalogues."""

from datetime import timedelta
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, update
from sqlalchemy.exc import IntegrityError
from test_asset_versions import save, versions
from test_assets import create, path
from test_collaboration import create_project, register
from test_file_gateway import gateway
from test_generation_candidates import candidates, generate, ingest
from test_generation_jobs import capture_ok
from test_render_deliveries import (
    delivery_case,
    history_url,
    job_case,
    render_case,
    review_case,
    timeline_case,
)
from test_subtitle_production import subtitle_case, subtitle_source

from app.application.media_trash_purge import (
    has_active_project_work,
    protected_version_ids,
    purge_expired_trash,
    trash_discarded_candidate,
)
from app.core.errors import DomainError
from app.persistence.base import utcnow
from app.persistence.models import (
    AssetVersion,
    AuditEvent,
    GenerationJob,
    MediaTrash,
    ProjectMember,
    StoredFile,
    TimelineClip,
    VisualAsset,
    WorkflowRun,
)
from app.storage.objects import ObjectStorage
from app.workers import tasks
from app.workers.celery_app import celery_app

__all__ = [
    "delivery_case",
    "job_case",
    "render_case",
    "review_case",
    "timeline_case",
    "subtitle_case",
    "subtitle_source",
]


def trash_url(project):
    return f"/api/v1/projects/{project}/media-trash"


def image(client, project):
    asset = create(client, project)
    version = save(client, asset)
    with client.app.state.session_factory() as db:
        file = db.scalars(
            select(StoredFile).where(StoredFile.asset_version_id == UUID(version["id"]))
        ).one()
    location = ObjectStorage(client.app.state.settings).path(file.object_key)
    assert location.is_file()
    return asset, version, file, location


def assert_purged(response, status=410):
    assert response.status_code == status, response.text[:200]
    assert response.json()["error"]["code"] == "MEDIA_PURGED"


def test_project_purge_deletes_once_and_keeps_exact_history(client, episode):
    project = episode["project_id"]
    trash = trash_url(project)
    purge = trash + "/purge"
    asset, version, file, location = image(client, project)
    url = versions(asset) + "/" + version["id"]
    file_url = f"/api/v1/projects/{project}/files/{file.id}"
    canvas = f"/api/v1/episodes/{episode['id']}/canvas"
    assert client.get(url + "/image").content == location.read_bytes()
    assert client.post(trash + "/version/" + version["id"]).status_code == 200
    assert client.post(path(project) + "/archive-all").json()["archived_count"] == 1
    entries = client.get(trash).json()
    assert len(entries) == 2
    assert client.get(purge).json() == {
        "entry_count": 2,
        "file_count": 1,
        "reclaimable_bytes": file.byte_size,
        "retained_file_count": 0,
    }
    assert location.exists()
    result = client.post(purge).json()
    assert result == {
        "purged_entries": 2,
        "purged_files": 1,
        "reclaimed_bytes": file.byte_size,
        "retained_files": 0,
    }
    assert not location.exists()
    assert client.get(trash).json() == client.get(path(project)).json() == []
    graph = client.get(canvas)
    assert (
        graph.status_code == 200
        and asset["id"] not in graph.text
        and version["id"] not in graph.text
    )
    assert client.get(url).json() == version
    assert client.get(file_url).json()["purged_at"]
    assert_purged(client.get(file_url + "/content"))
    assert_purged(client.post(file_url + "/download-url", json={}))
    assert_purged(client.get(url + "/image"))
    for entry in entries:
        assert_purged(client.delete(trash + "/" + entry["id"]), 409)
    assert client.post(purge).json()["purged_entries"] == 0
    with client.app.state.session_factory() as db:
        receipt = db.get(StoredFile, file.id)
        assert receipt.purged_at is not None
        assert all(
            db.get(MediaTrash, UUID(e["id"])).purged_at == receipt.purged_at for e in entries
        )
        for column in StoredFile.__table__.columns:
            if column.name not in {"purged_at", "updated_at"}:
                assert getattr(receipt, column.name) == getattr(file, column.name)
        assert (
            db.scalars(
                select(AuditEvent.details_json).where(AuditEvent.action == "media_trash.purged")
            ).one()
            == result
        )
    with (
        pytest.raises(IntegrityError, match="IMMUTABLE_HISTORY"),
        client.app.state.session_factory.begin() as db,
    ):
        db.get(StoredFile, file.id).purged_at = None


def test_only_owner_can_purge(client):
    register(client)
    project = create_project(client)["id"]
    editor = register(client, "editor@example.com")
    with client.app.state.session_factory.begin() as db:
        db.add(
            ProjectMember(
                project_id=UUID(project), user_id=UUID(editor["user"]["id"]), role="editor"
            )
        )
    url = trash_url(project) + "/purge"
    assert client.get(url).status_code == 200
    assert client.post(url).status_code == 403


def test_purge_keeps_locked_version_and_shared_object_even_across_projects(client, episode):
    project = episode["project_id"]
    other = create_project(client)["id"]
    _, version, _, locked = image(client, project)
    _, _, shared, location = image(client, project)
    assert client.post(path(project) + "/archive-all").json()["archived_count"] == 2
    with client.app.state.session_factory.begin() as db:
        db.get(AssetVersion, UUID(version["id"])).status = "LOCKED"
        db.add(
            StoredFile(
                project_id=UUID(other),
                storage_backend="S3",
                bucket="test",
                object_key=shared.object_key,
                checksum=shared.checksum,
                byte_size=shared.byte_size,
                media_type=shared.media_type,
                original_name=shared.original_name,
                source_note=shared.source_note,
                rights_note=shared.rights_note,
                rights_confirmed=True,
                created_by="test",
            )
        )
    url = trash_url(project) + "/purge"
    assert client.get(url).json()["retained_file_count"] == 2
    assert client.post(url).json() == {
        "purged_entries": 2,
        "purged_files": 0,
        "reclaimed_bytes": 0,
        "retained_files": 2,
    }
    assert locked.exists() and location.exists()


def test_timeline_sources_and_visible_delivery_survive_until_delivery_trashed(
    client, episode, delivery_case
):
    _, _, delivery = delivery_case
    project = episode["project_id"]
    trash = trash_url(project)
    store = ObjectStorage(client.app.state.settings)
    with client.app.state.session_factory() as db:
        source_ids = set(db.scalars(select(TimelineClip.source_asset_version_id)))
        protected = protected_version_ids(db, UUID(project))
        assert source_ids and source_ids <= protected
        assert UUID(delivery["asset_version_id"]) in protected
        source_files = [
            store.path(file.object_key)
            for file in db.scalars(
                select(StoredFile).where(StoredFile.asset_version_id.in_(source_ids))
            )
        ]
        movie = store.path(db.get(StoredFile, UUID(delivery["file_id"])).object_key)
    assert len(source_files) == len(source_ids)
    assert client.post(path(project) + "/archive-all").status_code == 200
    assert client.post(trash + "/purge").json()["retained_files"] >= len(source_files)
    assert all(file.exists() for file in source_files) and movie.exists()
    url = history_url(episode) + "/" + delivery["id"]
    assert client.get(url + "/content").status_code == 200
    assert client.post(trash + "/version/" + delivery["asset_version_id"]).status_code == 200
    assert client.post(trash + "/purge").json()["purged_files"] == 1
    assert not movie.exists()
    assert_purged(client.get(url + "/content"))
    assert_purged(client.post(url + "/playback"))


def test_purged_subtitle_export_is_gone(client, episode, subtitle_case):
    track = subtitle_case["track"]
    url = f"/api/v1/subtitle-tracks/{track['id']}/srt"
    trash = trash_url(episode["project_id"])
    assert client.get(url).status_code == 200
    assert client.post(trash + "/version/" + track["id"]).status_code == 200
    assert client.post(trash + "/purge").json()["purged_files"] == 1
    assert_purged(client.get(url))


def test_candidate_image_is_gone_after_clear(client, episode):
    project = episode["project_id"]
    job, attempt = generate(client, project)
    assert ingest(client, attempt) == 1
    candidate = candidates(client, project, job)[0]
    url = f"/api/v1/projects/{project}/generation-candidates/{candidate['id']}/image"
    assert client.get(url).status_code == 200
    assert client.post(path(project) + "/archive-all").status_code == 200
    assert client.post(trash_url(project) + "/purge").json()["purged_files"] == 1
    assert_purged(client.get(url))


def test_discarded_candidate_guards_and_single_audit(client, episode):
    project = episode["project_id"]
    project_id = UUID(project)
    _, formal, _, _ = image(client, project)
    job, attempt = generate(client, project)
    job_id = UUID(job["id"])
    assert ingest(client, attempt) == 1
    version_id = UUID(candidates(client, project, job)[0]["asset_version_id"])
    factory = client.app.state.session_factory
    with factory.begin() as db:
        directory_version = db.get(AssetVersion, UUID(formal["id"]))
        assert not trash_discarded_candidate(db, project_id, job_id, directory_version)
        version = db.get(AssetVersion, version_id)
        asset = db.get(VisualAsset, version.asset_id)
        assert not trash_discarded_candidate(db, uuid4(), job_id, version)
        for target in (asset, version):
            original = target.status
            target.status = "LOCKED"
            assert not trash_discarded_candidate(db, project_id, job_id, version)
            target.status = original
        assert db.scalar(select(MediaTrash)) is None
        assert trash_discarded_candidate(db, project_id, job_id, version)
        assert not trash_discarded_candidate(db, project_id, job_id, version)
    with factory() as db:
        entry = db.scalars(select(MediaTrash)).one()
        assert entry.asset_id == asset.id and entry.version_id is None
        assert entry.removed_by == "system:discarded-candidate"
        event = db.scalars(
            select(AuditEvent).where(AuditEvent.action == "media.discarded_trashed")
        ).one()
        assert event.actor_id == entry.removed_by and event.resource_id == asset.id
        assert event.details_json == {"job_id": job["id"], "version_id": str(version_id)}


def test_tiered_retention_single_threshold_and_manual_purge(client, episode, settings):
    project = episode["project_id"]
    factory = client.app.state.session_factory
    # No user entry is seven days old in this project: discovery must include candidates.
    other = create_project(client)["id"]
    cases = []
    for owner, hours, expired in [(project, 25, True), (project, 12, False)]:
        job, attempt = generate(client, owner)
        assert ingest(client, attempt) == 1
        version_id = UUID(candidates(client, owner, job)[0]["asset_version_id"])
        with factory.begin() as db:
            version = db.get(AssetVersion, version_id)
            assert trash_discarded_candidate(db, UUID(owner), UUID(job["id"]), version)
            file = db.scalars(
                select(StoredFile).where(StoredFile.asset_version_id == version_id)
            ).one()
            location = ObjectStorage(settings).path(file.object_key)
            cases.append((version.asset_id, file.id, location, hours, expired))
    for owner, hours, expired in [(project, 48, False), (other, 192, True)]:
        asset, _, file, location = image(client, owner)
        assert client.post(trash_url(owner) + "/asset/" + asset["id"]).status_code == 200
        cases.append((UUID(asset["id"]), file.id, location, hours, expired))
    with factory.begin() as db:
        for asset_id, _, location, hours, _ in cases:
            assert location.is_file()
            db.execute(
                update(MediaTrash)
                .where(MediaTrash.asset_id == asset_id)
                .values(created_at=utcnow() - timedelta(hours=hours))
            )
    assert purge_expired_trash(factory, settings, older_than=timedelta(days=9)) == 0
    assert purge_expired_trash(factory, settings) == 2
    with factory() as db:
        for asset_id, file_id, location, _, expired in cases:
            entry = db.scalars(select(MediaTrash).where(MediaTrash.asset_id == asset_id)).one()
            assert (entry.purged_at is not None) == expired
            assert db.get(StoredFile, file_id).purged_at == entry.purged_at
            assert location.exists() != expired
    purge = trash_url(project) + "/purge"
    assert client.get(purge).json()["file_count"] == 2
    assert client.post(purge).json()["purged_files"] == 2
    assert all(not location.exists() for _, _, location, _, _ in cases)


def test_generation_blocks_only_until_locally_cleared(client, episode):
    project = episode["project_id"]
    job = capture_ok(client, project)
    with client.app.state.session_factory.begin() as db:
        assert has_active_project_work(db, UUID(project))
        db.get(GenerationJob, UUID(job["id"])).locally_cleared_at = utcnow()
        db.flush()
        assert not has_active_project_work(db, UUID(project))


def test_retention_skips_active_and_new_entries_and_schedules_hourly(
    client, episode, settings, monkeypatch
):
    factory = client.app.state.session_factory
    busy = episode["project_id"]
    project = create_project(client)["id"]
    _, _, _, running = image(client, busy)
    _, _, _, old = image(client, project)
    for pid in (busy, project):
        assert client.post(path(pid) + "/archive-all").json()["archived_count"] == 1
    with factory.begin() as db:
        db.execute(update(MediaTrash).values(created_at=utcnow() - timedelta(days=8)))
        db.add(
            WorkflowRun(
                episode_id=UUID(episode["id"]),
                status="RUNNING",
                trace_id="test",
                idempotency_key="test",
                request_fingerprint="a" * 64,
                input_json={},
            )
        )
    _, _, _, new = image(client, project)
    assert client.post(path(project) + "/archive-all").json()["archived_count"] == 1
    response = client.post(trash_url(busy) + "/purge")
    assert response.status_code == 409 and response.json()["error"]["code"] == "MEDIA_PURGE_BUSY"
    name = tasks.purge_expired_media_trash.name
    assert name == "verso.purge_expired_media_trash"
    assert celery_app.conf.task_routes[name] == {"queue": "scheduler.control"}
    assert celery_app.conf.beat_schedule["purge-expired-media-trash"] == {
        "task": name,
        "schedule": 3600.0,
        "options": {"expires": 3600.0},
    }
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    assert tasks.purge_expired_media_trash.run() == 1
    assert running.exists() and new.exists() and not old.exists()
    assert len(client.get(trash_url(project)).json()) == 1
    assert purge_expired_trash(factory, settings) == 0


def test_retention_isolates_storage_failure_and_skips_archived_projects(
    client, settings, monkeypatch
):
    factory = client.app.state.session_factory
    failed, archived, healthy = [create_project(client)["id"] for _ in range(3)]
    paths = {}
    for project in (failed, archived, healthy):
        _, _, _, paths[project] = image(client, project)
        assert client.post(path(project) + "/archive-all").json()["archived_count"] == 1
    assert client.patch(f"/api/v1/projects/{archived}", json={"archived": True}).status_code == 200
    with factory.begin() as db:
        db.execute(update(MediaTrash).values(created_at=utcnow() - timedelta(days=8)))
    original = ObjectStorage.purge

    def unavailable(store, key):
        if store.path(key) == paths[failed]:
            raise DomainError("STORAGE_UNAVAILABLE", "offline", 503)
        return original(store, key)

    monkeypatch.setattr(ObjectStorage, "purge", unavailable)
    assert purge_expired_trash(factory, settings) == 1
    assert not paths[healthy].exists() and paths[failed].exists() and paths[archived].exists()
    assert len(client.get(trash_url(failed)).json()) == 1
    monkeypatch.setattr(ObjectStorage, "purge", original)
    assert purge_expired_trash(factory, settings) == 1
    assert not paths[failed].exists() and paths[archived].exists()


def test_gateway_propagates_purge_without_accessing_storage():
    async def authorization(request):
        return httpx.Response(410)

    async def storage(request):
        pytest.fail("purged downloads must not reach storage")

    with TestClient(gateway(authorization, storage)) as client:
        assert_purged(client.get("/file-transfers/ticket"))


def test_purge_versioned_storage_matches_exact_key_and_paginates(settings):
    store = ObjectStorage(settings)
    store.client = Mock()
    bucket = settings.s3_bucket
    key = "media/clip"
    store.client.list_object_versions.side_effect = [
        {
            "Versions": [{"Key": key, "VersionId": "v2"}],
            "IsTruncated": True,
            "NextKeyMarker": key,
            "NextVersionIdMarker": "v2",
        },
        {
            "Versions": [
                {"Key": key, "VersionId": "v1"},
                {"Key": key + "2", "VersionId": "sibling"},
            ],
            "DeleteMarkers": [
                {"Key": key, "VersionId": "marker"},
                {"Key": key + "2", "VersionId": "other"},
            ],
            "IsTruncated": True,
        },
        {"Versions": [{"Key": key + "2", "VersionId": "sibling"}]},
    ]
    assert store.purge(key)
    assert store.client.list_object_versions.call_args_list == [
        call(Bucket=bucket, Prefix=key),
        call(Bucket=bucket, Prefix=key, KeyMarker=key, VersionIdMarker="v2"),
    ]
    assert not store.purge(key)
    assert store.client.delete_object.call_args_list == [
        call(Bucket=bucket, Key=key, VersionId=v) for v in ("v2", "v1", "marker")
    ]
    store.client.list_object_versions.side_effect = OSError("offline")
    with pytest.raises(DomainError) as exc:
        store.purge(key)
    assert exc.value.code == "STORAGE_UNAVAILABLE" and exc.value.status_code == 503


def test_0080_roundtrip_preserves_file_and_update_guard(client, episode, migrated):
    _, _, file, location = image(client, episode["project_id"])
    engine = client.app.state.engine

    def columns(table):
        return {col["name"] for col in inspect(engine).get_columns(table)}

    command.downgrade(migrated, "0079")
    assert all("purged_at" not in columns(table) for table in ("media_trash", "stored_files"))
    command.upgrade(migrated, "0080")
    assert all("purged_at" in columns(table) for table in ("media_trash", "stored_files"))
    assert location.exists()
    with client.app.state.session_factory() as db:
        assert db.get(StoredFile, file.id).checksum == file.checksum
    with (
        pytest.raises(IntegrityError, match="IMMUTABLE_HISTORY"),
        client.app.state.session_factory.begin() as db,
    ):
        receipt = db.get(StoredFile, file.id)
        receipt.purged_at = utcnow()
        receipt.rights_note = "tampered"
