import json
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.application.model_services import require_text_snapshot
from app.application.runtime import execute_run
from app.domain.model_suppliers import SUPPLIERS
from app.persistence.models import ModelService, ServiceCredential, WorkflowRun
from app.providers.text import MockTextProvider


def account(client):
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"{uuid4()}@example.com",
            "password": "services-test-password",
            "display_name": "服务验收",
        },
    )
    assert response.status_code == 201
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
    return response.json()["user"]["id"]


def profile(**patch):
    return {
        "base_url": "https://api.openai.com/v1",
        "model": "text-model",
        "expected_revision": 0,
        **patch,
    }


def test_account_isolation_encryption_and_revision(client, settings):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    uid = account(client)
    secret = "never-return-this-secret"
    saved = client.put("/api/v1/me/model-services/text", json=profile(api_key=secret))
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_key"] is True
    assert saved.json()["revision"] == 1
    assert secret not in saved.text and "encrypted_key" not in saved.text
    fetched = client.get("/api/v1/me/model-services")
    assert fetched.headers["cache-control"] == "no-store"
    assert secret not in fetched.text
    with client.app.state.session_factory() as db:
        row = db.scalar(select(ModelService).where(ModelService.user_id == UUID(uid)))
        credential = db.get(ServiceCredential, row.credential_id)
        assert row.protocol == "openai_chat"
        assert secret not in credential.encrypted_key
        assert (
            Fernet(settings.service_encryption_key.get_secret_value())
            .decrypt(credential.encrypted_key.encode())
            .decode()
            == secret
        )
    assert client.put("/api/v1/me/model-services/text", json=profile()).status_code == 409
    updated = client.put("/api/v1/me/model-services/text", json=profile(expected_revision=1))
    assert updated.json()["has_key"] is True
    account(client)
    assert client.get("/api/v1/me/model-services").json()["services"] == []
    missing = client.put("/api/v1/me/model-services/text", json=profile())
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "SERVICE_INCOMPLETE"


def test_key_storage_disabled_and_keyless_configuration_rejected(client, settings):
    settings.service_encryption_key = SecretStr("")
    account(client)
    missing = client.put("/api/v1/me/model-services/image", json=profile())
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "SERVICE_INCOMPLETE"
    blocked = client.put("/api/v1/me/model-services/video", json=profile(api_key="private"))
    assert blocked.status_code == 409
    assert "private" not in blocked.text
    assert client.get("/api/v1/me/model-services").json()["services"] == []


