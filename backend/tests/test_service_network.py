"""Static service validation, environment proxies and credential-safe transport."""

import gzip
import json
import os
import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app.agents.story_analysis import StoryAnalysisContent
from app.core.errors import DomainError
from app.domain.model_gateway import GatewayFailure
from app.domain.model_suppliers import SUPPLIERS
from app.providers import network
from app.providers.llm import dispatch_inference
from app.providers.text import OpenAICompatibleTextProvider


@pytest.fixture
def proxy_environment(monkeypatch):
    for name in list(os.environ):
        if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            monkeypatch.delenv(name)
    # Keep machine-level proxy settings out of isolated direct-transport tests.
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.mark.parametrize("allow_private", [False, True])
@pytest.mark.parametrize(
    "address",
    [
        "ftp://api.example/v1",
        "https:///missing",
        "https://",
        "http://169.254.169.254/latest/meta-data",
        "http://[::ffff:169.254.169.254]/",
        "http://0.0.0.0",
        "http://[::]",
        "http://224.0.0.1",
        "http://[ff02::1]",
        "https://metadata.google.internal/v1",
        "https://metadata.goog",
        "https://metadata.azure.internal",
        "https://METADATA.GOOGLE.INTERNAL./v1",
        "https://user:secret@api.example",
        "https://user@api.example",
        "https://api.example?token=secret",
        "https://api.example#fragment",
        "https://api.example?",
        "https://api.example#",
        "https://api.example\\@other.example",
        "https://api.example/\npath",
        " https://api.example",
        "https://api.example/\x7fsecret",
        "https://2130706433",
        "https://0177.0.0.1",
        "https://0x7f.1",
        "https://0x7f000001",
        "https://2130706433.",
        "https://２１３０７０６４３３",
        "https://１２７。０。０。１",
        "https://[v1.internal.example]",
        "https://-invalid.example",
        "https://api..example",
        "https://api_.example",
        "https://api.example:0",
        "https://api.example:65536",
        "https://api.example:bad",
        "https://[::1]extra",
        "https://host.test",
        "https://host.invalid",
        "https://" + "a" * 64 + ".example",
        "https://" + ".".join(["a" * 63] * 4),
    ],
)
def test_invalid_endpoints_are_rejected_without_echo(address, allow_private):
    with pytest.raises(DomainError) as caught:
        network.validate_endpoint(address, allow_private=allow_private)
    assert caught.value.code == "INVALID_SERVICE_URL"
    assert caught.value.status_code == 422
    assert caught.value.message == "服务地址必须是无凭证和参数的 HTTP/HTTPS 地址"


@pytest.mark.parametrize(
    "source,expected",
    [
        ("https://ANY-SUPPLIER.Example.:443/api/v1/", "https://any-supplier.example/api/v1"),
        ("http://relay.example:80/v1/", "http://relay.example/v1"),
        ("HTTPS://api.example:8443/v1/", "https://api.example:8443/v1"),
        ("http://relay.example:3000/v1", "http://relay.example:3000/v1"),
        ("https://8.8.8.8/v1", "https://8.8.8.8/v1"),
        ("https://[2606:4700:4700:0:0:0:0:1111]/v1", "https://[2606:4700:4700::1111]/v1"),
        ("https://bücher.example/v1", "https://xn--bcher-kva.example/v1"),
        ("https://llm-api.reachany.cn/v1", "https://llm-api.reachany.cn/v1"),
    ],
)
def test_public_endpoint_normalization(source, expected):
    assert network.validate_endpoint(source) == expected
    assert not network.is_private_endpoint(source)


@pytest.mark.parametrize(
    "address",
    [
        "http://127.0.0.1:11434/v1",
        "http://localhost:3000/v1",
        "http://192.168.1.10:8080/v1",
        "http://[::1]:8000/v1",
        "http://one-api:3000/v1",
        "http://localhost.localdomain/v1",
        "http://gateway.local/v1",
        "http://api.internal/v1",
        "http://router.home.arpa/v1",
        "http://relay.localhost/v1",
        "http://169.254.1.1/v1",
        "http://[fe80::1]/v1",
        "http://198.18.0.1/v1",
        "http://[2001:2::1]/v1",
        "http://[::ffff:8.8.8.8]/v1",
        "http://[2002:0808:0808::1]/v1",
        "http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/v1",
    ],
)
def test_private_endpoints_require_explicit_permission(address):
    with pytest.raises(DomainError):
        network.validate_endpoint(address)
    assert network.validate_endpoint(address, allow_private=True)
    assert network.is_private_endpoint(address)


def test_signed_download_query_is_opt_in_and_preserves_original_host(monkeypatch):
    sent = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("DNS validation"))
    url = "https://cdn.example/result?signature=download-only"
    for allowed in (False, True):
        transport = network.PublicHTTPTransport(allow_query=allowed)
        transport.inner.close()
        transport.inner = httpx.MockTransport(
            lambda request: sent.append(request) or httpx.Response(200, content=b"result")
        )
        with httpx.Client(transport=transport, trust_env=False) as client:
            if not allowed:
                with pytest.raises(DomainError):
                    client.get(url)
            else:
                assert client.get(url).content == b"result"
    assert len(sent) == 1
    assert str(sent[0].url) == url
    assert sent[0].headers["host"] == "cdn.example"
    assert "sni_hostname" not in sent[0].extensions


