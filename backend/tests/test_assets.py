"""ASSET-01 directory behavior, preserving exact media references and project gates."""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from test_collaboration import create_episode, create_project, register
from test_text_contract_v2 import board_content, make_asset, save_script

from app.application.content_dependencies import register_content
from app.application.short_drama_production import set_progress
from app.persistence.models import (
    AssetVersion,
    AuditEvent,
    MediaTrash,
    ProjectMember,
    Shot,
    Storyboard,
    VisualAsset,
    WorkflowRun,
)


def path(project_id):
    return f"/api/v1/projects/{project_id}/assets"


def create(client, project_id, kind="CHARACTER", name="雨"):
    response = client.post(path(project_id), json={"asset_type": kind, "name": name})
    assert response.status_code == 201, response.text
    return response.json()


def rename(client, row, name="改名"):
    return client.put(
        path(row["project_id"]) + "/" + row["id"],
        json={"name": name, "expected_revision": row["revision"]},
    )


def archive(client, row, archived=True):
    return client.patch(
        path(row["project_id"]) + "/" + row["id"],
        json={"archived": archived, "expected_revision": row["revision"]},
    )


def test_four_types_crud_pagination_and_audit(client, episode):
    project_id = episode["project_id"]
    rows = [create(client, project_id, kind) for kind in ("CHARACTER", "SCENE", "PROP", "STYLE")]
    first = rows[0]
    assert first["revision"] == first["lock_version"] == 0
    assert first["status"] == "DRAFT" and first["current_version_id"] is None
    assert client.get(path(project_id) + "?limit=2").json() == rows[:2]
    assert client.get(path(project_id) + "?limit=2&offset=2").json() == rows[2:]
    edited = rename(client, first, " 雨夜 ").json()
    assert edited["name"] == "雨夜" and edited["revision"] == 1
    assert edited["id"] == first["id"]
    assert rename(client, first).status_code == 409
    archived = archive(client, edited).json()
    assert archived["status"] == "ARCHIVED" and archived["revision"] == 2
    assert rename(client, archived).status_code == 409
    assert archive(client, edited, False).status_code == 409
    assert archive(client, archived).status_code == 409
    restored = archive(client, archived, False).json()
    assert restored["status"] == "DRAFT" and restored["revision"] == 3
    assert client.get(path(project_id) + "/" + first["id"]).json() == restored
    assert client.delete(path(project_id) + "/" + first["id"]).status_code == 405
    with client.app.state.session_factory() as db:
        events = db.scalars(
            select(AuditEvent).where(AuditEvent.resource_id == UUID(first["id"]))
        ).all()
        assert {event.action for event in events} == {
            "asset.created",
            "asset.updated",
            "asset.archived",
            "asset.restored",
        }


@pytest.mark.parametrize(
    "values",
    [
        {"asset_type": "IMAGE"},
        {"asset_type": "character"},
        {"name": " "},
        {"name": "a" * 161},
        {"name": None},
        {"status": "APPROVED"},
        {"current_version_id": str(uuid4())},
        {"revision": 3},
    ],
)
def test_creation_rejects_invalid_or_privileged_fields(client, episode, values):
    project_id = episode["project_id"]
    response = client.post(path(project_id), json={"asset_type": "PROP", "name": "灯", **values})
    assert response.status_code == 422
    assert client.get(path(project_id)).json() == []


@pytest.mark.parametrize("expected", [True, -1, "0", None])
def test_strict_revision_and_no_type_status_or_pointer_edits(client, episode, expected):
    row = create(client, episode["project_id"])
    url = path(row["project_id"]) + "/" + row["id"]
    assert client.put(url, json={"name": "改", "expected_revision": expected}).status_code == 422
    assert (
        client.patch(url, json={"archived": True, "expected_revision": expected}).status_code == 422
    )
    for key, value in (
        ("asset_type", "SCENE"),
        ("status", "APPROVED"),
        ("current_version_id", None),
        ("lock_version", 9),
    ):
        assert (
            client.put(url, json={"name": "改", "expected_revision": 0, key: value}).status_code
            == 422
        )
    assert client.patch(url, json={"archived": 1, "expected_revision": 0}).status_code == 422
    assert client.get(url).json() == row


