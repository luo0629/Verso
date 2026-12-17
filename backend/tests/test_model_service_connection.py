import json
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select
from test_model_services import account

from app.core.errors import DomainError
from app.persistence.models import ServiceCredential
from app.providers import network, service_connection

PATH = "/api/v1/me/model-services"
BASE = "https://independent.example/proxy/v1"
KEY = "synthetic-connection-key"
MODEL = "provider/example-model"


def draft(**changes):
    return {
        "base_url": BASE + "/",
        "model": MODEL,
        "api_key": KEY,
        "expected_revision": 0,
        **changes,
    }


@pytest.fixture
def upstream(monkeypatch):
    stub = SimpleNamespace(
        requests=[],
        status=200,
        body={"data": [{"id": MODEL}]},
        failure=None,
    )

    def send(request):
        stub.requests.append(request)
        if stub.failure:
            raise stub.failure
        return httpx.Response(
            stub.status,
            headers={"Location": "https://redirect.example/"},
            stream=httpx.ByteStream(json.dumps(stub.body).encode()),
        )

    class OfflineTransport(network.PublicHTTPTransport):
        def __init__(self, dns_timeout, *, allow_query=False, allow_private=True):
            super().__init__(dns_timeout, allow_query=allow_query, allow_private=allow_private)
            self.inner.close()
            self.inner = httpx.MockTransport(send)

    monkeypatch.setattr(service_connection, "PublicHTTPTransport", OfflineTransport)
    return stub


def test_workers_ai_account_scoped_connection_and_key_reentry(client, settings, upstream):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    base = "https://api.cloudflare.com/client/v4/accounts/"
    model = "@cf/black-forest-labs/flux-2-klein-4b"
    body = draft(supplier="cloudflare", model=model, base_url=base + "a" * 32)
    path = PATH + "/image"
    for url in ("", base + "a" * 31, base + "a" * 32 + "/extra", BASE + "/" + "a" * 32):
        assert client.put(path, json={**body, "base_url": url}).status_code == 422
    for invalid in ("model", "@cf/org/..", model + "?a", model + "/extra"):
        assert client.put(path, json={**body, "model": invalid}).status_code == 422
    upstream.body = {"success": True, "result": [{"name": model}]}
    result = client.post(path + "/connection", json=body)
    assert result.json()["status"] == "model_found"
    (request,) = upstream.requests
    assert request.method == "GET" and request.headers["Authorization"] == f"Bearer {KEY}"
    assert request.url.path == "/client/v4/accounts/" + "a" * 32 + "/ai/models/search"
    assert request.url.params["search"] == model
    assert client.get(PATH).json()["services"] == []
    profile = client.put(path, json=body).json()
    assert profile["protocol"] == "cloudflare_image"
    assert profile["capability_check"]["max_reference_images"] == 0
    assert profile["capability_check"]["can_check"]
    changed = {**body, "expected_revision": 1, "base_url": base + "b" * 32, "api_key": None}
    for send, dest in ((client.put, path), (client.post, path + "/connection")):
        error = send(dest, json=changed)
        assert error.json()["error"]["code"] == "SERVICE_KEY_REENTRY_REQUIRED"
    assert len(upstream.requests) == 1


def test_draft_connection_is_read_only_and_uses_the_configured_base(client, upstream):
    account(client)
    response = client.post(PATH + "/text/connection", json=draft())
    assert response.status_code == 200
    assert response.json()["status"] == "model_found"
    assert response.headers["Cache-Control"] == "no-store"
    assert KEY not in response.text
    (request,) = upstream.requests
    assert request.method == "GET"
    assert str(request.url) == BASE + "/models"
    assert request.headers["Host"] == "independent.example"
    assert "sni_hostname" not in request.extensions
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert request.read() == b""
    assert client.get(PATH).json()["services"] == []
    assert client.get(PATH + "/audit").json()["items"] == []
    with client.app.state.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(ServiceCredential)) == 0


@pytest.mark.parametrize(
    ("kind", "config", "path", "method", "header", "payload", "result"),
    [
        (
            "image",
            {"supplier": "google", "base_url": "", "model": "models/gemini-image"},
            "/v1beta/models/gemini-image",
            "GET",
            "x-goog-api-key",
            {"name": "models/gemini-image"},
            "model_found",
        ),
        (
            "video",
            {"protocol": "seedance"},
            "/proxy/v1/contents/generations/tasks",
            "GET",
            "Authorization",
            {"data": [{"id": MODEL}]},
            "reachable",
        ),
        (
            "speech",
            {"supplier": "siliconflow", "base_url": ""},
            "/v1/models",
            "GET",
            "Authorization",
            {"data": [{"id": MODEL}]},
            "model_found",
        ),
    ],
)
def test_read_only_check_follows_protocol(
    client, upstream, kind, config, path, method, header, payload, result
):
    account(client)
    upstream.body = payload
    response = client.post(f"{PATH}/{kind}/connection", json=draft(**config))
    assert response.status_code == 200 and response.json()["status"] == result
    (request,) = upstream.requests
    assert request.url.path == path and request.method == method
    assert request.headers[header] == (KEY if header == "x-goog-api-key" else f"Bearer {KEY}")
    assert request.read() == b""


