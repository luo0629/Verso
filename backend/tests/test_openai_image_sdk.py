"""Verify the single Images SDK path for the account Images protocol."""

import base64
import json
from io import BytesIO

import httpx
import pytest
from openai.resources.images import Images
from PIL import Image
from test_native_providers import CANARY, native_request

from app.domain.model_gateway import GatewayFailure
from app.domain.service_models import ServiceModelPolicy
from app.providers import network
from app.providers.media_io import JSON_RESPONSE_LIMIT
from app.providers.native_media import NativeMediaProvider


class Chunks(httpx.SyncByteStream):
    def __init__(self, raw: bytes):
        self.raw = raw
        self.closed = False
        self.read_bytes = 0

    def __iter__(self):
        for offset in range(0, len(self.raw), 256 * 1024):
            chunk = self.raw[offset : offset + 256 * 1024]
            self.read_bytes += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


@pytest.fixture
def sdk_calls(monkeypatch):
    calls = []
    original = Images.generate

    def observe(self, *args, **kwargs):
        calls.append(self._client.max_retries)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Images, "generate", observe)
    return calls


def route(settings, tmp_path, *, supplier="custom"):
    connection, request = native_request(settings, tmp_path, "openai_image")
    base = "https://api.openai.com/v1" if supplier == "openai" else "https://native.example/api/v1"
    connection.configuration.update(kind="image", supplier=supplier, base_url=base)
    settings.service_model_policies = [
        ServiceModelPolicy(
            kind="image",
            supplier=supplier,
            base_url=base,
            model=connection.configuration["model"],
            protocol="openai_image",
        )
    ]
    return connection, request


@pytest.mark.parametrize("supplier,encoding", [("openai", "base64"), ("custom", "url")])
def test_sdk_keeps_exact_account_request_and_private_result(
    settings, tmp_path, monkeypatch, sdk_calls, supplier, encoding
):
    connection, request = route(settings, tmp_path, supplier=supplier)
    base = connection.configuration["base_url"]
    generation = request.snapshot["context"]["generation"]
    format = "png" if encoding == "base64" else "jpeg"
    generation["output_spec"]["format"] = format
    generation["parameters"] = {"quality": "high"}
    output = BytesIO()
    Image.new("RGB", (1024, 1024), "blue").save(output, format=format.upper(), compress_level=0)
    data = output.getvalue()
    signed_url = "https://cdn.example/artifact?signature=fixture"
    source = (
        {"b64_json": base64.b64encode(data).decode()}
        if encoding == "base64"
        else {"url": signed_url}
    )
    raw = json.dumps({"data": [source], "usage": {"input_tokens": 19, "output_tokens": 7}}).encode()
    if encoding == "base64":
        assert len(raw) > JSON_RESPONSE_LIMIT
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-not-the-frozen-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://ambient.example/v1")
    monkeypatch.setenv("OPENAI_ORG_ID", "ambient-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "ambient-project")
    monkeypatch.setenv(
        "OPENAI_CUSTOM_HEADERS",
        "Authorization: Bearer ambient\nHost: ambient.example\nCookie: ambient\nX-Api-Key: ambient",
    )
    requests, streams = [], []

    def handler(req):
        requests.append(req)
        if req.method == "GET":
            assert str(req.url) == signed_url
            assert "authorization" not in req.headers and "x-api-key" not in req.headers
            return httpx.Response(200, content=data)
        stream = Chunks(raw)
        streams.append(stream)
        return httpx.Response(200, stream=stream, headers={"content-type": "application/json"})

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    receipt = provider.submit(request)
    assert receipt.status == "SUCCEEDED" and receipt.result is not None
    assert receipt.result.usage == {"images": 1, "input_tokens": 19, "output_tokens": 7}
    assert provider.download(request, receipt.result.output_handles[0], len(data)).data == data
    assert CANARY not in receipt.model_dump_json() and signed_url not in receipt.model_dump_json()
    assert sdk_calls == [0]
    assert len(streams) == 1 and streams[0].closed and streams[0].read_bytes == len(raw)
    assert [req.method for req in requests] == (["POST", "GET"] if encoding == "url" else ["POST"])
    req = requests[0]
    assert str(req.url) == base + "/images/generations"
    assert req.headers["host"] == httpx.URL(base).host
    assert req.headers["authorization"] == "Bearer " + CANARY
    assert req.headers["accept-encoding"] == "identity"
    assert not {"openai-organization", "openai-project", "cookie", "x-api-key"}.intersection(
        req.headers
    )
    assert json.loads(req.content) == {
        "model": "native-model",
        "prompt": "synthetic prompt",
        "size": "1024x1024",
        "quality": "high",
        "n": 1,
        "output_format": format,
    }


@pytest.mark.parametrize(
    "mismatch",
    [
        None,
        {"kind": "speech"},
        {"supplier": "openai"},
        {"model": "unverified-model"},
        {"base_url": "https://another.example/api/v1"},
        {"protocol": "cogview"},
    ],
)
def test_sdk_transport_is_defined_by_protocol_not_quote_policy(
    settings, tmp_path, sdk_calls, mismatch
):
    connection, request = route(settings, tmp_path)
    settings.service_model_policies = (
        [settings.service_model_policies[0].model_copy(update=mismatch)] if mismatch else []
    )
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={"error": {"code": "insufficient_balance"}})

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    with pytest.raises(GatewayFailure) as caught:
        provider.submit(request)
    assert caught.value.code == "PROVIDER_INSUFFICIENT_BALANCE" and caught.value.not_accepted
    assert len(calls) == 1 and sdk_calls == [0]