@pytest.mark.parametrize("role", ["editor", "viewer", "outsider"])
def test_role_gates_and_cross_project_isolation(client, role):
    owner = register(client)
    project = create_project(client)
    row = create(client, project["id"])
    other = create_project(client)
    other_url = path(other["id"]) + "/" + row["id"]
    assert client.get(other_url).status_code == 404
    assert client.put(other_url, json={"name": "x", "expected_revision": 0}).status_code == 404
    assert (
        client.patch(other_url, json={"archived": True, "expected_revision": 0}).status_code == 404
    )
    member = register(client, f"{role}@example.com")
    if role != "outsider":
        with client.app.state.session_factory.begin() as db:
            db.add(
                ProjectMember(
                    project_id=UUID(project["id"]), user_id=UUID(member["user"]["id"]), role=role
                )
            )
    url = path(project["id"])
    assert client.get(url).status_code == (404 if role == "outsider" else 200)
    assert client.get(url + "/" + row["id"]).status_code == (404 if role == "outsider" else 200)
    expected = {"editor": 200, "viewer": 403, "outsider": 404}[role]
    renamed = rename(client, row)
    assert renamed.status_code == expected
    assert archive(client, renamed.json() if role == "editor" else row).status_code == expected
    assert client.post(url, json={"asset_type": "STYLE", "name": "墨"}).status_code == (
        201 if role == "editor" else expected
    )
    client.headers["Authorization"] = "Bearer " + owner["access_token"]
    client.patch(f"/api/v1/projects/{project['id']}", json={"archived": True})
    client.headers["Authorization"] = "Bearer " + member["access_token"]
    assert rename(client, row).status_code == (
        404 if role == "outsider" else 409 if role == "editor" else 403
    )


def test_archived_deleted_project_and_missing_asset_gates(client):
    register(client)
    project = create_project(client)
    row = create(client, project["id"])
    url = path(project["id"])
    assert client.get(url + "/" + str(uuid4())).status_code == 404
    for query in ("limit=0", "limit=101", "offset=-1"):
        assert client.get(url + "?" + query).status_code == 422
    assert (
        client.patch(f"/api/v1/projects/{project['id']}", json={"archived": True}).status_code
        == 200
    )
    assert client.get(url).status_code == 200
    assert rename(client, row).status_code == 409
    assert archive(client, row).status_code == 409
    assert client.post(url, json={"asset_type": "PROP", "name": "灯"}).status_code == 409
    assert (
        client.request(
            "DELETE", f"/api/v1/projects/{project['id']}", json={"confirm_name": project["name"]}
        ).status_code
        == 200
    )
    assert client.get(url).status_code == 404
    assert client.get(url + "/" + row["id"]).status_code == 404
    assert rename(client, row).status_code == 404
    assert archive(client, row).status_code == 404
    assert client.post(url, json={"asset_type": "PROP", "name": "灯"}).status_code == 404


def test_archive_preserves_versions_selection_and_narrative_reference(client, episode):
    project_id = episode["project_id"]
    with client.app.state.session_factory.begin() as db:
        reference = make_asset(db, project_id, "CHARACTER")
        asset = db.get(VisualAsset, UUID(reference["asset_id"]))
        asset.current_version_id = UUID(reference["asset_version_id"])
        asset.lock_version = 7
    url = path(project_id) + "/" + reference["asset_id"]
    row = client.get(url).json()
    story_path = f"/api/v1/projects/{project_id}/story-entries"
    story = client.post(
        story_path, json={"kind": "CHARACTER", "name": "雨", "asset": reference}
    ).json()
    with client.app.state.session_factory() as db:
        version = db.get(AssetVersion, UUID(reference["asset_version_id"]))
        before = {
            column.name: getattr(version, column.name) for column in version.__table__.columns
        }
    row = rename(client, row).json()
    archived = archive(client, row).json()
    assert archived["current_version_id"] == reference["asset_version_id"]
    assert archived["lock_version"] == 7
    assert client.get(story_path + "/" + story["id"]).json()["asset"] == reference
    assert (
        client.post(
            story_path, json={"kind": "CHARACTER", "name": "新角色", "asset": reference}
        ).json()["error"]["code"]
        == "ASSET_NOT_USABLE"
    )
    restored = archive(client, archived, False).json()
    assert (
        restored["status"] == "APPROVED"
        and restored["current_version_id"] == row["current_version_id"]
    )
    with client.app.state.session_factory() as db:
        version = db.get(AssetVersion, UUID(reference["asset_version_id"]))
        assert {
            column.name: getattr(version, column.name) for column in version.__table__.columns
        } == before