@pytest.mark.parametrize(
    ("protocol", "path", "params", "scheme", "status"),
    [
        (
            "seedance",
            "/contents/generations/tasks",
            {"page_size": "1"},
            "Bearer",
            200,
        ),
        ("cogvideo", "/async-result/verso-connection-probe", {}, "Bearer", 400),
        ("wan", "/tasks/verso-connection-probe", {}, "Bearer", 404),
        ("kling", "/account/costs", None, "Bearer", 200),
        ("vidu", "/ent/v2/tasks", {"pager.pagesz": "1"}, "Token", 200),
        (
            "minimax_video",
            "/query/video_generation",
            {"task_id": "verso-connection-probe"},
            "Bearer",
            404,
        ),
    ],
)
def test_video_connection_uses_only_read_only_endpoints(
    client, upstream, protocol, path, params, scheme, status
):
    account(client)
    upstream.status = status
    upstream.body = {"code": 0}
    response = client.post(PATH + "/video/connection", json=draft(protocol=protocol))

    assert response.status_code == 200
    assert response.json()["status"] == "reachable"
    assert response.headers["Cache-Control"] == "no-store"
    assert KEY not in response.text
    (request,) = upstream.requests
    assert request.method == "GET"
    assert request.url.path == "/proxy/v1" + path
    assert request.headers["Host"] == "independent.example"
    assert "sni_hostname" not in request.extensions
    assert request.headers["Authorization"] == f"{scheme} {KEY}"
    assert request.read() == b""
    received = dict(request.url.params)
    if protocol == "kling":
        assert received.keys() == {"start_time", "end_time"}
        assert int(received["end_time"]) - int(received["start_time"]) == 86_400_000
    else:
        assert received == params


@pytest.mark.parametrize(
    ("protocol", "status", "body", "message"),
    [
        ("seedance", 404, {}, "HTTP 404"),
        ("cogvideo", 401, {"error": KEY}, "请检查 API Key"),
        ("wan", 429, {"error": KEY}, "限制了请求频率"),
        ("kling", 200, {"code": 1001, "message": KEY}, "API Key 无效"),
        ("kling", 400, {"code": 1099, "message": KEY}, "API Key 无效"),
        ("vidu", 403, {"error": KEY}, "请检查 API Key"),
        ("minimax_video", 200, {"base_resp": {"status_code": 1004}}, "API Key 无效"),
        ("minimax_video", 404, {"base_resp": {"status_code": 2049}}, "API Key 无效"),
        ("minimax_video", 200, {"base_resp": {"status_code": 1008}}, "余额不足"),
    ],
)
def test_video_connection_reports_safe_failures(client, upstream, protocol, status, body, message):
    account(client)
    upstream.status = status
    upstream.body = body
    response = client.post(PATH + "/video/connection", json=draft(protocol=protocol))

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert message in response.json()["message"]
    assert KEY not in response.text
    (request,) = upstream.requests
    assert request.method == "GET"


@pytest.mark.parametrize("protocol", ["seedance", "kling", "vidu", "minimax_video"])
def test_video_probe_rejects_query_in_the_base_url(upstream, protocol):
    with pytest.raises(DomainError) as captured:
        service_connection.probe_connection(BASE + "?user_supplied=1", protocol, MODEL, KEY, 1)

    assert captured.value.code == "INVALID_SERVICE_URL"
    assert upstream.requests == []


@pytest.mark.parametrize(
    ("status", "body", "result", "message"),
    [
        (200, {"data": [{"id": "other-model"}]}, "reachable", "模型查询未能确认"),
        (200, "<html>login</html>", "reachable", "模型查询未能确认"),
        (200, {"padding": "x" * (512 * 1024)}, "reachable", "模型查询未能确认"),
        (401, {"error": KEY}, "failed", "请检查 API Key"),
        (403, {"error": KEY}, "failed", "请检查 API Key"),
        (404, {}, "reachable", "模型查询未能确认"),
        (405, {}, "reachable", "模型查询未能确认"),
        (429, {}, "failed", "限制了请求频率"),
        (502, {"error": KEY}, "failed", "HTTP 502"),
        (307, {}, "reachable", "重定向"),
    ],
    ids=[
        "missing",
        "non-catalog",
        "large",
        "key",
        "access",
        "404",
        "405",
        "429",
        "502",
        "redirect",
    ],
)
def test_probe_reports_only_safe_diagnostics(client, upstream, status, body, result, message):
    account(client)
    upstream.status = status
    upstream.body = body
    response = client.post(PATH + "/text/connection", json=draft())
    assert response.status_code == 200
    assert response.json()["status"] == result
    assert message in response.json()["message"]
    assert KEY not in response.text
    assert len(upstream.requests) == 1


