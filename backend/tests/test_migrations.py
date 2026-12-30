from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from sqlalchemy import delete, inspect, select
from test_asset_versions import image_bytes
from test_audio_production import wave_bytes
from test_audio_tts import create_ok
from test_audio_tts import tts_case as tts_case
from test_generation_candidates import OutputFake, candidates, generate, ingest
from test_generation_delivery import deliver
from test_generation_video_inputs import video_case as video_case
from test_native_media_integration import attempt_for, provider_for
from test_video_candidates import finish_video, video_bytes
from test_video_candidates import formal_video_case as formal_video_case

from app.application import generation_artifacts, video_candidates
from app.application.generation_imports import publish_import
from app.application.generation_leases import utc
from app.core.errors import DomainError
from app.persistence.base import Base
from app.persistence.generation import GenerationAttempt, GenerationJob
from app.persistence.generation_candidates import GenerationMediaImport
from app.persistence.models import GenerationMediaArtifact, Project, VersionBinding, WorkflowRun
from app.persistence.session import build_engine
from app.providers.media_outputs import MediaOutput


def test_migration_round_trip(settings, migrated):
    engine = build_engine(settings)
    assert set(Base.metadata.tables) <= set(inspect(engine).get_table_names())
    command.check(migrated)
    command.downgrade(migrated, "base")
    remaining = set(inspect(engine).get_table_names())
    assert not (set(Base.metadata.tables) & remaining)
    assert "alembic_version" in remaining
    command.upgrade(migrated, "head")
    command.check(migrated)
    engine.dispose()


def test_media_import_upgrade_queues_only_pending_image_receipts(client, episode, migrated):
    project_id = episode["project_id"]
    job, partial = generate(client, project_id, count=2)
    with pytest.raises(DomainError, match="download unavailable"):
        ingest(
            client,
            partial,
            OutputFake(
                [
                    MediaOutput(image_bytes(), "image/png"),
                    DomainError("MEDIA_DOWNLOAD_FAILED", "download unavailable", 502),
                ]
            ),
        )
    existing = candidates(client, project_id, job)
    assert len(existing) == 1 and existing[0]["asset_version_id"] is not None
    rejected_job, rejected = generate(client, project_id)
    assert ingest(client, rejected, OutputFake([MediaOutput(b"broken", "image/png")])) == 1
    rejected_candidates = candidates(client, project_id, rejected_job)
    assert rejected_candidates[0]["error_code"] == "MEDIA_OUTPUT_INVALID"
    cancelled, _ = generate(client, project_id)
    cleared, _ = generate(client, project_id)

    factory = client.app.state.session_factory
    with factory.begin() as db:
        db.execute(delete(GenerationMediaImport))
        receipt = db.get(GenerationAttempt, partial)
        finished_at, original_result = receipt.finished_at, receipt.result_json
        db.get(GenerationJob, UUID(cancelled["id"])).cancel_requested_at = finished_at
        db.get(GenerationJob, UUID(cleared["id"])).locally_cleared_at = finished_at
        db.get(Project, UUID(project_id)).archived = True
    command.downgrade(migrated, "0076")
    command.upgrade(migrated, "head")

    with factory() as db:
        [row] = list(db.scalars(select(GenerationMediaImport)))
        assert (row.attempt_id, row.state, row.executions) == (partial, "QUEUED", 0)
        assert utc(row.ready_at) == utc(finished_at)
        assert row.token is row.lease_until is row.error_code is None
        assert db.get(GenerationAttempt, partial).result_json == original_result
    with pytest.raises(RuntimeError, match="discard persisted local media import outcomes"):
        command.downgrade(migrated, "0076")

    messages = []

    def capture(attempt_id, token):
        messages.append((attempt_id, token))

    publish_import(factory, capture)
    assert messages == []
    with factory.begin() as db:
        db.get(Project, UUID(project_id)).archived = False
    publish_import(factory, capture)
    assert [attempt for attempt, _ in messages] == [partial]
    assert candidates(client, project_id, job) == existing
    assert candidates(client, project_id, rejected_job) == rejected_candidates


@pytest.mark.parametrize("stage", ["audio_artifact", "audio_registration", "video_candidate"])
def test_media_import_upgrade_resumes_native_artifact_work(
    client, settings, migrated, monkeypatch, request, stage
):
    factory = client.app.state.session_factory
    if stage == "video_candidate":
        case = request.getfixturevalue("formal_video_case")
        _, attempt_id, provider = finish_video(client, settings, case, video_bytes())
        monkeypatch.setattr(video_candidates, "import_video_candidates", lambda *args, **kwargs: 0)
    else:
        case = request.getfixturevalue("tts_case")
        _, job = create_ok(client, case)
        provider = provider_for(
            client,
            settings,
            job,
            lambda _: httpx.Response(
                200, content=wave_bytes(), headers={"content-type": "audio/wav"}
            ),
        )
        assert deliver(client, job, provider) == "SUCCEEDED"
        attempt_id = attempt_for(client, job)
        if stage == "audio_registration":
            run_id = uuid4()
            with factory.begin() as db:
                db.add(
                    WorkflowRun(
                        id=run_id,
                        episode_id=UUID(case["episode"]["id"]),
                        workflow_type="producer",
                        status="RUNNING",
                        trace_id=str(run_id),
                        idempotency_key=str(run_id),
                        request_fingerprint="a" * 64,
                        input_json={"short_drama": True},
                    )
                )
                db.add(
                    VersionBinding(
                        project_id=UUID(case["pid"]),
                        resource_type="SHORT_DRAMA_MEDIA_JOB",
                        resource_id=UUID(job["id"]),
                        snapshot_json={"run_id": str(run_id)},
                    )
                )

    if stage != "audio_artifact":
        assert generation_artifacts.import_attempt(factory, settings, attempt_id, provider) == 1
    with factory.begin() as db:
        db.execute(delete(GenerationMediaImport))
        artifact = db.scalar(select(GenerationMediaArtifact.id))
        assert (artifact is None) == (stage == "audio_artifact")
    command.downgrade(migrated, "0076")
    command.upgrade(migrated, "head")

    with factory() as db:
        [row] = list(db.scalars(select(GenerationMediaImport)))
        assert (row.attempt_id, row.state, row.executions) == (attempt_id, "QUEUED", 0)
        assert db.scalar(select(GenerationMediaArtifact.id)) == artifact