def test_bulk_archive_visual_assets_preserves_locked_music_and_history(client):
    owner = register(client)
    project = create_project(client)
    project_id = project["id"]
    episode = create_episode(client, project)
    canvas = f"/api/v1/episodes/{episode['id']}/canvas"
    url = path(project_id)
    bulk = url + "/archive-all"
    other = create(client, create_project(client)["id"])
    drafts = [create(client, project_id, kind) for kind in ("CHARACTER", "SCENE", "PROP", "STYLE")]
    locked = create(client, project_id, "SCENE")
    locked_version = create(client, project_id, "PROP")
    music = create(client, project_id, "MUSIC")
    archived = archive(client, create(client, project_id, "PROP")).json()
    trashed = create(client, project_id, "STYLE")
    trash = f"/api/v1/projects/{project_id}/media-trash"
    assert client.post(trash + "/asset/" + trashed["id"]).status_code == 200

    viewer = register(client, "viewer@example.com")
    with client.app.state.session_factory.begin() as db:
        db.add(
            ProjectMember(
                project_id=UUID(project_id), user_id=UUID(viewer["user"]["id"]), role="viewer"
            )
        )
        db.get(VisualAsset, UUID(locked["id"])).status = "LOCKED"
        db.add(
            AssetVersion(
                asset_id=UUID(locked_version["id"]),
                version_no=1,
                object_key="locked/image",
                checksum="b" * 64,
                created_by="test",
                status="LOCKED",
            )
        )
        media = [
            make_asset(db, project_id, kind)
            for kind in ("SHOT_IMAGE", "IMAGE", "VIDEO", "AUDIO", "SUBTITLE")
        ]
        excluded = [
            make_asset(db, project_id, kind)
            for kind in ("SCRIPT", "STORYBOARD", "RENDER", "SHOT_PREVIEW")
        ]
        reference = make_asset(db, project_id, "CHARACTER")
        version_id = UUID(reference["asset_version_id"])
        db.get(VisualAsset, UUID(reference["asset_id"])).current_version_id = version_id
        version = db.get(AssetVersion, version_id)
        before = {col.name: getattr(version, col.name) for col in version.__table__.columns}

    counts = {
        "CHARACTER": 2,
        "SCENE": 1,
        "PROP": 2,
        "STYLE": 1,
        "SHOT_IMAGE": 1,
        "IMAGE": 1,
        "VIDEO": 1,
        "AUDIO": 1,
        "SUBTITLE": 1,
        "STORYBOARD": 0,
    }
    assert client.get(bulk).json() == {
        "archivable_count": 11,
        "locked_count": 2,
        "by_type": counts,
    }
    assert client.post(bulk).status_code == 403
    client.headers["Authorization"] = "Bearer " + owner["access_token"]
    assert archived["id"] in client.get(canvas).text
    result = {"archived_count": 11, "locked_count": 2}
    assert client.post(bulk).json() == result
    assert client.get(bulk).json() == {
        "archivable_count": 0,
        "locked_count": 2,
        "by_type": dict.fromkeys(counts, 0),
    }
    assert client.post(bulk).json() == {"archived_count": 0, "locked_count": 2}

    entries = {entry["asset_id"]: entry["id"] for entry in client.get(trash).json()}
    assert set(entries) == {row["id"] for row in [*drafts, archived, trashed]} | {
        row["asset_id"] for row in [reference, *media]
    }
    assert {row["id"] for row in client.get(url).json()} == {locked["id"], locked_version["id"]}
    graph = client.get(canvas)
    assert graph.status_code == 200
    assert not any(asset_id in graph.text for asset_id in entries)
    assert all(row["id"] in graph.text for row in [locked, locked_version, music])
    with client.app.state.session_factory() as db:
        for row in [*excluded, *media]:
            assert db.get(VisualAsset, UUID(row["asset_id"])).status == "APPROVED"
    for row in (music, archived, trashed, other):
        assert client.get(path(row["project_id"]) + "/" + row["id"]).json() == row
    assert client.get(url + "/" + locked["id"]).json()["status"] == "LOCKED"
    expected = {UUID(row["id"]): "DRAFT" for row in drafts}
    expected[UUID(reference["asset_id"])] = "APPROVED"
    with client.app.state.session_factory() as db:
        for asset_id, prior in expected.items():
            asset = db.get(VisualAsset, asset_id)
            assert (asset.status, asset.archived_from_status, asset.revision) == (
                "ARCHIVED",
                prior,
                1,
            )
        version = db.get(AssetVersion, version_id)
        assert {col.name: getattr(version, col.name) for col in version.__table__.columns} == before
        events = db.scalars(
            select(AuditEvent).where(AuditEvent.project_id == UUID(project_id))
        ).all()
        assert [
            (event.resource_id, event.details_json)
            for event in events
            if event.action == "asset.bulk_archived"
        ] == [(UUID(project_id), result)]
        assert {
            event.resource_id: event.details_json
            for event in events
            if event.action == "asset.archived" and event.details_json.get("bulk")
        } == {asset_id: {"revision": 1, "bulk": True} for asset_id in expected}

    assert client.delete(trash + "/" + entries[reference["asset_id"]]).status_code == 204
    character = client.get(url + "/" + reference["asset_id"]).json()
    restored = archive(client, character, False).json()
    assert restored["status"] == "APPROVED" and restored["revision"] == 2
    assert restored["current_version_id"] == reference["asset_version_id"]
    assert (
        client.patch(f"/api/v1/projects/{project_id}", json={"archived": True}).status_code == 200
    )
    assert client.post(bulk).status_code == 409