@pytest.mark.parametrize(
    "status,payload,code,rejected,completed",
    [
        (200, {"error": {"code": "insufficient_quota"}}, "PROVIDER_QUOTA_EXHAUSTED", True, False),
        (200, {"code": "bad_parameter"}, "INPUT_INVALID", True, False),
        (401, {"error": {"code": "bad_key"}}, "PROVIDER_AUTHENTICATION_FAILED", True, False),
        (429, {"error": {"code": "slow_down"}}, "PROVIDER_RATE_LIMITED", True, False),
        (
            429,
            {"error": {"code": "slow_down"}, "usage": {"prompt_tokens": 19}},
            "PROVIDER_RATE_LIMITED",
            False,
            True,
        ),
        (503, {"error": {"code": "unavailable"}}, "PROVIDER_UNAVAILABLE", False, False),
    ],
)
def test_sdk_retains_native_error_and_usage_receipts(
    settings, tmp_path, sdk_calls, status, payload, code, rejected, completed
):
    connection, request = route(settings, tmp_path)
    sent = []

    def handler(req):
        sent.append(req)
        return httpx.Response(status, json=payload, headers={"Retry-After": "0"})

    provider = NativeMediaProvider(settings, connection, transport=httpx.MockTransport(handler))
    with pytest.raises(GatewayFailure) as caught:
        provider.submit(request)
    failure = caught.value
    assert (failure.code, failure.not_accepted, failure.completed) == (code, rejected, completed)
    assert failure.usage.input_tokens == (19 if completed else None)
    assert len(sent) == 1 and sdk_calls == [0]


def test_sdk_closes_and_limits_non_success_response_body(settings, tmp_path, sdk_calls):
    connection, request = route(settings, tmp_path)
    stream = Chunks(b"x" * (JSON_RESPONSE_LIMIT + 512 * 1024))
    provider = NativeMediaProvider(
        settings,
        connection,
        transport=httpx.MockTransport(lambda _: httpx.Response(503, stream=stream)),
    )
    with pytest.raises(GatewayFailure) as caught:
        provider.submit(request)
    assert caught.value.code == "INVALID_RESPONSE" and not caught.value.not_accepted
    assert stream.closed and JSON_RESPONSE_LIMIT < stream.read_bytes < len(stream.raw)
    assert sdk_calls == [0]