@pytest.mark.parametrize("redirect", [False, True])
@pytest.mark.parametrize("url", ["https://api.example:8443/v1", "http://127.0.0.1:3000/v1"])
def test_transport_preserves_request_and_blocks_redirects(monkeypatch, redirect, url):
    sent, responses = [], []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("DNS validation"))

    def send(request):
        sent.append(request)
        response = httpx.Response(
            307 if redirect else 200, headers={"Location": "http://metadata.google.internal/"}
        )
        responses.append(response)
        return response

    with network.PublicHTTPTransport() as transport:
        transport.inner.close()
        transport.inner = httpx.MockTransport(send)
        request = httpx.Request("POST", url, headers={"Authorization": "Bearer synthetic-key"})
        if redirect:
            with pytest.raises(DomainError) as caught:
                transport.handle_request(request)
            assert caught.value.code == "SERVICE_REDIRECT_BLOCKED"
            assert responses[0].is_closed
        else:
            assert transport.handle_request(request).status_code == 200
        assert sent == [request]
        assert str(sent[0].url) == url
        assert "sni_hostname" not in request.extensions


def test_transport_rejects_private_probe_and_metadata_before_sending():
    for url, allow_private in [
        ("http://localhost:3000/v1", False),
        ("http://169.254.169.254/latest/meta-data", True),
    ]:
        with network.PublicHTTPTransport(allow_private=allow_private) as transport:
            transport.inner.close()
            transport.inner = httpx.MockTransport(lambda _: pytest.fail("unsafe request sent"))
            with pytest.raises(DomainError):
                transport.handle_request(httpx.Request("GET", url))


@pytest.mark.parametrize(
    "variable,url,proxy,bypass",
    [
        ("HTTPS_PROXY", "https://relay.example:8443/v1", "http://proxy.example:8080", ""),
        ("HTTP_PROXY", "http://relay.example:3000/v1", "http://proxy.example:8080", ""),
        ("ALL_PROXY", "https://relay.example/v1", "socks5://proxy.example:1080", ""),
        ("ALL_PROXY", "http://relay.example/v1", "socks5h://proxy.example:1080", ""),
        ("https_proxy", "https://relay.example/v1", "https://proxy.example:8443", ""),
        ("HTTPS_PROXY", "https://relay.example/v1", "http://proxy.example:8080", "relay.example"),
        (
            "HTTP_PROXY",
            "http://relay.example:3000/v1",
            "http://proxy.example:8080",
            "relay.example:3000",
        ),
        ("HTTPS_PROXY", "https://relay.example/v1", "http://proxy.example:8080", "*"),
        ("HTTP_PROXY", "http://[::1]:3000/v1", "http://proxy.example:8080", "::1"),
        ("HTTP_PROXY", "http://[::1]:3000/v1", "http://proxy.example:8080", "[::1]:3000"),
    ],
)
def test_environment_proxy_routing_and_pool_cleanup(
    monkeypatch, proxy_environment, variable, url, proxy, bypass
):
    made, sent, closed = [], [], []

    class Transport(httpx.BaseTransport):
        def __init__(self, *, trust_env, retries, proxy=None):
            assert trust_env and retries == 0
            self.proxy = proxy
            made.append(proxy)

        def handle_request(self, request):
            sent.append((self.proxy, request))
            # Exercise streaming decompression exactly once in the outer client.
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=httpx.ByteStream(gzip.compress(b"response")),
            )

        def close(self):
            closed.append(self.proxy)

    monkeypatch.setattr(network.httpx, "HTTPTransport", Transport)
    monkeypatch.setenv(variable, proxy)
    monkeypatch.setenv("NO_PROXY", bypass)
    expected = None if bypass else proxy
    with httpx.Client(transport=network.PublicHTTPTransport(), trust_env=False) as client:
        for _ in range(2):
            assert client.get(url).content == b"response"
        with pytest.raises(DomainError):
            client.get("http://169.254.169.254/")
    assert made == ([None] if bypass else [None, proxy])
    assert closed == made
    assert len(sent) == 2
    assert all(used == expected and str(req.url) == url for used, req in sent)


def test_missing_socks_support_is_reported_without_direct_fallback(monkeypatch, proxy_environment):
    def make_transport(*, trust_env, retries, proxy=None):
        if proxy:
            raise ImportError("socksio missing")
        return httpx.MockTransport(lambda _: pytest.fail("proxy was bypassed"))

    monkeypatch.setattr(network.httpx, "HTTPTransport", make_transport)
    monkeypatch.setenv("ALL_PROXY", "socks5://proxy.example:1080")
    monkeypatch.setenv("NO_PROXY", "")
    with network.PublicHTTPTransport() as transport, pytest.raises(httpx.ProxyError):
        transport.handle_request(httpx.Request("GET", "https://relay.example/v1"))