def active_run(db, episode, status, workflow_type="storyboard"):
    run = WorkflowRun(
        episode_id=UUID(episode["id"]),
        workflow_type=workflow_type,
        status=status,
        trace_id=uuid4().hex,
        idempotency_key=uuid4().hex,
        request_fingerprint="a" * 64,
        input_json={},
    )
    db.add(run)
    db.flush()
    return run


def seed_storyboards(client, episode, statuses, *, queued_version=None):
    script = save_script(client, episode)
    content = board_content(script)
    shot = content["shots"][0]
    boards = {}
    with client.app.state.session_factory.begin() as db:
        for number, status in enumerate(statuses, 1):
            board = Storyboard(
                episode_id=UUID(episode["id"]),
                script_version_id=UUID(script["id"]),
                version_no=number,
                run_id=active_run(db, episode, "QUEUED").id if number == queued_version else None,
                content_json=content,
                status=status,
            )
            db.add(board)
            db.flush()
            row = Shot(
                storyboard_id=board.id,
                shot_no=shot["shot_no"],
                duration_ms=shot["duration_ms"],
                description=shot["visual_description"],
                content_json=shot,
            )
            db.add(row)
            db.flush()
            if number > 1:  # Also exercise a board without a registry version.
                register_content(db, board, "service-owner")
            boards[board.id] = row.id
    return boards