@pytest.mark.parametrize("failure", [None, "timeout", "redirect"])
def test_sdk_uses_public_transport_and_sends_once(
    settings, tmp_path, monkeypatch, sdk_calls, failure
):
    connection, request = route(settings, tmp_path)
    sent, selected_proxies = [], []

    def handler(req):
        sent.append(req)
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic read timeout", request=req)
        if failure == "redirect":
            return httpx.Response(307, headers={"location": "https://redirect.example/images"})
        return httpx.Response(401)

    def inner_transport(*, trust_env, retries, proxy=None):
        assert trust_env and retries == 0

        def send(request):
            selected_proxies.append(proxy)
            return handler(request)

        return httpx.MockTransport(send)

    monkeypatch.setattr(network, "proxy_bypass", lambda _: False)
    monkeypatch.setattr(network.httpx, "HTTPTransport", inner_transport)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:9999")
    provider = NativeMediaProvider(settings, connection)
    with pytest.raises(GatewayFailure) as caught:
        provider.submit(request)
    assert caught.value.code == (
        "INVALID_RESPONSE" if failure else "PROVIDER_AUTHENTICATION_FAILED"
    )
    assert caught.value.not_accepted is (failure is None)
    assert len(sent) == 1 and sdk_calls == [0]
    assert selected_proxies == ["http://proxy.example:9999"]
    assert sent[0].url.host == "native.example"
    assert sent[0].headers["host"] == "native.example"
    assert "sni_hostname" not in sent[0].extensions
    assert sent[0].headers["authorization"] == "Bearer " + CANARY
    assert (
        sent[0].extensions["timeout"]["read"]
        == settings.media_execution_policy.call_timeout_seconds
    )


@pytest.mark.parametrize(
    "target,allowed,credential",
    [
        ("http://127.0.0.1:3000/result", True, True),
        ("http://127.0.0.1:3001/result", False, False),
        ("https://127.0.0.1:3000/result", False, False),
        ("http://192.168.1.10:3000/result", False, False),
        ("http://cdn.example/result?signature=synthetic", False, False),
        ("https://cdn.example/result?signature=synthetic", True, False),
        ("http://169.254.169.254/latest/meta-data", False, False),
    ],
)
def test_native_downloads_allow_only_saved_private_origin(
    settings, tmp_path, monkeypatch, target, allowed, credential
):
    from app.core.errors import DomainError
    from app.providers import native_media

    connection, request = native_request(settings, tmp_path, "gemini_image")
    connection.configuration["base_url"] = "http://127.0.0.1:3000/v1"
    sent = []

    def send(outbound):
        sent.append(outbound)
        return httpx.Response(200, content=b"synthetic-download")

    class OfflineTransport(network.PublicHTTPTransport):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.inner.close()
            self.inner = httpx.MockTransport(send)

    monkeypatch.setattr(native_media, "PublicHTTPTransport", OfflineTransport)
    provider = NativeMediaProvider(settings, connection)
    if allowed:
        raw, _, _ = provider._read("GET", target, download=True)
        assert raw == b"synthetic-download"
        assert str(sent[0].url) == target
        assert ("x-goog-api-key" in sent[0].headers) is credential
        if credential:
            assert sent[0].headers["x-goog-api-key"] == CANARY
    else:
        with pytest.raises(DomainError) as caught:
            provider._read("GET", target, download=True)
        assert caught.value.code == "INVALID_SERVICE_URL"
        assert sent == []


def test_saved_ipv6_relay_accepts_equivalent_download_host(settings, tmp_path, monkeypatch):
    from app.providers import native_media

    connection, _ = native_request(settings, tmp_path, "gemini_image")
    connection.configuration["base_url"] = "http://[::1]:3000/v1"
    source = "http://[0:0:0:0:0:0:0:1]:3000/result"
    sent = []

    def send(request):
        sent.append(request)
        return httpx.Response(200, content=b"synthetic-ipv6-download")

    class OfflineTransport(network.PublicHTTPTransport):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.inner.close()
            self.inner = httpx.MockTransport(send)

    monkeypatch.setattr(native_media, "PublicHTTPTransport", OfflineTransport)
    provider = NativeMediaProvider(settings, connection)
    assert provider._read("GET", source, download=True)[0] == b"synthetic-ipv6-download"
    assert str(sent[0].url) == source
    assert sent[0].headers["x-goog-api-key"] == CANARY


