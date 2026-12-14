"""Render streaming and reversible catalogue operations against isolated project data."""

from uuid import UUID

import pytest
from sqlalchemy import select
from test_asset_versions import save, versions
from test_assets import create, path
from test_generation_candidates import candidates, generate, ingest
from test_render_deliveries import (
    delivery_case,
    history_url,
    job_case,
    movie_bytes,
    render_case,
    review_case,
    s3_delivery_case,
    timeline_case,
    transfer_setup,
    viewer,
)

from app.application.render_playback import BLOCK, playback_index, verified_parts
from app.core.errors import DomainError
from app.domain.versions import RENDER_PLAYBACK
from app.persistence.models import VersionBinding, VisualAsset
from app.storage.objects import ObjectStorage

__all__ = [
    "delivery_case",
    "job_case",
    "render_case",
    "review_case",
    "s3_delivery_case",
    "timeline_case",
    "transfer_setup",
]


@pytest.mark.parametrize(
    ("storage", "historical"), [("local", False), ("s3", False), ("local", True)]
)
def test_reversible_delivery_and_range_playback(
    client, episode, storage, historical, request, monkeypatch
):
    if historical:
        monkeypatch.setattr("app.application.render_execution.save_index", lambda *args: None)
    if storage == "s3":
        request.getfixturevalue("s3_delivery_case")
    _, _, delivery = request.getfixturevalue("delivery_case")
    index = select(VersionBinding).where(VersionBinding.resource_type == RENDER_PLAYBACK)
    with client.app.state.session_factory() as db:
        assert (db.scalar(index) is None) is historical
    raw = movie_bytes(client, delivery)
    assert 0 < raw.index(b"moov") < raw.index(b"mdat")
    project = f"/api/v1/projects/{episode['project_id']}"
    trash = project + "/media-trash"
    remove = trash + "/version/" + delivery["asset_version_id"]
    root = history_url(episode)
    url = root + f"/{delivery['id']}/playback"
    owner, member = viewer(client, episode)
    assert client.post(remove).status_code == 403
    assert client.get(url).status_code == 401
    grant = client.post(url)
    assert grant.status_code == 200 and grant.json()["sha256"] == delivery["sha256"]
    assert "HttpOnly" in grant.headers["set-cookie"]
    for value, start, end in [
        ("0-31", 0, 32),
        ("-8", len(raw) - 8, len(raw)),
        ("42-", 42, len(raw)),
    ]:
        part = client.get(url, headers={"Range": "bytes=" + value})
        assert part.status_code == 206, part.text[:130]
        assert part.headers["content-range"] == f"bytes {start}-{end - 1}/{len(raw)}"
        assert part.content == raw[start:end]
    for value in ["-0", "20-10", "0-3,5-7", f"{len(raw)}-"]:
        assert client.get(url, headers={"Range": "bytes=" + value}).status_code == 416
    with client.app.state.session_factory.begin() as db:
        assert db.scalars(index).one() is not None
    assert client.get(url).content == raw
    client.headers["Authorization"] = owner
    removal = client.post(remove)
    assert removal.status_code == 200, removal.text
    assert client.post(remove).json()["id"] == removal.json()["id"]
    assert client.get(root).json() == []
    assert client.get(url).status_code == 404
    assert client.get(trash).json() == [removal.json()]
    assert client.delete(trash + "/" + removal.json()["id"]).status_code == 204
    assert client.get(root + "/" + delivery["id"]).json() == delivery
    assert client.get(url).content == raw
    assert client.delete(project + "/members/" + member["user"]["id"]).status_code == 204
    assert client.get(url).status_code == 404


def test_catalogue_preserves_referenced_versions_and_filters_before_pagination(client, episode):
    project = episode["project_id"]
    trash = f"/api/v1/projects/{project}/media-trash"
    canvas = f"/api/v1/episodes/{episode['id']}/canvas"
    asset = create(client, project, "SCENE")
    version = save(client, asset)
    job, attempt = generate(client, project, count=2)
    assert ingest(client, attempt) == 2
    first, second = candidates(client, project, job)
    removed = client.post(trash + "/version/" + first["asset_version_id"]).json()
    assert candidates(client, project, job) == [second]
    assert first["asset_version_id"] not in client.get(canvas).text
    references = f"/api/v1/projects/{project}/reference-images"
    assert version["id"] in client.get(references).text
    directory = client.post(trash + "/asset/" + asset["id"]).json()
    assert version["id"] not in client.get(references).text
    assert client.get(path(project)).json() == []
    assert client.get(versions(asset)).json() == []
    assert client.get(versions(asset) + "/" + version["id"]).json() == version
    assert version["id"] not in client.get(canvas).text
    for item in (removed, directory):
        assert client.delete(trash + "/" + item["id"]).status_code == 204
    assert first["asset_version_id"] in client.get(canvas).text
    assert client.get(versions(asset)).json() == [version]
    with client.app.state.session_factory.begin() as db:
        db.get(VisualAsset, UUID(asset["id"])).current_version_id = UUID(version["id"])
    assert client.post(trash + "/version/" + version["id"]).status_code == 409
    assert client.post(trash + "/asset/" + asset["id"]).status_code == 409


def test_cross_block_reads_verify_before_releasing_bytes(settings):
    store = ObjectStorage(settings)
    data = b"a" * BLOCK + b"end"
    store.put("part.mp4", data, "video/mp4")
    index = playback_index(data)
    assert (
        b"".join(verified_parts(store, "part.mp4", len(data), index, BLOCK - 2, BLOCK + 2))
        == b"aaen"
    )
    store.path("part.mp4").write_bytes(data[:-1] + b"!")
    with pytest.raises(DomainError):
        list(verified_parts(store, "part.mp4", len(data), index, BLOCK, len(data)))