def test_saved_key_stays_on_its_account_destination_and_protocol(client, settings, upstream):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    path = PATH + "/text"
    saved = client.put(path, json=draft())
    assert saved.status_code == 200
    payload = draft(api_key=None, expected_revision=1)
    response = client.post(path + "/connection", json=payload)
    assert response.json()["status"] == "model_found"
    assert upstream.requests[0].headers["Authorization"] == f"Bearer {KEY}"
    for changed in [
        {"base_url": "https://other.example/v1"},
        {"protocol": "qwen_chat"},
    ]:
        denied = client.post(path + "/connection", json={**payload, **changed})
        assert denied.status_code == 422
        assert denied.json()["error"]["code"] == "SERVICE_KEY_REENTRY_REQUIRED"
    assert client.post(path + "/connection", json=draft(api_key=None)).status_code == 409
    assert client.get(PATH).json()["services"][0]["revision"] == 1
    account(client)
    denied = client.post(path + "/connection", json=draft(api_key=None))
    assert denied.json()["error"]["code"] == "SERVICE_INCOMPLETE"
    assert len(upstream.requests) == 1


def test_probe_rejects_nonpersonal_invalid_and_blocked_requests(client, upstream):
    path = PATH + "/text/connection"
    assert client.post(path, json=draft()).status_code == 403
    account(client)
    for patch, code in [
        ({"base_url": "http://localhost/v1"}, "INVALID_SERVICE_URL"),
        ({"supplier": "openai"}, "SUPPLIER_MISMATCH"),
        ({"protocol": "seedance"}, "INVALID_PROTOCOL"),
        ({"api_key": KEY + "\ninvalid"}, "INVALID_SERVICE_KEY"),
    ]:
        response = client.post(path, json=draft(**patch))
        assert response.status_code == 422
        assert response.json()["error"]["code"] == code
        assert KEY not in response.text
    assert upstream.requests == []


@pytest.mark.parametrize(
    "base",
    [
        "http://localhost:3000/v1",
        "http://127.0.0.1:11434/v1",
        "http://192.168.1.10:8080/v1",
        "http://[::1]:8000/v1",
        "http://one-api:3000/v1",
    ],
)
def test_private_connection_requires_saving_exact_destination(client, settings, upstream, base):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    path = PATH + "/text"
    payload = draft(base_url=base)
    rejected = client.post(path + "/connection", json=payload)
    assert rejected.status_code == 422
    assert rejected.json()["error"] == {
        "code": "INVALID_SERVICE_URL",
        "message": "本地或内网地址请先保存配置，再测试连接",
        "request_id": rejected.headers["X-Request-ID"],
        "details": None,
    }
    assert upstream.requests == []
    saved = client.put(path, json=payload)
    assert saved.status_code == 200, saved.text
    payload.update(expected_revision=saved.json()["revision"], api_key=None)
    checked = client.post(path + "/connection", json=payload)
    assert checked.status_code == 200, checked.text
    assert checked.json()["status"] == "model_found"
    assert str(upstream.requests[-1].url) == base + "/models"
    changed = client.post(
        path + "/connection",
        json={**payload, "base_url": "http://other-lan:3000/v1", "api_key": KEY},
    )
    assert changed.status_code == 422
    assert "先保存" in changed.json()["error"]["message"]
    assert len(upstream.requests) == 1


@pytest.mark.parametrize(
    "base", ["https://independent.example:8443/v1", "http://relay.example:3000/v1"]
)
def test_unsaved_public_relay_uses_original_custom_port(client, upstream, base):
    account(client)
    response = client.post(PATH + "/text/connection", json=draft(base_url=base))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "model_found"
    assert str(upstream.requests[0].url) == base + "/models"


@pytest.mark.parametrize(
    "base", ["http://169.254.169.254/latest/meta-data", "https://metadata.google.internal/v1"]
)
def test_metadata_endpoints_cannot_be_saved_or_probed(client, settings, upstream, base):
    settings.service_encryption_key = SecretStr(Fernet.generate_key().decode())
    account(client)
    for method, path in ((client.put, PATH + "/text"), (client.post, PATH + "/text/connection")):
        response = method(path, json=draft(base_url=base))
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "INVALID_SERVICE_URL"
    assert upstream.requests == []


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (httpx.ReadTimeout(KEY), 503, "SERVICE_PROBE_TIMEOUT"),
        (httpx.ConnectError(KEY), 502, "SERVICE_PROBE_UNAVAILABLE"),
    ],
)
def test_probe_transport_errors_are_sanitized(client, upstream, failure, status, code):
    account(client)
    upstream.failure = failure
    response = client.post(PATH + "/text/connection", json=draft())
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert KEY not in response.text