def test_bulk_archive_clears_superseded_storyboards_and_keeps_latest(client, episode):
    project = f"/api/v1/projects/{episode['project_id']}"
    bulk = project + "/assets/archive-all"
    trash = project + "/media-trash"
    second = client.post(project + "/episodes", json={"episode_no": 2, "title": "归途"}).json()
    shots = seed_storyboards(client, episode, ["APPROVED"] * 3)
    first, middle, latest = shots
    other = seed_storyboards(client, second, ["APPROVED"])

    def check_visible(ep, expected):
        url = f"/api/v1/episodes/{ep['id']}"
        assert {row["id"] for row in client.get(url + "/storyboards").json()} == {
            str(board) for board in expected
        }
        graph = client.get(url + "/canvas").json()
        assert {
            node["id"] for node in graph["nodes"] if node["kind"] in ("storyboard", "shot")
        } == {
            *(f"storyboard:{board}" for board in expected),
            *(f"shot:{shot}" for shot in expected.values()),
        }
        assert {
            edge["source"] for edge in graph["edges"] if edge["target"].startswith("shot:")
        } == {f"storyboard:{board}" for board in expected}

    check_visible(episode, shots)
    preview = client.get(bulk).json()
    assert preview["archivable_count"] == preview["by_type"]["STORYBOARD"] == 2
    assert client.post(bulk).json() == {"archived_count": 2, "locked_count": 0}
    assert client.get(bulk).json()["by_type"]["STORYBOARD"] == 0
    check_visible(episode, {latest: shots[latest]})
    check_visible(second, other)
    with client.app.state.session_factory() as db:
        entries = {row.version_id: row.id for row in db.scalars(select(MediaTrash))}
        assert set(entries) == {first, middle}
        assert all(row.asset_id is None for row in db.scalars(select(MediaTrash)))
        assert len({db.get(AssetVersion, board).asset_id for board in shots}) == 1
        assert db.scalar(select(AuditEvent).where(AuditEvent.action == "asset.bulk_archived"))
        assert {
            event.resource_id: event.details_json
            for event in db.scalars(select(AuditEvent).where(AuditEvent.action == "media.trashed"))
        } == dict.fromkeys(entries, {"kind": "version", "bulk": True})
    assert client.delete(f"{trash}/{entries[first]}").status_code == 204
    assert client.post(trash + "/purge").json()["purged_entries"] == 1
    check_visible(episode, {first: shots[first], latest: shots[latest]})
    exact = client.get(f"/api/v1/episodes/{episode['id']}/shots", params={"storyboard_id": middle})
    assert [row["id"] for row in exact.json()] == [str(shots[middle])]
    with client.app.state.session_factory() as db:
        assert db.get(MediaTrash, entries[middle]).purged_at is not None
        for board, shot in shots.items():
            assert db.get(Storyboard, board) is not None
            assert db.get(Shot, shot).storyboard_id == board


def test_bulk_archive_protects_approved_locked_and_active_storyboards(client, episode):
    bulk = path(episode["project_id"]) + "/archive-all"
    shots = seed_storyboards(
        client, episode, ["LOCKED"] + ["APPROVED"] * 5 + ["READY_FOR_REVIEW"], queued_version=5
    )
    _, registered, review, producing, _, approved, draft = shots
    with client.app.state.session_factory.begin() as db:
        db.get(AssetVersion, registered).status = "LOCKED"
        review_run = active_run(db, episode, "WAITING_REVIEW")
        review_run.pending_review = {"resource_type": "storyboard", "version_id": str(review)}
        producer = active_run(db, episode, "RUNNING", workflow_type="producer")
        set_progress(db, producer, "SHOTS", storyboard_id=str(producing))
    preview = client.get(bulk).json()
    assert preview["locked_count"] == 2
    assert preview["by_type"]["STORYBOARD"] == 1
    assert client.post(bulk).json() == {"archived_count": 1, "locked_count": 2}
    with client.app.state.session_factory() as db:
        assert list(db.scalars(select(MediaTrash.version_id))) == [draft]
    visible = client.get(f"/api/v1/episodes/{episode['id']}/storyboards").json()
    assert visible[0]["id"] == str(approved)
    assert {UUID(row["id"]) for row in visible} == set(shots) - {draft}