@pytest.mark.parametrize("error", [ValueError, httpx.InvalidURL])
def test_malformed_proxy_has_safe_diagnostic(monkeypatch, proxy_environment, error):
    def make_transport(*, trust_env, retries, proxy=None):
        if proxy:
            raise error("secret-proxy-password")
        return httpx.MockTransport(lambda _: pytest.fail("proxy was bypassed"))

    monkeypatch.setattr(network.httpx, "HTTPTransport", make_transport)
    monkeypatch.setenv("HTTPS_PROXY", "bad://secret-proxy-password@proxy.example")
    monkeypatch.setenv("NO_PROXY", "")
    with network.PublicHTTPTransport() as transport, pytest.raises(httpx.ProxyError) as caught:
        transport.handle_request(httpx.Request("GET", "https://relay.example/v1"))
    assert "secret-proxy-password" not in str(caught.value)


def test_real_tls_validates_original_hostname_without_ip_rewriting(monkeypatch, tmp_path):
    # Trusted local certificate, real TCP/TLS/HTTPcore; only socket routing is local.
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "api.example")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("api.example")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(private, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_file, key_file)
    sni, requests, targets, errors = [], [], [], []
    server_context.set_servername_callback(lambda sock, name, context: sni.append(name))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)

        def serve():
            try:
                peer, _ = listener.accept()
                with peer, server_context.wrap_socket(peer, server_side=True) as secured:
                    secured.settimeout(5)
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += secured.recv(4096)
                    requests.append(data)
                    secured.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
                    )
            except Exception as exc:
                errors.append(type(exc).__name__)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        original_connect = socket.create_connection

        def local_connection(address, *args, **kwargs):
            targets.append(address)
            assert address == ("api.example", 443)
            return original_connect(listener.getsockname(), *args, **kwargs)

        monkeypatch.setattr(socket, "create_connection", local_connection)
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        transport = network.PublicHTTPTransport()
        transport.inner.close()
        context = ssl.create_default_context(cafile=str(cert_file))
        transport.inner = httpx.HTTPTransport(verify=context, trust_env=False, retries=0)
        try:
            with httpx.Client(transport=transport, trust_env=False) as client:
                assert client.get("https://api.example/v1").json() == {}
        finally:
            thread.join(timeout=6)
        assert not thread.is_alive() and not errors
        assert targets == [("api.example", 443)] and sni == ["api.example"]
        assert b"Host: api.example\r\n" in requests[0]


@pytest.mark.parametrize("supplier", SUPPLIERS, ids=lambda preset: preset.kind + ":" + preset.id)
def test_all_official_presets_obey_the_same_static_url_policy(supplier):
    assert network.validate_endpoint(supplier.base_url) == supplier.base_url


@pytest.mark.parametrize(
    "supplier",
    [p for p in SUPPLIERS if p.kind == "text" and p.protocol == "openai_chat"],
    ids=lambda preset: preset.id,
)
def test_official_request_contract_and_invalid_json_rejection(stub_llm, settings, supplier):
    sent = []
    valid = StoryAnalysisContent(
        schema_version="1.0",
        summary="test",
        conflicts=[],
        characters=[],
        key_events=[{"title": "event", "description": "one event", "character_names": []}],
    )
    responses = [valid.model_dump_json(), '{"summary": 123}']

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": responses.pop(0)}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 8},
            },
        )

    service = stub_llm(respond)
    configuration = settings.model_copy(
        update={
            "llm_supplier": supplier.id,
            "llm_response_format": supplier.response_format,
            "llm_model": "selected-model-id",
            "llm_base_url": supplier.base_url,
        }
    )
    provider = OpenAICompatibleTextProvider(configuration, service=service)
    result, usage = dispatch_inference(
        configuration, ("FIXTURE",), lambda: provider.analyze("story")
    )
    assert result == valid
    body = sent[0]
    if supplier.response_format == "prompt_json":
        assert "response_format" not in body
    else:
        assert body["response_format"]["type"] == supplier.response_format
    assert body["model"] == configuration.llm_model
    if supplier.response_format == "json_schema":
        assert "max_completion_tokens" not in body and "max_tokens" not in body
        assert (
            body["response_format"]["json_schema"]["schema"]
            == StoryAnalysisContent.model_json_schema()
        )
    else:
        assert "max_tokens" not in body and "JSON Schema" in body["messages"][0]["content"]
    assert (body.get("thinking") == {"type": "disabled"}) == (supplier.id == "deepseek")
    assert (body.get("provider") == {"require_parameters": True}) == (supplier.id == "openrouter")
    assert (body.get("reasoning_split") is True) == (supplier.id == "minimax")
    assert usage.input_tokens == 4
    with pytest.raises(GatewayFailure) as caught:
        provider.analyze("story")
    assert caught.value.code == "INVALID_RESPONSE"
    assert caught.value.completed and not caught.value.not_accepted
    assert caught.value.usage == usage
    assert caught.value.usage.input_tokens == 4
    assert caught.value.usage.output_tokens == 8
    assert caught.value.usage.actual_cost is None
    assert str(caught.value) == "Model service call failed"
    assert len(sent) == 2
