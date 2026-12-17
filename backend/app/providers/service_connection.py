"""Read-only connection checks for the model service settings form."""

import json
import time
from dataclasses import dataclass
from functools import partial
from threading import BoundedSemaphore
from typing import Literal
from urllib.parse import urlencode

import httpx

from app.core.errors import DomainError
from app.providers.llm_transport import gemini_model_path
from app.providers.media_io import bounded_call
from app.providers.network import PublicHTTPTransport, validate_endpoint

_MODEL_LIST_PROTOCOLS = {
    "openai_chat",
    "openai_image",
    "openai_tts",
    "siliconflow_image",
    "siliconflow_tts",
}
_GEMINI_MODEL_PROTOCOLS = {"gemini", "gemini_image", "gemini_video", "veo"}
_PROBE_TASK_ID = "verso-connection-probe"
_VIDEO_PROBE_PATHS = {
    "seedance": "/contents/generations/tasks?page_size=1",
    "cogvideo": f"/async-result/{_PROBE_TASK_ID}",
    "wan": f"/tasks/{_PROBE_TASK_ID}",
    "kling": "/account/costs",
    "vidu": "/ent/v2/tasks?pager.pagesz=1",
    "minimax_video": f"/query/video_generation?task_id={_PROBE_TASK_ID}",
}
_TASK_LOOKUP_PROBES = {"cogvideo", "wan", "minimax_video"}
_PROBE_SLOTS = BoundedSemaphore(4)
_RESPONSE_LIMIT = 512 * 1024


@dataclass(frozen=True)
class ConnectionCheck:
    status: Literal["model_found", "reachable", "failed"]
    message: str


def _read_metadata(response: httpx.Response) -> dict:
    raw = bytearray()
    # Only inspect bounded, uncompressed metadata. Provider bodies stay server-side.
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        return {}
    for chunk in response.iter_raw(chunk_size=16 * 1024):
        if len(raw) + len(chunk) > _RESPONSE_LIMIT:
            return {}
        raw.extend(chunk)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _model_found(response: httpx.Response, model: str, protocol: str) -> bool:
    payload = _read_metadata(response)
    if protocol == "cloudflare_image":
        models = payload.get("result")
        if payload.get("success") is False:
            raise DomainError("SERVICE_PROBE_FAILED", "模型查询失败，请检查账号和令牌权限", 422)
        return isinstance(models, list) and any(
            isinstance(row, dict) and row.get("name") == model for row in models
        )
    if protocol in _GEMINI_MODEL_PROTOCOLS:
        return payload.get("name") == "models/" + model.removeprefix("models/")
    models = payload.get("data")
    return isinstance(models, list) and any(
        isinstance(row, dict) and row.get("id") == model for row in models
    )


def _video_probe_error(response: httpx.Response, protocol: str) -> str | None:
    if protocol == "kling":
        code = _read_metadata(response).get("code")
        if type(code) is int and 1000 <= code < 1100:
            return "服务拒绝访问，API Key 无效。"
    elif protocol == "minimax_video":
        base = _read_metadata(response).get("base_resp")
        code = base.get("status_code") if isinstance(base, dict) else None
        if code in (1004, 2049):
            return "服务拒绝访问，API Key 无效。"
        if code == 1008:
            return "服务账号余额不足。"
    return None


def _check(
    base_url: str,
    protocol: str,
    model: str,
    api_key: str,
    dns_timeout: float,
    *,
    allow_private: bool = False,
) -> ConnectionCheck:
    base = validate_endpoint(base_url, allow_private=allow_private)
    gemini = protocol in _GEMINI_MODEL_PROTOCOLS
    video = protocol in _VIDEO_PROBE_PATHS
    suffix = ""
    headers = {"Accept-Encoding": "identity"}
    if gemini:
        if model.removeprefix("models/") in {"", ".", ".."}:
            raise DomainError("INVALID_SERVICE_MODEL", "请填写有效的模型 ID", 422)
        suffix = "/" + gemini_model_path(model)
        headers["x-goog-api-key"] = api_key
    else:
        if video:
            suffix = _VIDEO_PROBE_PATHS[protocol]
        elif protocol == "cloudflare_image":
            suffix = "/ai/models/search?" + urlencode({"search": model})
        elif protocol in _MODEL_LIST_PROTOCOLS:
            suffix = "/models"
        headers["Authorization"] = ("Token " if protocol == "vidu" else "Bearer ") + api_key
    if protocol == "kling":
        end = time.time_ns() // 1_000_000
        suffix += f"?start_time={end - 86_400_000}&end_time={end}"
        headers["Content-Type"] = "application/json"

    with (
        httpx.Client(
            transport=PublicHTTPTransport(
                min(dns_timeout, 4),
                allow_query="?" in suffix,
                allow_private=allow_private,
            ),
            timeout=4,
            trust_env=False,
            follow_redirects=False,
        ) as client,
        client.stream("GET" if suffix else "HEAD", base + suffix, headers=headers) as response,
    ):
        status = response.status_code
        if status in (401, 403):
            return ConnectionCheck("failed", "服务拒绝访问，请检查 API Key 和账号权限。")
        if status == 429:
            return ConnectionCheck("failed", "服务商限制了请求频率，请稍后重试。")
        if video:
            error = _video_probe_error(response, protocol)
            if error:
                return ConnectionCheck("failed", error)
            if response.is_success or (protocol in _TASK_LOOKUP_PROBES and status in (400, 404)):
                return ConnectionCheck(
                    "reachable", "服务可达，已执行只读视频接口检测。生成权限以实际调用为准。"
                )
        if video or (status >= 400 and status not in (404, 405, 501)):
            return ConnectionCheck(
                "failed", f"服务未通过检测（HTTP {status}），请检查地址、协议和凭证。"
            )
        if not suffix:
            return ConnectionCheck("reachable", "服务可达。当前协议的检测仅确认地址有响应。")
        if response.is_success and _model_found(response, model, protocol):
            return ConnectionCheck(
                "model_found", "服务可达，已查到该模型。生成权限以实际调用为准。"
            )
        return ConnectionCheck(
            "reachable", "服务可达，模型查询未能确认此模型。请核对 Base URL、协议和模型 ID。"
        )


def probe_connection(
    base_url: str,
    protocol: str,
    model: str,
    api_key: str,
    dns_timeout: float,
    *,
    allow_private: bool = False,
) -> ConnectionCheck:
    if not api_key or any(not 33 <= ord(char) <= 126 for char in api_key):
        raise DomainError("INVALID_SERVICE_KEY", "请检查 API Key 是否包含空格或无效字符", 422)
    try:
        return bounded_call(
            partial(
                _check, base_url, protocol, model, api_key, dns_timeout, allow_private=allow_private
            ),
            8,
            slots=_PROBE_SLOTS,
        )
    except DomainError as exc:
        if exc.code == "SERVICE_REDIRECT_BLOCKED":
            return ConnectionCheck(
                "reachable", "服务已响应，但检测遇到重定向。请按服务商文档核对 Base URL。"
            )
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise DomainError("SERVICE_PROBE_TIMEOUT", "连接检测超时或繁忙，请稍后重试", 503) from None
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
        raise DomainError(
            "SERVICE_PROBE_UNAVAILABLE", "无法连接服务，请检查 Base URL 和服务端网络", 502
        ) from None