def test_endpoints_without_domain_allowlist_or_network(client, settings, monkeypatch):
    import socket

    resolve = socket.getaddrinfo
    database = make_url(settings.database_url)

    def unexpected_dns(host, port, *args, **kwargs):
        # PostgreSQL may resolve its own test host on each new DB connection.
        if (
            database.get_backend_name() == "postgresql"
            and host == database.host
            and str(port) == str(database.port or 5432)
        ):
            return resolve(host, port, *args, **kwargs)
        raise AssertionError("Saving configuration must not resolve or call a supplier")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_dns)
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    for url in [
        "http://host.test/v1",
        "http://169.254.169.254/v1",
        "https://metadata.google.internal/v1",
        "https://name:secret@host.test/v1",
        "https://host.test:broken/v1",
        "https://host.test/v1?key=secret",
    ]:
        response = client.put("/api/v1/me/model-services/text", json=profile(base_url=url))
        assert response.status_code == 422, (url, response.text)
        assert "secret" not in response.text
    saved = client.put(
        "/api/v1/me/model-services/text",
        json=profile(base_url="https://unapproved.example/v1", api_key="secret"),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["base_url"] == "https://unapproved.example/v1"


def test_active_text_is_snapshotted_and_used_without_real_calls(client, settings, monkeypatch):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    response = client.put("/api/v1/me/model-services/text", json=profile(api_key="first-secret"))
    assert response.status_code == 200, response.text
    project = client.post("/api/v1/projects", json={"name": "模型配置验收"}).json()
    episode = client.post(
        f"/api/v1/projects/{project['id']}/episodes", json={"episode_no": 1, "title": "隔离测试"}
    ).json()
    started = client.post(
        f"/api/v1/episodes/{episode['id']}/script-runs",
        json={"story": "一颗种子"},
        headers={"Idempotency-Key": "service-snapshot"},
    )
    assert started.status_code == 202, started.text
    run_id = UUID(started.json()["run_id"])
    assert (
        client.put(
            "/api/v1/me/model-services/text",
            json=profile(expected_revision=1, api_key="second-secret", model="new-model"),
        ).status_code
        == 200
    )
    captured = []

    def provider(configuration):
        captured.append(configuration)
        return MockTextProvider()

    monkeypatch.setattr("app.application.runtime.build_provider", provider)
    execute_run(client.app.state.session_factory, settings, run_id, 0)
    assert captured[0].llm_model == "text-model"
    assert captured[0].llm_api_key.get_secret_value() == "first-secret"
    assert captured[0].provider == "openai_compatible"
    with client.app.state.session_factory() as db:
        run = db.get(WorkflowRun, run_id)
        assert run.status == "WAITING_REVIEW"
        assert "first-secret" not in str(run.input_json)
    response = client.get(f"/api/v1/runs/{run_id}")
    assert "encrypted_key" not in response.text and "first-secret" not in response.text


def test_clear_key_keeps_profile_but_blocks_new_work(client, settings):
    settings.provider = "account"
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    path = "/api/v1/me/model-services/text"
    assert client.put(path, json=profile(api_key="secret")).status_code == 200
    response = client.put(path, json=profile(expected_revision=1, clear_key=True))
    assert response.status_code == 200, response.text
    assert response.json()["has_key"] is False
    assert response.json()["model"] == "text-model"
    assert "mode" not in response.json()
    project = client.post("/api/v1/projects", json={"name": "已清除密钥"}).json()
    episode = client.post(
        f"/api/v1/projects/{project['id']}/episodes", json={"episode_no": 1, "title": "账号服务"}
    ).json()
    refused = client.post(
        f"/api/v1/episodes/{episode['id']}/script-runs",
        json={"story": "一颗种子"},
        headers={"Idempotency-Key": "cleared-account-key"},
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "SERVICE_INCOMPLETE"
    assert client.get(f"/api/v1/episodes/{episode['id']}/runs").json() == []


def test_account_migration_retires_inactive_profile_and_keeps_credentials(
    client, settings, migrated
):
    from alembic import command
    from sqlalchemy import MetaData, Table, inspect

    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    path = "/api/v1/me/model-services"
    for kind in ("text", "image"):
        saved = client.put(f"{path}/{kind}", json=profile(api_key=f"offline-{kind}"))
        assert saved.status_code == 200, saved.text
    before = {row["kind"]: row for row in client.get(path).json()["services"]}
    audit = client.get(f"{path}/audit").json()
    with client.app.state.session_factory() as db:
        inactive_credential = db.scalar(
            select(ModelService.credential_id).where(ModelService.kind == "image")
        )
        assert inactive_credential is not None
    engine = client.app.state.engine
    command.downgrade(migrated, "0070")
    profiles = Table("model_services", MetaData(), autoload_with=engine)
    with engine.begin() as db:
        db.execute(profiles.update().where(profiles.c.kind == "image").values(mode="server"))

    command.upgrade(migrated, "head")
    assert "mode" not in {
        column["name"] for column in inspect(engine).get_columns("model_services")
    }
    after = {row["kind"]: row for row in client.get(path).json()["services"]}
    assert after["text"] == before["text"]
    inactive = after["image"]
    assert inactive["supplier"] == "custom"
    assert inactive["model"] == inactive["base_url"] == inactive["protocol"] == ""
    assert inactive["has_key"] is False and inactive["key_status"] == "MISSING"
    assert inactive["revision"] == before["image"]["revision"]
    assert client.get(f"{path}/audit").json() == audit
    with client.app.state.session_factory() as db:
        assert db.get(ServiceCredential, inactive_credential) is not None


def test_service_config_requires_personal_session(client):
    assert client.get("/api/v1/me/model-services").status_code == 403
    client.headers.pop("Authorization")
    assert client.get("/api/v1/me/model-services").status_code == 401


@pytest.mark.parametrize(
    "preset",
    [p for p in SUPPLIERS if p.kind == "text"],
    ids=lambda preset: preset.id,
)
def test_official_supplier_needs_explicit_model_and_key(client, settings, preset):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    uid = account(client)
    path = "/api/v1/me/model-services/text"
    catalog = client.get("/api/v1/me/model-services").json()
    assert preset.model_dump(exclude={"response_format"}) in catalog["suppliers"]
    configuration = {
        "supplier": preset.id,
        "api_key": "test-key",
        "expected_revision": 0,
    }
    assert client.put(path, json=configuration | {"contract_version": 1}).status_code == 422
    assert client.put(path, json=configuration).json()["error"]["code"] == "SERVICE_MODEL_REQUIRED"
    model = "explicit-model-id"
    saved = client.put(path, json=configuration | {"model": model})
    assert saved.status_code == 200, saved.text
    assert saved.json()["base_url"] == preset.base_url
    assert saved.json()["model"] == model
    assert "response_format" not in saved.json()
    with client.app.state.session_factory() as db:
        current = require_text_snapshot(db, uid, settings)
        assert current["response_format"] == preset.response_format
    assert saved.json()["supplier_name"] == preset.name
    assert client.get("/api/v1/me/model-services").json()["services"][0]["key_status"] == "READY"
    payload = {"supplier": preset.id, "model": model, "expected_revision": 1}
    rejected = client.put(path, json=payload | {"base_url": "https://different.example/v1"})
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "SUPPLIER_MISMATCH"
    assert client.put(path, json=payload | {"response_format": "json_schema"}).status_code == 422


def test_destination_change_requires_new_key_and_audit_is_private(client, settings):
    from app.persistence.models import ServiceAudit

    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    uid = account(client)
    assert (
        client.put(
            "/api/v1/me/model-services/text", json=profile(api_key="old-private-key")
        ).status_code
        == 200
    )
    rejected = client.put(
        "/api/v1/me/model-services/text",
        json=profile(expected_revision=1, base_url="https://new.example/v1"),
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "SERVICE_KEY_REENTRY_REQUIRED"
    saved = client.put(
        "/api/v1/me/model-services/text",
        json=profile(
            expected_revision=1,
            supplier_name="自定义服务",
            base_url="https://new.example/v1",
            api_key="new-private-key",
        ),
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["supplier_name"] == "自定义服务"
    # Rejections are rolled back with no misleading successful-change audit.
    with client.app.state.session_factory() as db:
        assert (
            len(list(db.scalars(select(ServiceAudit).where(ServiceAudit.user_id == UUID(uid)))))
            == 2
        )
    first = client.get("/api/v1/me/model-services/audit?limit=1")
    assert first.headers["cache-control"] == "no-store"
    cursor = first.json()["next_cursor"]
    assert cursor and first.json()["items"][0]["details"]["destination_changed"] is True
    second = client.get(f"/api/v1/me/model-services/audit?limit=1&before={cursor}")
    assert second.json()["next_cursor"] is None
    assert first.json()["items"][0]["id"] != second.json()["items"][0]["id"]
    assert "private-key" not in first.text + second.text
    assert "encrypted_key" not in first.text + second.text
    account(client)
    assert client.get("/api/v1/me/model-services/audit").json()["items"] == []
    assert client.get(f"/api/v1/me/model-services/audit?before={cursor}").status_code == 404


def test_storage_diagnostics_are_safe(client, settings):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    assert (
        client.put(
            "/api/v1/me/model-services/text", json=profile(api_key="private-value")
        ).status_code
        == 200
    )
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    response = client.get("/api/v1/me/model-services")
    assert response.json()["key_storage"]["code"] == "KEY_STORAGE_STALE"
    assert response.json()["services"][0]["key_status"] == "SERVICE_KEY_UNAVAILABLE"
    assert response.json()["can_store_keys"] is False
    assert "private-value" not in response.text
    settings.service_encryption_key = SecretStr("bad-secret-key")
    response = client.get("/api/v1/me/model-services")
    assert response.json()["key_storage"]["code"] == "KEY_STORAGE_INVALID"
    assert "bad-secret-key" not in response.text
    settings.service_encryption_key = SecretStr("")
    assert (
        client.get("/api/v1/me/model-services").json()["key_storage"]["code"]
        == "KEY_STORAGE_DISABLED"
    )


_IMAGE_SERVICE = "/api/v1/me/model-services/image"
_IMAGE_CHECK = f"{_IMAGE_SERVICE}/capabilities"
_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"


def image_profile(**patch):
    return (
        profile(base_url=_GEMINI_URL, model="synthetic-image-model", protocol="gemini_image")
        | patch
    )


def check_image(client, revision):
    return client.post(_IMAGE_CHECK, json={"expected_revision": revision, "confirm_charges": True})


def test_image_capability_status_uses_the_saved_protocol(client, settings, monkeypatch):
    from app.api import model_services

    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)

    def unexpected_call(*_args):
        pytest.fail("text-only protocols must not send a capability probe")

    monkeypatch.setattr(model_services, "probe_image_reference_capability", unexpected_call)
    protocols = ("cogview", "openai_image", "gemini_image", "dashscope_image", "seedream")
    for revision, protocol in enumerate(protocols):
        saved = client.put(
            _IMAGE_SERVICE,
            json=image_profile(
                protocol=protocol, api_key="test-image-key", expected_revision=revision
            ),
        )
        assert saved.status_code == 200, saved.text
        configured = client.get("/api/v1/me/model-services").json()["services"][0]
        checkable = protocol != "cogview"
        assert configured["capability_check"] == {
            "status": "unverified" if checkable else "unsupported",
            "max_reference_images": 0,
            "can_check": checkable,
        }
        if not checkable:
            checked = check_image(client, revision + 1)
            assert checked.status_code == 200, checked.text
            assert checked.json() == configured


@pytest.mark.parametrize(
    ("provider_status", "status", "limit"),
    [(200, 200, 1), (400, 200, 0), (401, 422, None), (402, 402, None), (429, 429, None)],
)
def test_image_capability_probe_persists_only_conclusive_results(
    client, settings, monkeypatch, provider_status, status, limit
):
    from app.api import model_services
    from app.application.media_services import account_selection, capability_details
    from app.providers.image_capability_probe import probe_image_reference_capability

    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    uid = account(client)
    saved = client.put(_IMAGE_SERVICE, json=image_profile(api_key="test-image-key"))
    assert saved.status_code == 200, saved.text
    with client.app.state.session_factory() as db:
        original = account_selection(db, uid, "IMAGE")
        assert original is not None
        assert "verified_max_reference_images" not in original.configuration
        assert (
            capability_details(original.configuration)["capabilities"]["max_reference_images"] == 0
        )
    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert request.headers["x-goog-api-key"] == "test-image-key"
        parts = json.loads(request.content)["contents"][0]["parts"]
        image = parts[0]["inlineData"]
        assert image["mimeType"] == "image/png"
        assert image["data"].startswith("iVBORw0KGgo")
        assert "text" in parts[1]
        if provider_status != 200:
            return httpx.Response(provider_status, json={"error": {"message": "private reason"}})
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"inlineData": image}]}}]}
        )

    def probe(config, connection):
        return probe_image_reference_capability(
            config, connection, transport=httpx.MockTransport(handler)
        )

    monkeypatch.setattr(model_services, "probe_image_reference_capability", probe)
    refused = client.post(_IMAGE_CHECK, json={"expected_revision": 1, "confirm_charges": False})
    assert refused.status_code == 422, refused.text
    assert not calls
    checked = check_image(client, 1)
    assert checked.status_code == status, checked.text
    assert calls == ["/v1beta/models/synthetic-image-model:generateContent"]
    assert "private reason" not in checked.text and "test-image-key" not in checked.text
    if limit is None:
        assert client.get("/api/v1/me/model-services").json()["services"][0] == saved.json()
    else:
        assert checked.json()["revision"] == 2
        assert checked.json()["capability_check"] == {
            "status": "ready" if limit else "unsupported",
            "max_reference_images": limit,
            "can_check": False,
        }
        assert checked.headers["cache-control"] == "no-store"
        assert check_image(client, 2).json() == checked.json()
        assert len(calls) == 1

    with client.app.state.session_factory() as db:
        row = db.scalar(select(ModelService).where(ModelService.user_id == UUID(uid)))
        assert row is not None
        assert row.verified_capabilities == (
            None if limit is None else {"max_reference_images": limit}
        )
        assert row.capability_probe_id is None
        assert row.capability_probe_until is None
        selection = account_selection(db, uid, "IMAGE")
        assert selection is not None
        config = selection.configuration
        assert ("verified_max_reference_images" in config) == (limit == 1)
        assert capability_details(config)["capabilities"]["max_reference_images"] == (limit or 0)
        assert (
            config["configuration_version"] != original.configuration["configuration_version"]
        ) == (limit is not None)

    audits = [
        audit
        for audit in client.get("/api/v1/me/model-services/audit").json()["items"]
        if audit["action"] == "service.capabilities_verified"
    ]
    assert [audit["details"] for audit in audits] == (
        [] if limit is None else [{"kind": "image", "config_revision": 2}]
    )


