import os
import socket
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, text

from app.core.config import Settings
from app.main import create_app


def pytest_addoption(parser):
    parser.addoption(
        "--ci-database-only",
        action="store_true",
        help="Run only the second database pass of a full CI matrix",
    )


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--ci-database-only"):
        return
    # Both direct migrations and transitive users of client/episode need a database.
    # Pure provider and storage fixtures only need settings and temporary files.
    database, independent = [], []
    for item in items:
        if "database_settings" in item.fixturenames:
            database.append(item)
        else:
            independent.append(item)
    config.hook.pytest_deselected(items=independent)
    items[:] = database


@pytest.fixture(autouse=True)
def mock_speech_catalog_http(request, monkeypatch):
    from speech_catalog_support import catalog_response

    from app.providers.speech_catalogs import _public_document

    if request.path.name == "test_audio_tts_live.py":
        yield
        return
    _public_document.cache_clear()
    monkeypatch.setattr(
        "app.providers.speech_catalogs.PublicHTTPTransport",
        lambda _timeout, **_kwargs: httpx.MockTransport(catalog_response),
    )
    try:
        yield
    finally:
        _public_document.cache_clear()


@pytest.fixture(scope="session")
def pi_server():
    from app.application.harness_client import local_harness_runtime

    config = Settings(_env_file=None, environment="test", provider="mock")
    app = create_app(config)
    app.state.session_factory = None
    app.state.settings = config
    with local_harness_runtime(app, config) as harness:
        yield app, harness.url


@pytest.fixture
def stub_llm(settings, monkeypatch, pi_server):
    from text_service_support import serve_provider

    from app.application import harness_gateway
    from app.persistence.session import build_engine, session_factory
    from app.providers import model_capability_probe

    app, url = pi_server
    engine = build_engine(settings)
    app.state.settings = settings
    app.state.session_factory = session_factory(engine, settings)
    monkeypatch.setattr(settings, "pi_harness_url", url)
    if not settings.llm_api_key.get_secret_value():
        monkeypatch.setattr(settings, "llm_api_key", SecretStr("synthetic-llm-fixture-key"))
    original = harness_gateway.connection
    with serve_provider() as server:
        monkeypatch.setattr(settings, "llm_base_url", server.url + "/v1")

        def route(selected, cap, saved):
            if not hasattr(server, "handler"):
                return original(selected, cap, saved)
            wire = original(selected, cap, saved)
            from urllib.parse import urlsplit

            server.route = wire["baseUrl"]
            wire.update(baseUrl=server.url + urlsplit(server.route).path, savedEndpoint=True)
            return wire

        monkeypatch.setattr(harness_gateway, "connection", route)
        monkeypatch.setattr(model_capability_probe, "connection", route)

        def respond(handler):
            server.handler = handler
            return server

        yield respond
    engine.dispose()


@contextmanager
def serve_asgi(app):
    """Exercise the production streaming ASGI app over a real loopback connection."""
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started, "Isolated ASGI service failed to start"
            yield address
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "Isolated ASGI service failed to stop"


@pytest.fixture
def gateway_server(client):
    import httpx

    from app.file_gateway import GatewaySettings, create_gateway

    with ExitStack() as stack:

        def start(settings):
            app = create_gateway(
                GatewaySettings(
                    environment="test",
                    file_gateway_api_url="http://test-api",
                    s3_endpoint_url=settings.s3_endpoint_url,
                    file_gateway_secret=settings.file_gateway_secret,
                ),
                authorization_transport=httpx.ASGITransport(app=client.app),
            )
            address = stack.enter_context(serve_asgi(app))
            settings.file_transfer_base_url = address + "/file-transfers"
            return address

        yield start


