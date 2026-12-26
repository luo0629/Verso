"""Static model-service URL validation and proxy-aware HTTP transport."""

import re
import socket
from ipaddress import ip_address
from threading import Lock
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass

import httpx

from app.core.errors import DomainError


def validate_endpoint(url: str, *, allow_private: bool = False) -> str:
    try:
        if any(ord(char) <= 32 or ord(char) == 127 for char in url) or "\\" in url:
            raise ValueError from None
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        raw_host = parts.hostname
        port = parts.port
        if (
            scheme not in {"http", "https"}
            or not raw_host
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or "?" in url
            or "#" in url
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError from None
        try:
            ip = ip_address(raw_host)
        except ValueError:
            if "[" in parts.netloc or "]" in parts.netloc:
                raise ValueError from None
            host = raw_host.rstrip(".").encode("idna").decode().lower()
            # IDNA can fold Unicode digits and separators into numeric IPv4 forms.
            for candidate in (raw_host.rstrip("."), host):
                try:
                    socket.inet_aton(candidate)
                except OSError:
                    pass
                else:
                    raise ValueError from None
            if (
                len(host) > 253
                or not all(
                    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in host.split(".")
                )
                or host in {"metadata.google.internal", "metadata.goog", "metadata.azure.internal"}
                or host.endswith((".test", ".invalid"))
            ):
                raise ValueError from None
            local = (
                host in {"localhost", "localhost.localdomain"}
                or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))
                or "." not in host
            )
            if local and not allow_private:
                raise ValueError from None
            canonical_host = host
        else:
            mapped = getattr(ip, "ipv4_mapped", None)
            destination = mapped or ip
            if (
                str(destination) == "169.254.169.254"
                or destination.is_unspecified
                or destination.is_multicast
            ):
                raise ValueError from None
            if not allow_private and (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or mapped
                or getattr(ip, "sixtofour", None)
                or getattr(ip, "teredo", None)
            ):
                raise ValueError from None
            if ip.version == 6:
                # urlsplit accepts trailing text after a closing IPv6 bracket.
                suffix = parts.netloc[len(raw_host) + 2 :]
                if suffix != "" and not re.fullmatch(r":[0-9]+", suffix):
                    raise ValueError from None
                canonical_host = f"[{ip.compressed}]"
            else:
                canonical_host = ip.compressed
        netloc = canonical_host
        if port is not None and port != (443 if scheme == "https" else 80):
            netloc += f":{port}"
        return urlunsplit((scheme, netloc, parts.path.rstrip("/"), "", ""))
    except (ValueError, UnicodeError):
        raise DomainError(
            "INVALID_SERVICE_URL", "服务地址必须是无凭证和参数的 HTTP/HTTPS 地址", 422
        ) from None


def is_private_endpoint(url: str) -> bool:
    canonical = validate_endpoint(url, allow_private=True)
    try:
        validate_endpoint(canonical)
    except DomainError:
        return True
    return False


class _EnvProxyTransport(httpx.BaseTransport):
    """Keep URL guards outside every direct and environment-proxy connection."""

    def __init__(self):
        self.direct = httpx.HTTPTransport(trust_env=True, retries=0)
        self.proxies: dict[str, httpx.HTTPTransport] = {}
        self._lock = Lock()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        proxies = getproxies()
        proxy = None
        if not (proxy_bypass(request.url.host) or proxy_bypass(request.url.netloc.decode("ascii"))):
            proxy = proxies.get(request.url.scheme) or proxies.get("all")
        if not proxy:
            return self.direct.handle_request(request)
        if "://" not in proxy:
            proxy = "http://" + proxy
        with self._lock:
            transport = self.proxies.get(proxy)
            if transport is None:
                try:
                    transport = httpx.HTTPTransport(trust_env=True, retries=0, proxy=proxy)
                except ImportError:
                    raise httpx.ProxyError("SOCKS 代理需要安装 httpx[socks] 支持") from None
                except (ValueError, httpx.InvalidURL):
                    raise httpx.ProxyError("系统代理地址无效，请检查代理配置") from None
                self.proxies[proxy] = transport
        return transport.handle_request(request)

    def close(self) -> None:
        self.direct.close()
        for transport in self.proxies.values():
            transport.close()


class PublicHTTPTransport(httpx.BaseTransport):
    def __init__(
        self, dns_timeout: float = 5, *, allow_query: bool = False, allow_private: bool = True
    ):
        self.allow_query = allow_query
        self.allow_private = allow_private
        self.inner: httpx.BaseTransport = _EnvProxyTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        validate_endpoint(
            str(request.url.copy_with(query=None)) if self.allow_query else str(request.url),
            allow_private=self.allow_private,
        )
        response = self.inner.handle_request(request)
        if response.is_redirect:
            response.close()
            raise DomainError(
                "SERVICE_REDIRECT_BLOCKED", "模型服务返回重定向，请填写最终服务地址", 502
            )
        return response

    def close(self) -> None:
        self.inner.close()


def gemini_model_path(model: str) -> str:
    return "models/" + quote(model.removeprefix("models/"), safe="")