@pytest.mark.parametrize(
    "change",
    [
        {"model": "changed-image-model"},
        {"protocol": "seedream", "api_key": "new-key"},
        {"base_url": "https://other.example/v1beta", "api_key": "new-key"},
        {"supplier": "google", "api_key": "new-key"},
        {"api_key": "new-key"},
        {"clear_key": True},
    ],
    ids=["model", "protocol", "base-url", "supplier", "key", "clear-key"],
)
def test_image_capability_verification_clears_when_service_changes(
    client, settings, monkeypatch, change
):
    from app.api import model_services

    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    uid = account(client)
    saved = client.put(_IMAGE_SERVICE, json=image_profile(api_key="test-image-key"))
    assert saved.status_code == 200, saved.text
    monkeypatch.setattr(model_services, "probe_image_reference_capability", lambda *_: 1)
    checked = check_image(client, 1)
    assert checked.status_code == 200, checked.text
    assert checked.json()["capability_check"]["status"] == "ready"

    changed = client.put(_IMAGE_SERVICE, json=image_profile(expected_revision=2, **change))
    assert changed.status_code == 200, changed.text
    assert changed.json()["capability_check"] == {
        "status": "unverified",
        "max_reference_images": 0,
        "can_check": "clear_key" not in change,
    }
    with client.app.state.session_factory() as db:
        row = db.scalar(select(ModelService).where(ModelService.user_id == UUID(uid)))
        assert row is not None and row.verified_capabilities is None