@pytest.fixture(autouse=True)
def historical_content_registry(request, monkeypatch):
    """0018 seeds predate the DAG registry; activate it once guards reach head.

    Only explicit historical-schema fixtures use this adapter. All ordinary
    API/workflow tests exercise the real current workflow writes without patches.
    """
    if request.node.get_closest_marker("legacy_schema") is None:
        return
    import legacy_outbox
    import legacy_story_sources

    from app.api import rights
    from app.api import story_sources as source_api
    from app.application import (
        commands,
        script_rewrite,
        story_analysis,
        story_outline,
        story_sources,
    )

    # These explicit historical seeds use the old workflow-only table. Once at
    # head this writer still creates valid workflow messages; stage messages use
    # their real current model and are never hidden from ordinary tests.
    for module in (commands, script_rewrite, story_analysis, story_outline):
        monkeypatch.setattr(module, "OutboxEvent", legacy_outbox.OutboxEvent)

    # Explicit historical-schema fixtures exercise the frozen database writer.
    # Ordinary/current-schema tests always use real private objects and current code.
    for module in (source_api, rights, commands, story_analysis, story_outline, story_sources):
        if hasattr(module, "StorySource"):
            monkeypatch.setattr(module, "StorySource", legacy_story_sources.StorySource)
        if hasattr(module, "source_text"):
            monkeypatch.setattr(module, "source_text", lambda db, settings, row: row.text)
    monkeypatch.setattr(source_api, "source_original", lambda db, settings, row: row.raw_bytes)
    monkeypatch.setattr(source_api, "save_source", legacy_story_sources.save_source)
    monkeypatch.setattr(story_sources, "save_source", legacy_story_sources.save_source)
    if hasattr(request.module, "StorySource"):
        monkeypatch.setattr(request.module, "StorySource", legacy_story_sources.StorySource)
    from app.api import asset_versions, assets, content
    from app.application import artifacts, content_dependencies, dependencies

    def after_migration(function, table="dependency_invalidations"):
        def seeded(db, *args, **kwargs):
            if inspect(db.get_bind()).has_table(table):
                return function(db, *args, **kwargs)
            return None

        return seeded

    # These fixtures seed asset history before 0078 introduced catalogue removals.
    for module in (assets, asset_versions, dependencies):
        monkeypatch.setattr(
            module,
            "require_in_catalogue",
            after_migration(module.require_in_catalogue, "media_trash"),
        )

    from app.application import production_events, production_versions

    original_enqueue_text = production_events.enqueue_text

    def current_stage_events(db, *args, **kwargs):
        if inspect(db.get_bind()).has_table("production_events"):
            return original_enqueue_text(db, *args, **kwargs)
        return None

    # Historical seeds predate stage notifications; current-schema tests never skip them.
    monkeypatch.setattr(production_events, "enqueue_text", current_stage_events)

    from app.application import human_reviews, text_reviews

    def current_reviews(function, *, missing=None):
        def wrapped(db, *args, **kwargs):
            if inspect(db.get_bind()).has_table("human_review_requests"):
                return function(db, *args, **kwargs)
            return missing

        return wrapped

    # Explicit 0018 seeds have no unified journal. Ordinary/current-schema tests
    # always execute the real request/decision/resume services.
    from app.application import workflow_machine

    for module, name in (
        (workflow_machine, "verify_text_handoff"),
        (text_reviews, "pause_for_run"),
        (text_reviews, "pause_for_content"),
        (human_reviews, "record_resume"),
        (text_reviews, "record_resume"),
        (content, "pause_for_content"),
    ):
        monkeypatch.setattr(module, name, current_reviews(getattr(module, name)))
    original_prepare = text_reviews.prepare_text_decision

    def historical_decision(db, artifact, actor, decision, comment, impact_digest):
        if inspect(db.get_bind()).has_table("human_review_requests"):
            return original_prepare(db, artifact, actor, decision, comment, impact_digest)
        from types import SimpleNamespace

        # Only explicit pre-journal fixtures use this unpersisted contract adapter.
        return None, SimpleNamespace(
            decision_json={
                "version_id": str(artifact.id),
                "request_sha256": "0" * 64,
                "decision": decision,
                "comment": comment,
                "impact_digest": impact_digest,
            }
        )

    monkeypatch.setattr(text_reviews, "prepare_text_decision", historical_decision)

    def current_versions(function):
        def wrapped(db, *args, **kwargs):
            if function.__name__ == "capture_text" and not inspect(db.get_bind()).has_table(
                "generation_budget_policies"
            ):
                return None
            if inspect(db.get_bind()).has_table("production_versions"):
                return function(db, *args, **kwargs)
            return None

        return wrapped

    for name in ("capture_text", "capture_media", "bind_output"):
        monkeypatch.setattr(
            production_versions, name, current_versions(getattr(production_versions, name))
        )
    from app.application import context_snapshots, runtime

    original_contexts = context_snapshots.read_contexts

    def legacy_contexts(db, *args, **kwargs):
        if inspect(db.get_bind()).has_table("version_bindings"):
            return original_contexts(db, *args, **kwargs)
        return {}

    monkeypatch.setattr(context_snapshots, "read_contexts", legacy_contexts)
    monkeypatch.setattr(runtime, "read_contexts", legacy_contexts)

    original_settings = runtime.text_settings

    def legacy_settings(db, project_id, run, settings):
        if inspect(db.get_bind()).has_table("production_versions"):
            return original_settings(db, project_id, run, settings)
        return settings

    monkeypatch.setattr(runtime, "text_settings", legacy_settings)

    # Frozen pre-0040 writers have no gateway ledger. Once upgraded, the same
    # historical records use the real admission/ledger with no production bypass.
    from app.application import gateway_text

    original_gateway_call = gateway_text.invoke_text

    def legacy_gateway_call(provider, stage, data, call):
        from sqlalchemy import create_engine

        # Read the active fixture configuration without touching a business DB.
        configuration = request.getfixturevalue("settings")
        engine = create_engine(configuration.database_url)
        try:
            installed = inspect(engine).has_table("model_gateway_calls")
        finally:
            engine.dispose()
        return original_gateway_call(provider, stage, data, call) if installed else call()

    monkeypatch.setattr(gateway_text, "invoke_text", legacy_gateway_call)

    from app.application import workflow_contracts
    from app.domain.workflow_contracts import RunUsage

    original_binding = workflow_contracts._binding
    original_usage = workflow_contracts._usage

    def legacy_binding(db, *args, **kwargs):
        if inspect(db.get_bind()).has_table("version_bindings"):
            return original_binding(db, *args, **kwargs)
        return None

    def legacy_usage(db, *args, **kwargs):
        if inspect(db.get_bind()).has_table("model_gateway_calls"):
            return original_usage(db, *args, **kwargs)
        return RunUsage(total_calls=0, calls=[])

    monkeypatch.setattr(workflow_contracts, "_binding", legacy_binding)
    monkeypatch.setattr(workflow_contracts, "_usage", legacy_usage)

    # File receipts first exist at 0022. Keep object and checksum checks on older seeds.
    for name in ("record_asset_file", "require_version_content"):
        monkeypatch.setattr(
            asset_versions, name, after_migration(getattr(asset_versions, name), "stored_files")
        )

    for module, name in (
        (content, "register_content"),
        (text_reviews, "review_registry"),
        (artifacts, "register_content"),
        (content_dependencies, "review_registry"),
    ):
        monkeypatch.setattr(module, name, after_migration(getattr(module, name)))