@pytest.mark.parametrize("protocol", ["dashscope_image", "openai_image"])
def test_saved_http_image_relay_can_return_same_origin_downloads(
    settings, tmp_path, monkeypatch, protocol
):
    from test_asset_versions import image_bytes

    from app.providers import native_media

    connection, request = native_request(settings, tmp_path, protocol)
    connection.configuration["base_url"] = "http://127.0.0.1:3000/v1"
    source = "http://127.0.0.1:3000/generated.png?signature=synthetic"
    data = image_bytes("PNG", (1024, 1024))
    sent = []

    def send(outbound):
        sent.append(outbound)
        return httpx.Response(200, content=data, headers={"content-type": "image/png"})

    class OfflineTransport(network.PublicHTTPTransport):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.inner.close()
            self.inner = httpx.MockTransport(send)

    monkeypatch.setattr(native_media, "PublicHTTPTransport", OfflineTransport)
    provider = NativeMediaProvider(settings, connection)
    payload = (
        {"output": {"choices": [{"message": {"content": [{"image": source}]}}]}}
        if protocol == "dashscope_image"
        else {"data": [{"url": source}]}
    )
    sources = provider._sources(payload)
    assert sources == [(source, "image/png")]
    result = provider._success(request, sources)
    assert len(result.output_handles) == 1
    assert str(sent[0].url) == source
    assert "authorization" not in sent[0].headers


@pytest.mark.parametrize("count", [1, 3])
def test_sdk_image_edit_preserves_order_boundary_and_avoids_replay(
    settings, tmp_path, monkeypatch, count
):
    from dataclasses import replace
    from hashlib import sha256
    from uuid import uuid4

    from app.domain.versions import digest
    from app.providers.image_capability_probe import probe_image_reference_capability
    from app.providers.media_submission import MediaImageInput

    connection, request = route(settings, tmp_path)
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Leak: environment\nCookie: environment")
    context = request.snapshot["context"]
    context["generation"]["negative_prompt"] = "画面分格，多人拼贴"
    context["video_images"] = []
    request.snapshot["inputs"] = []
    images = []
    for index in range(count):
        buf = BytesIO()
        Image.new("RGB", (512, 512), (index * 30, 43, 59)).save(buf, "PNG")
        data = buf.getvalue()
        images.append(MediaImageInput("reference_image", "image/png", data))
        identity = str(uuid4())
        checksum = sha256(data).hexdigest()
        request.snapshot["inputs"].append(
            {"asset_type": "CHARACTER", "source_asset_version_id": identity, "checksum": checksum}
        )
        context["video_images"].append(
            {
                "kind": "CONTROLLED_IMAGE",
                "asset_version_id": identity,
                "checksum": checksum,
                "byte_size": len(data),
                "media_type": "image/png",
                "role": "reference_image",
            }
        )
    updated = replace(request, image_inputs=tuple(images))
    calls = []

    def handler(req):
        calls.append(req)
        assert req.url.path.endswith("/images/edits")
        assert "cookie" not in req.headers and "x-leak" not in req.headers
        assert req.headers["content-type"].startswith("multipart/form-data; boundary=")
        boundary = req.headers["content-type"].split("boundary=")[1].encode()
        assert req.content.startswith(b"--" + boundary)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(data).decode()}]})

    transport = httpx.MockTransport(handler)
    with pytest.raises(GatewayFailure):
        NativeMediaProvider(settings, connection, transport=transport).submit(updated)
    assert not calls
    assert probe_image_reference_capability(settings, connection, transport=transport) == 1
    assert len(calls) == 1
    config = connection.configuration
    config["verified_max_reference_images"] = count
    config.pop("configuration_version")
    config["configuration_version"] = digest(config)
    context["generation"]["model_config_version"] = config["configuration_version"]
    provider = NativeMediaProvider(settings, connection, transport=transport)
    assert provider.submit(updated).status == "SUCCEEDED"
    assert len(calls) == 2
    body = calls[-1].content
    assert body.count(b"filename=") == count
    assert "画面分格，多人拼贴".encode() in body
    positions = [body.index(image.data) for image in images]
    assert positions == sorted(positions)

    def timeout(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow")

    with pytest.raises(GatewayFailure):
        NativeMediaProvider(settings, connection, transport=httpx.MockTransport(timeout)).submit(
            updated
        )
    assert len(calls) == 3