def test_production_rejects_insecure_settings():
    from app.core.config import Settings

    with pytest.raises(ValueError):
        Settings(_env_file=None, environment="production")


def test_postgres_offline_sql_contains_circular_fk(monkeypatch, tmp_path):
    from io import StringIO

    from alembic.config import Config

    # 配置与迁移路径绑定 backend，而不是调用者的工作目录。
    monkeypatch.chdir(tmp_path)
    output = StringIO()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output)
    config.attributes["database_url"] = "postgresql+psycopg://unused:unused@localhost/unused"
    command.upgrade(config, "0025", sql=True)
    sql = output.getvalue()
    assert "ALTER TABLE visual_assets ADD CONSTRAINT" in sql
    assert "JSONB" in sql
    assert "TIMESTAMP WITH TIME ZONE" in sql
    with pytest.raises(RuntimeError, match="online verified object copies"):
        command.upgrade(config, "0025:0026", sql=True)


def test_upgrade_preserves_0001_rows_and_backfills_new_columns(database_settings):
    from datetime import UTC, datetime
    from uuid import uuid4

    from alembic.config import Config
    from sqlalchemy import MetaData, select

    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.attributes["database_url"] = database_settings.database_url
    command.upgrade(config, "0001")
    engine = build_engine(database_settings)
    original = MetaData()
    original.reflect(engine)
    project_id, asset_id, version_id = (uuid4() for _ in range(3))

    def key(value):
        return value if engine.dialect.name == "postgresql" else value.hex

    stamp = {"created_at": datetime.now(UTC), "updated_at": datetime.now(UTC)}
    with engine.begin() as db:
        db.execute(
            original.tables["projects"]
            .insert()
            .values(
                id=key(project_id),
                name="旧项目",
                owner_id="service-owner",
                style_guide={},
                output_profile={},
                budget_limit=0,
                **stamp,
            )
        )
        db.execute(
            original.tables["visual_assets"]
            .insert()
            .values(
                id=key(asset_id),
                project_id=key(project_id),
                asset_type="CHARACTER",
                name="旧角色",
                status="DRAFT",
                lock_version=0,
                **stamp,
            )
        )
        db.execute(
            original.tables["asset_versions"]
            .insert()
            .values(
                id=key(version_id),
                asset_id=key(asset_id),
                version_no=1,
                object_key="old/reference.png",
                checksum="a" * 64,
                metadata_json={},
                created_by="service-owner",
                **stamp,
            )
        )
    command.upgrade(config, "head")
    current = MetaData()
    current.reflect(engine)
    with engine.connect() as db:
        project = db.execute(select(current.tables["projects"])).mappings().one()
        version = db.execute(select(current.tables["asset_versions"])).mappings().one()
        assert project["name"] == "旧项目" and project["archived"] is False
        assert version["object_key"] == "old/reference.png"
        assert version["status"] == "DRAFT" and version["stale"] is False
    command.check(config)
    engine.dispose()


@pytest.mark.legacy_schema
@pytest.mark.parametrize("revision", ["0002", "head"])
def test_downgrade_refuses_to_discard_manual_content(client, episode, migrated, revision):
    from sqlalchemy import text

    from app.providers.text import MockTextProvider

    response = client.post(
        f"/api/v1/episodes/{episode['id']}/scripts",
        json={
            "expected_version_no": 0,
            "content": MockTextProvider().script("故事", {}).model_dump(),
        },
    )
    assert response.status_code == 201
    # Seed on the schema-compatible pre-guard revision, then exercise older DDL.
    command.downgrade(migrated, "0018" if revision == "head" else revision)
    engine = client.app.state.engine
    tables_before = set(inspect(engine).get_table_names())
    with engine.connect() as db:
        revision_before = db.scalar(text("SELECT version_num FROM alembic_version"))

    with pytest.raises(RuntimeError, match="无法无损降级"):
        command.downgrade(migrated, "0001")
    # Both backends roll back the complete command, including earlier DDL steps.
    with engine.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == revision_before
    assert set(inspect(engine).get_table_names()) == tables_before
    # Restore head before reading through the current application model.
    command.upgrade(migrated, "0018")
    assert (
        client.get(f"/api/v1/episodes/{episode['id']}/scripts").json()[0]["id"]
        == response.json()["id"]
    )