@pytest.fixture
def settings(tmp_path, request):
    objects = tmp_path / "objects"
    objects.mkdir()
    database_url = f"sqlite:///{(tmp_path / 'business.db').as_posix()}"
    # Configure the URL before any fixture (including model stubs) builds an engine.
    if "database_settings" in request.node.fixturenames and (
        test_url := os.getenv("VERSO_TEST_DATABASE_URL")
    ):
        from sqlalchemy.engine import make_url

        if make_url(test_url).database != "verso_test":
            raise ValueError("集成测试只允许连接名为 verso_test 的专用数据库")
        schema = "verso_test_" + uuid4().hex
        engine = create_engine(test_url)
        with engine.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine.dispose()
        database_url = (
            make_url(test_url)
            .update_query_dict({"options": f"-csearch_path={schema}"})
            .render_as_string(hide_password=False)
        )
    return Settings(
        _env_file=None,
        environment="test",
        database_url=database_url,
        provider="mock",
        api_token="test-token",
        asset_storage_path=objects,
    )


@pytest.fixture
def database_settings(settings, request):
    """Declare an empty isolated database, including tests that migrate it themselves."""
    if "database_settings" not in request.node.fixturenames:
        pytest.fail("Declare database_settings or migrated before accessing the test database")
    return settings


@pytest.fixture(scope="session")
def sqlite_template(tmp_path_factory):
    return tmp_path_factory.mktemp("schema") / "head.db"


@pytest.fixture
def migrated(database_settings, request, sqlite_template):
    settings = database_settings
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.attributes["database_url"] = settings.database_url
    config.attributes["storage_settings"] = settings
    # Seed legacy/corrupt snapshots BEFORE 0019 installs immutability. Tests that
    # inspect a historical schema must reflect it rather than query later columns.
    # This marker is test-only; ordinary business tests always start at head.
    target = "0018" if request.node.get_closest_marker("legacy_schema") else "head"
    if target == "head" and settings.database_url.startswith("sqlite:///"):
        from shutil import copyfile

        database = Path(settings.database_url.removeprefix("sqlite:///"))
        if not sqlite_template.exists():
            command.upgrade(config, target)
            copyfile(database, sqlite_template)
        else:
            copyfile(sqlite_template, database)
    else:
        command.upgrade(config, target)
    if target == "0018":
        from app.persistence.models import WorkflowRun

        engine = create_engine(settings.database_url)
        try:
            columns = {column["name"] for column in inspect(engine).get_columns("workflow_runs")}
            if "agent_state_json" not in columns:
                column_type = WorkflowRun.__table__.c.agent_state_json.type.compile(
                    dialect=engine.dialect
                )
                with engine.begin() as db:
                    db.execute(
                        text(f"ALTER TABLE workflow_runs ADD COLUMN agent_state_json {column_type}")
                    )
        finally:
            engine.dispose()
    return config


@pytest.fixture
def protect_history(migrated):
    """Install current guards after an explicitly marked legacy fixture is prepared."""

    def install():
        command.upgrade(migrated, "head")

    return install