def test_locked_asset_cannot_be_renamed_or_archived_and_legacy_types_stay_untouched(
    client, episode
):
    with client.app.state.session_factory.begin() as db:
        reference = make_asset(db, episode["project_id"], "CHARACTER")
        db.get(VisualAsset, UUID(reference["asset_id"])).status = "LOCKED"
        other = make_asset(db, episode["project_id"], "COSTUME")
    url = path(episode["project_id"])
    rows = client.get(url).json()
    assert len(rows) == 1
    assert rename(client, rows[0]).status_code == archive(client, rows[0]).status_code == 409
    assert client.get(url + "/" + other["asset_id"]).status_code == 404
    with client.app.state.session_factory() as db:
        assert db.get(VisualAsset, UUID(other["asset_id"])).asset_type == "COSTUME"


@pytest.mark.legacy_schema
def test_migration_round_trip_preserves_existing_assets_and_guards_revision(
    client, episode, migrated
):
    # Use historical data so this ASSET-01 downgrade remains legal.
    with client.app.state.session_factory.begin() as db:
        legacy = VisualAsset(project_id=UUID(episode["project_id"]), asset_type="PROP", name="旧灯")
        db.add(legacy)
        db.flush()
        legacy_id = legacy.id
    row = client.get(path(episode["project_id"]) + "/" + str(legacy_id)).json()
    with client.app.state.session_factory.begin() as db:
        reference = make_asset(db, episode["project_id"], "CHARACTER")
        media = db.get(VisualAsset, UUID(reference["asset_id"]))
        media.current_version_id = UUID(reference["asset_version_id"])
        media.lock_version = 9
        db.flush()
        db.refresh(media)
        before = {
            cls: {column.name: getattr(item, column.name) for column in item.__table__.columns}
            for cls, item in (
                (VisualAsset, media),
                (AssetVersion, db.get(AssetVersion, media.current_version_id)),
            )
        }
    command.downgrade(migrated, "0011")
    command.upgrade(migrated, "0018")
    with client.app.state.session_factory() as db:
        for cls, values in before.items():
            item = db.get(cls, values["id"])
            assert {
                column.name: getattr(item, column.name) for column in item.__table__.columns
            } == values
    assert client.get(path(row["project_id"]) + "/" + row["id"]).json() == row
    assert rename(client, row).status_code == 200
    with pytest.raises(RuntimeError, match="Asset directory history exists"):
        command.downgrade(migrated, "0011")
    command.upgrade(migrated, "0018")
    assert client.get(path(row["project_id"]) + "/" + row["id"]).json()["revision"] == 1
    # Verify the current schema after the historical preservation assertions.
    command.upgrade(migrated, "head")
    command.check(migrated)


def test_offline_downgrade_requires_preservation_check(migrated):
    config = Config(migrated.config_file_name, output_buffer=StringIO())
    config.attributes["database_url"] = "postgresql+psycopg://unused:unused@localhost/unused"
    with pytest.raises(RuntimeError, match="online preservation check"):
        command.downgrade(config, "0012:0011", sql=True)


@pytest.mark.parametrize("mutation", [rename, archive])
def test_concurrent_directory_updates_have_one_winner_on_postgres(
    client, episode, settings, mutation
):
    if not settings.database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL row locking is verified in the dedicated CI database")
    row = create(client, episode["project_id"])
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(rename, client, row), executor.submit(mutation, client, row)]
        responses = [future.result() for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert client.get(path(row["project_id"]) + "/" + row["id"]).json()["revision"] == 1


def test_negative_directory_revision_rejected_by_database(client, episode):
    row = create(client, episode["project_id"])
    with pytest.raises(IntegrityError), client.app.state.session_factory.begin() as db:
        db.get(VisualAsset, UUID(row["id"])).revision = -1
    assert client.get(path(row["project_id"]) + "/" + row["id"]).json() == row