@pytest.fixture
def client(settings, migrated, request, monkeypatch):
    with TestClient(create_app(settings)) as client:
        if request.node.get_closest_marker("legacy_schema"):
            from sqlalchemy import true

            from app.api import asset_versions, assets

            def historical_visibility(predicate):
                def visible(column):
                    if inspect(client.app.state.engine).has_table("media_trash"):
                        return predicate(column)
                    return true()

                return visible

            monkeypatch.setattr(
                assets, "visible_asset", historical_visibility(assets.visible_asset)
            )
            monkeypatch.setattr(
                asset_versions,
                "visible_version",
                historical_visibility(asset_versions.visible_version),
            )
        client.headers["Authorization"] = "Bearer test-token"
        yield client


@pytest.fixture
def legacy_execution_deadlines(client):
    """Seed deadlines representable in 0071 for tests of earlier migrations."""
    from datetime import timedelta

    from sqlalchemy import event

    from app.persistence.agent_limits import AgentRunLimit
    from app.persistence.base import utcnow
    from app.persistence.generation_scheduling import GenerationSchedule

    def add_legacy_deadlines(session, *_):
        for row in session.new:
            if isinstance(row, (AgentRunLimit, GenerationSchedule)) and row.deadline_at is None:
                row.deadline_at = utcnow() + timedelta(minutes=15)

    factory = client.app.state.session_factory
    event.listen(factory, "before_flush", add_legacy_deadlines)
    try:
        yield
    finally:
        event.remove(factory, "before_flush", add_legacy_deadlines)


@pytest.fixture
def legacy_media_history(client, legacy_execution_deadlines):
    """Use current APIs to seed media history representable before revision 0077."""
    from sqlalchemy import event

    from app.persistence.generation_candidates import GenerationMediaImport

    def omit_new_media_imports(session, *_):
        # Generation receipts and artifacts existed before the local import queue.
        for row in session.new:
            if isinstance(row, GenerationMediaImport):
                session.expunge(row)

    factory = client.app.state.session_factory
    event.listen(factory, "before_flush", omit_new_media_imports)
    try:
        yield
    finally:
        event.remove(factory, "before_flush", omit_new_media_imports)


@pytest.fixture
def episode(client):
    return create_fixture_episode(client)


def create_fixture_episode(client):
    project = client.post("/api/v1/projects", json={"name": "测试漫剧"})
    assert project.status_code == 201, project.text
    response = client.post(
        f"/api/v1/projects/{project.json()['id']}/episodes",
        json={
            "episode_no": 1,
            "title": "雨夜",
            "target_duration_ms": 30000,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def text_scope(client, episode, settings, stub_llm, monkeypatch):
    from contextlib import contextmanager
    from uuid import UUID, uuid4

    from text_service_support import use_test_text_service

    from app.application.agent_runtime_state import scope_for_run
    from app.application.gateway_text import runtime_scope
    from app.domain.agent_state import initial_agent_state, transition_agent_step
    from app.persistence.models import WorkflowRun

    @contextmanager
    def scope(handler, stage="script", *, base=None):
        settings.provider = "openai_compatible"
        settings.llm_model = "fixture"
        settings.llm_supplier = "custom"
        settings.llm_response_format = "json_schema"
        stub_llm(handler)
        with monkeypatch.context() as patch:
            use_test_text_service(settings, patch)
            target = episode if base else create_fixture_episode(client)
            if stage == "rewrite":
                from test_script_rewrite import body, start

                response = start(client, target, body(base))
            elif stage == "storyboard":
                from test_content_duration import approve, save_script

                source = save_script(client, target).json()
                assert approve(client, target, "scripts", source["id"]).status_code == 200
                response = client.post(
                    f"/api/v1/episodes/{target['id']}/storyboard-runs",
                    headers={"Idempotency-Key": uuid4().hex},
                    json={"script_version_id": source["id"]},
                )
            else:
                prefix = {
                    "analyze": "story-analysis",
                    "outline": "story-outline",
                    "script": "script",
                }[stage]
                response = client.post(
                    f"/api/v1/episodes/{target['id']}/{prefix}-runs",
                    headers={"Idempotency-Key": uuid4().hex},
                    json={"story": "Fixture story"},
                )
            assert response.status_code == 202, response.text
            run_id = UUID(response.json()["run_id"])
            with client.app.state.session_factory.begin() as db:
                run = db.get(WorkflowRun, run_id)
                task = scope_for_run(run, UUID(target["project_id"]))
                run.status = "RUNNING"
                run.agent_state_json = transition_agent_step(
                    initial_agent_state(task),
                    task,
                    expected_revision=0,
                    step_id=stage,
                    target="RUNNING",
                ).model_dump(mode="json")
                inputs = run.input_json
            with runtime_scope(client.app.state.session_factory, settings, run_id, 0):
                yield inputs

    return scope
