"""Bounded native media I/O, private durable outputs and read-only async recovery."""

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from struct import pack, pack_into
from time import sleep
from typing import cast
from urllib.parse import quote, urlsplit

import httpx
from pydantic import JsonValue

from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.dependencies import IMAGE_KINDS, text_design
from app.domain.generation_requests import GenerationResult, GenerationSpec
from app.domain.model_gateway import GatewayFailure, GatewayUsage
from app.domain.service_models import ImagePromptPolicy
from app.providers.chat import raise_for_provider_status, response_usage
from app.providers.media_cancel import CancellationReceipt
from app.providers.media_io import JSON_RESPONSE_LIMIT, media_timeout, read_provider_response
from app.providers.media_outputs import MediaOutput
from app.providers.media_query import ProviderLookup, QueryReceipt
from app.providers.media_submission import MediaImageInput, MediaSubmission, SubmissionReceipt
from app.providers.native_media_protocols import (
    ASYNC,
    KINDS,
    capabilities,
    query_path,
    submission,
)
from app.providers.network import PublicHTTPTransport, validate_endpoint
from app.providers.openai_image_sdk import image_response_request_id, stream_image_generation
from app.storage.objects import ObjectStorage

# Veo can return a complete MP4 as base64 in the operation response.
_VEO_OPERATION_LIMIT = 64 * 1024 * 1024
_OUTPUT_FETCH_RETRY_DELAYS = (5, 15, 30)


@dataclass(frozen=True)
class MediaConnection:
    configuration: dict
    api_key: str = field(repr=False)


def object_key(handle: str) -> str:
    return "provider-results/native/" + hashlib.sha256(handle.encode()).hexdigest()


def media_kind(data: bytes, fallback: str) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"ID3") or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224):
        return "audio/mpeg"
    if data[4:8] == b"ftyp":
        return "video/mp4"
    return fallback


# DashScope sometimes leaves these length placeholders in its downloaded mono PCM WAV.
_QWEN_WAV_STREAM_HEADER = pack("<4sI4s4sIHH", b"RIFF", 0x7FFFFFBF, b"WAVE", b"fmt ", 16, 1, 1)
_QWEN_WAV_STREAM_DATA = pack("<HH4sI", 2, 16, b"data", 0x7FFFFF9B)


def _finalize_qwen_wave(data: bytes) -> bytes:
    if (
        len(data) <= 44
        or len(data) > 0x7FFFFFBF
        or len(data) % 2
        or not data.startswith(_QWEN_WAV_STREAM_HEADER)
        or data[32:44] != _QWEN_WAV_STREAM_DATA
    ):
        return data
    wave = bytearray(data)
    pack_into("<I", wave, 4, len(data) - 8)
    pack_into("<I", wave, 40, len(data) - 44)
    return bytes(wave)


class NativeMediaProvider:
    supports_idempotency = False

    def __init__(
        self,
        settings: Settings,
        connection: MediaConnection,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.settings = settings
        self.connection = connection
        self.name = connection.configuration["protocol"]
        self.image_prompt = ImagePromptPolicy.model_validate(
            connection.configuration.get("image_prompt", {})
        )
        verified_refs = connection.configuration.get("verified_max_reference_images", 0)
        self.capabilities = capabilities(
            self.name,
            connection.configuration["model"],
            max_reference_images=(
                verified_refs
                if KINDS[self.name] == "IMAGE" and type(verified_refs) is int
                else None
            ),
        )
        self.transport = transport
        self.store = ObjectStorage(settings)

    def _headers(self) -> dict:
        secret = self.connection.api_key
        if self.name in {"gemini_image", "gemini_video", "veo"}:
            return {"x-goog-api-key": secret}
        scheme = "Token" if self.name == "vidu" else "Bearer"
        return {"Authorization": f"{scheme} {secret}"}

    def _read(
        self,
        method: str,
        url: str,
        *,
        payload: dict | None = None,
        extra: dict | None = None,
        download: bool = False,
        allow_query: bool = False,
        wait_for_response: bool = False,
        maximum: int | None = JSON_RESPONSE_LIMIT,
    ) -> tuple[bytes, str, dict]:
        target = httpx.URL(
            validate_endpoint(str(httpx.URL(url).copy_with(query=None)), allow_private=True)
        )
        base = httpx.URL(
            validate_endpoint(self.connection.configuration["base_url"], allow_private=True)
        )
        same_origin = (target.scheme, target.host, target.port) == (
            base.scheme,
            base.host,
            base.port,
        )
        if download and target.scheme == "http" and not same_origin:
            raise DomainError(
                "INVALID_SERVICE_URL", "下载地址必须使用 HTTPS 或与已保存服务同源", 422
            )
        headers = {"Accept-Encoding": "identity"}
        if not download or (self.name in {"gemini_image", "gemini_video", "veo"} and same_origin):
            headers.update(self._headers())
        headers.update(extra or {})
        multipart = self.name == "cloudflare_image" and method == "POST"
        with (
            httpx.Client(
                timeout=media_timeout(
                    self.settings.media_execution_policy.call_timeout_seconds, wait_for_response
                ),
                transport=self.transport
                or PublicHTTPTransport(
                    self.settings.llm_dns_timeout_seconds,
                    allow_query=download or allow_query,
                    allow_private=not download or same_origin,
                ),
                trust_env=False,
                follow_redirects=False,
            ) as client,
            client.stream(
                method,
                url,
                json=None if multipart else payload,
                files=payload if multipart else None,
                headers=headers,
            ) as response,
        ):
            return (
                read_provider_response(response, maximum=maximum),
                response.headers.get("content-type", "").split(";")[0],
                dict(response.headers),
            )

    def _json(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        extra: dict | None = None,
        *,
        wait_for_response: bool = False,
        maximum: int | None = JSON_RESPONSE_LIMIT,
    ) -> dict:
        base = validate_endpoint(self.connection.configuration["base_url"], allow_private=True)
        raw, _, _ = self._read(
            method,
            base + path,
            payload=body,
            extra=extra,
            allow_query=method == "GET" and "?" in path,
            maximum=maximum,
            wait_for_response=wait_for_response,
        )
        return self._parse_json(method, raw)

    def _parse_json(self, method: str, raw: bytes) -> dict:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise GatewayFailure("INVALID_RESPONSE")
        status = 200
        if self.name == "cloudflare_image":
            if value.get("success") is False:
                raise_for_provider_status(httpx.Response(400), value)
            if value.get("success") is not True or not isinstance(value.get("result"), dict):
                raise GatewayFailure("INVALID_RESPONSE")
        elif self.name == "kling":
            code = value.get("code", 0)
            if type(code) is not int:
                raise GatewayFailure("INVALID_RESPONSE")
            if 1000 <= code < 1100:
                status = 401
            elif 1100 <= code < 1200:
                status = 402
            elif code in {1302, 1303, 1304}:
                status = 429
            elif code:
                status = 400
        elif self.name == "minimax_video":
            code = value.get("base_resp", {}).get("status_code", 0)
            if type(code) is not int:
                raise GatewayFailure("INVALID_RESPONSE")
            if code:
                status = {1002: 429, 1004: 401, 1008: 402, 2049: 401}.get(code, 400)
        elif self.name == "vidu" and method == "POST" and value.get("state") == "failed":
            raise GatewayFailure("PROVIDER_FAILED", completed=True, usage=response_usage(value))
        elif method == "POST" and (
            value.get("error") or (value.get("code") and value.get("code") not in {"200", 200})
        ):
            raise_for_provider_status(httpx.Response(400), {"error": value.get("error", value)})
        if status != 200:
            raise_for_provider_status(httpx.Response(status), value)
        return value

    def _spec(self, request: MediaSubmission) -> GenerationSpec:
        spec = GenerationSpec.model_validate(request.snapshot["context"]["generation"])
        configuration = self.connection.configuration
        if (
            spec.provider != self.name
            or spec.model != configuration["model"]
            or spec.model_config_version != configuration["configuration_version"]
            or request.snapshot["context"].get("provider_configuration") != configuration
        ):
            raise DomainError("MEDIA_SERVICE_CONFIG_CHANGED", "媒体任务与冻结的账号配置不匹配", 409)
        return spec

    def _fetch_output(self, source: str, *, retry: bool) -> bytes:
        # Async results are retried by the read-only reconciliation worker.
        delays = iter(_OUTPUT_FETCH_RETRY_DELAYS if retry else ())
        while True:
            try:
                data, _, _ = self._read("GET", source, download=True, maximum=None)
                return data
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                pass
            except GatewayFailure as exc:
                if exc.code not in {"PROVIDER_UNAVAILABLE", "PROVIDER_RATE_LIMITED"}:
                    raise
            delay = next(delays, None)
            if delay is None:
                raise GatewayFailure("MEDIA_DOWNLOAD_FAILED")
            sleep(delay)

    def _success(
        self, request: MediaSubmission, sources: list[tuple[str, str]], usage: dict | None = None
    ) -> GenerationResult:
        task = KINDS[self.name]
        if len(sources) != 1:
            raise GatewayFailure("INVALID_RESPONSE")
        handles = []
        for index, (source, hint) in enumerate(sources):
            if source.startswith(("http://", "https://")):
                if len(source) > 8192 or urlsplit(source).fragment:
                    raise GatewayFailure("INVALID_RESPONSE")
                data = self._fetch_output(source, retry=request.wait_for_response)
            else:
                data = base64.b64decode(source, validate=True)
            if not data:
                raise GatewayFailure("INVALID_RESPONSE")
            kind = media_kind(data, hint)
            if self.name == "qwen_audio_tts" and kind == "audio/wav":
                data = _finalize_qwen_wave(data)
            suffix = {
                "image/png": "png",
                "image/jpeg": "jpeg",
                "audio/wav": "wav",
                "audio/mpeg": "mp3",
                "audio/ogg": "opus",
                "audio/flac": "flac",
                "video/mp4": "mp4",
            }.get(kind)
            if suffix is None:
                raise GatewayFailure("INVALID_RESPONSE")
            checksum = hashlib.sha256(data).hexdigest()
            handle = (
                f"native/{self.name}/{request.job_id.hex}/{request.attempt_id.hex}/"
                f"{index}/{checksum}.{suffix}"
            )
            key = object_key(handle)
            try:
                self.store.put(key, data, kind)
            except DomainError as exc:
                if exc.code != "OBJECT_EXISTS" or self.store.read(key, None, checksum) != data:
                    raise GatewayFailure("STORAGE_FAILED") from None
            handles.append(handle)
        measured: dict[str, JsonValue] = {"images": 1} if task == "IMAGE" else {}
        for key, value in (usage if isinstance(usage, dict) else {}).items():
            if (
                key in {"input_tokens", "output_tokens", "total_tokens", "seconds", "characters"}
                and type(value) in {int, float}
                and 0 <= value <= 10**10
            ):
                measured[key] = value
        return GenerationResult(output_handles=handles, usage=measured)

    def _sources(self, value: dict) -> list[tuple[str, str]]:
        if self.name == "cloudflare_image":
            image = value["result"].get("image")
            if not isinstance(image, str) or not image or ":" in image:
                raise GatewayFailure("INVALID_RESPONSE")
            return [(image, "")]
        if self.name == "dashscope_image":
            return [
                (source, "image/png")
                for choice in value["output"]["choices"]
                for part in choice["message"]["content"]
                if isinstance(source := part.get("image"), str)
                and source.startswith(("http://", "https://"))
            ]
        if self.name == "gemini_image":
            candidates = value.get("candidates", [])
            return [
                (part["inlineData"]["data"], part["inlineData"].get("mimeType", "image/png"))
                for candidate in candidates
                for part in candidate.get("content", {}).get("parts", [])
                if "inlineData" in part
            ]
        if self.name == "gemini_video":
            return [
                (part.get("uri") or part.get("data", ""), part.get("mime_type", "video/mp4"))
                for step in value.get("steps", [])
                if step.get("type") == "model_output"
                for part in step.get("content", [])
                if part.get("type") == "video"
            ]
        if self.name in {"qwen_tts", "qwen_audio_tts"}:
            source = value["output"]["audio"]["url"]
            if (
                self.name == "qwen_audio_tts"
                and source.startswith("http://")
                and re.fullmatch(
                    r"[a-z0-9-]+\.oss-(?:cn-beijing|ap-southeast-1)\.aliyuncs\.com",
                    urlsplit(source).netloc,
                )
            ):
                # DashScope can return HTTP OSS links. Preserve the signed path and query.
                source = "https://" + source.removeprefix("http://")
            return [(source, "audio/wav")]
        items = (
            value.get("images", []) if self.name == "siliconflow_image" else value.get("data", [])
        )
        return [(item.get("b64_json") or item.get("url", ""), "image/png") for item in items]

    def _image_inputs(self, request: MediaSubmission) -> tuple[MediaImageInput, ...]:
        references = request.snapshot["context"].get("video_images", [])
        inputs = request.snapshot.get("inputs", [])
        if not isinstance(references, list) or not isinstance(inputs, list):
            raise DomainError("INVALID_GENERATION_INPUT", "媒体参考图缺少冻结引用", 409)
        sources: dict[str, str] = {}
        motion_sources: dict[str, str] = {}
        for item in inputs:
            if not isinstance(item, dict):
                raise DomainError("INVALID_GENERATION_INPUT", "媒体输入清单无效", 409)
            if item.get("asset_type") in IMAGE_KINDS and not (
                KINDS[self.name] == "IMAGE" and text_design(item)
            ):
                identity = item["source_asset_version_id"]
                if identity in sources and sources[identity] != item["checksum"]:
                    raise DomainError("INVALID_GENERATION_INPUT", "媒体参考图版本不一致", 409)
                sources[identity] = item["checksum"]
                for selector in item.get("selectors", []):
                    if selector.startswith("motion-end:"):
                        motion_sources[identity] = selector.removeprefix("motion-end:")
        if (
            not isinstance(request.image_inputs, tuple)
            or len(references) != len(sources)
            or len(references) != len(request.image_inputs)
        ):
            raise DomainError("INVALID_GENERATION_INPUT", "媒体参考图数量与冻结输入不匹配", 409)
        seen = set()
        for reference, image in zip(references, request.image_inputs, strict=True):
            if not isinstance(reference, dict) or not isinstance(image, MediaImageInput):
                raise DomainError("INVALID_GENERATION_INPUT", "媒体参考图引用无效", 409)
            identity = reference.get("asset_version_id")
            source_checksum = reference.get("checksum")
            if identity in motion_sources:
                if (
                    image.role != "reference_image"
                    or not reference.get("frame_id")
                    or reference.get("video_version_id") != motion_sources[identity]
                ):
                    raise DomainError("INVALID_GENERATION_INPUT", "视频末帧与冻结依赖不符", 409)
                source_checksum = reference.get("source_checksum")
            if (
                reference.get("kind") != "CONTROLLED_IMAGE"
                or identity in seen
                or identity not in sources
                or source_checksum != sources[identity]
                or reference.get("role") != image.role
                or reference.get("media_type") != image.media_type
                or not isinstance(image.data, bytes)
                or type(reference.get("byte_size")) is not int
                or reference["byte_size"] != len(image.data)
                or reference["checksum"] != hashlib.sha256(image.data).hexdigest()
            ):
                raise DomainError("INVALID_GENERATION_INPUT", "媒体参考图与冻结版本不匹配", 409)
            seen.add(identity)
        return request.image_inputs

    def _submit_image_json(
        self, path: str, body: dict, wait_for_response: bool
    ) -> tuple[dict | None, str | None]:
        base = validate_endpoint(self.connection.configuration["base_url"], allow_private=True)
        api_key = self.connection.api_key
        with stream_image_generation(
            base_url=base,
            path=path,
            api_key=api_key,
            parameters=body,
            timeout=media_timeout(
                self.settings.media_execution_policy.call_timeout_seconds, wait_for_response
            ),
            transport=self.transport or PublicHTTPTransport(self.settings.llm_dns_timeout_seconds),
        ) as response:
            request_id = image_response_request_id(response, api_key)
            try:
                return self._parse_json(
                    "POST", read_provider_response(response, maximum=None)
                ), request_id
            except GatewayFailure as exc:
                if request_id is None or exc.not_accepted or exc.completed:
                    raise
            except (httpx.HTTPError, ValueError):
                if request_id is None:
                    raise
            # We can correlate the submission, but cannot infer a final outcome.
            return None, request_id

    def submit(self, request: MediaSubmission) -> SubmissionReceipt:
        completed = False
        try:
            spec = self._spec(request)
            path, body, extra = submission(
                spec,
                self._image_inputs(request),
                image_prompt=self.image_prompt,
                max_reference_images=(
                    self.capabilities.max_reference_images if KINDS[self.name] == "IMAGE" else None
                ),
            )
            self.store.check()
        except (DomainError, KeyError, TypeError, ValueError):
            raise GatewayFailure("INPUT_INVALID", not_accepted=True) from None
        try:
            if self.name in {"openai_tts", "siliconflow_tts"}:
                raw, kind, _ = self._read(
                    "POST",
                    self.connection.configuration["base_url"] + path,
                    payload=body,
                    extra=extra,
                    wait_for_response=request.wait_for_response,
                    maximum=None,
                )
                completed = True
                fallback = {
                    "wav": "audio/wav",
                    "mp3": "audio/mpeg",
                    "opus": "audio/ogg",
                    "flac": "audio/flac",
                }[cast(str, spec.output_spec.get("format", "wav"))]
                result = self._success(
                    request,
                    [
                        (
                            base64.b64encode(raw).decode(),
                            kind if kind.startswith("audio/") else fallback,
                        )
                    ],
                )
                return SubmissionReceipt(status="SUCCEEDED", result=result)
            request_id = None
            if self.name == "openai_image":
                value, request_id = self._submit_image_json(path, body, request.wait_for_response)
                if value is None:
                    return SubmissionReceipt(
                        status="RESULT_UNKNOWN", request_id=request_id, error_code="RESULT_UNKNOWN"
                    )
            else:
                value = self._json(
                    "POST",
                    path,
                    body,
                    extra,
                    wait_for_response=request.wait_for_response,
                    maximum=None
                    if self.name not in ASYNC and KINDS[self.name] in {"IMAGE", "VIDEO"}
                    else JSON_RESPONSE_LIMIT,
                )
            if self.name in ASYNC:
                identity = value.get("id") or value.get("request_id")
                if self.name == "wan":
                    identity = value.get("output", {}).get("task_id")
                elif self.name == "kling":
                    identity = value.get("data", {}).get("id")
                elif self.name in {"vidu", "minimax_video"}:
                    identity = value.get("task_id")
                elif self.name == "veo":
                    name = value.get("name", "")
                    if not re.fullmatch(
                        r"(?:models/[A-Za-z0-9_-]+/)?operations/[A-Za-z0-9_-]+", name
                    ):
                        raise GatewayFailure("INVALID_RESPONSE")
                    identity = "op_" + base64.urlsafe_b64encode(name.encode()).decode().rstrip("=")
                if not isinstance(identity, str) or not re.fullmatch(
                    r"[A-Za-z0-9_.:-]{1,200}", identity
                ):
                    raise GatewayFailure("INVALID_RESPONSE")
                return SubmissionReceipt(status="SUBMITTED", request_id=identity)
            completed = True
            return SubmissionReceipt(
                status="SUCCEEDED",
                request_id=request_id,
                result=self._success(request, self._sources(value), value.get("usage")),
            )
        except (httpx.HTTPError, DomainError, KeyError, TypeError, ValueError, AttributeError):
            raise GatewayFailure(
                "INVALID_RESPONSE",
                completed=completed,
                usage=GatewayUsage(images=1 if KINDS[self.name] == "IMAGE" else None)
                if completed
                else None,
            ) from None
        except GatewayFailure as exc:
            if not completed:
                raise
            # A failed result download cannot turn accepted generation into a free rejection.
            code = exc.code if exc.code == "MEDIA_DOWNLOAD_FAILED" else "INVALID_RESPONSE"
            raise GatewayFailure(
                code,
                completed=True,
                usage=GatewayUsage(images=1 if KINDS[self.name] == "IMAGE" else None),
            ) from exc

    def query(self, lookup: ProviderLookup) -> QueryReceipt:
        request = lookup.submission
        if self.name not in ASYNC or request is None:
            return QueryReceipt(status="UNSUPPORTED")
        try:
            spec = self._spec(request)
            if lookup.provider != self.name or lookup.model != spec.model:
                return QueryReceipt(status="INVALID_RESPONSE")
            value = self._json(
                "GET",
                query_path(self.name, lookup.request_id),
                maximum=_VEO_OPERATION_LIMIT if self.name == "veo" else JSON_RESPONSE_LIMIT,
            )
            if self.name == "veo":
                if not value.get("done"):
                    return QueryReceipt(status="RUNNING")
                if value.get("error"):
                    return QueryReceipt(status="FAILED", error_code="PROVIDER_FAILED")
                response = value.get("response", {})
                samples = response.get("generateVideoResponse", {}).get("generatedSamples", [])
                sources = [(item["video"]["uri"], "video/mp4") for item in samples]
                if not sources:
                    inline = [video["bytesBase64Encoded"] for video in response.get("videos", [])]
                    if any(
                        not isinstance(data, str) or data.startswith("https://") for data in inline
                    ):
                        return QueryReceipt(status="INVALID_RESPONSE")
                    sources = [(data, "video/mp4") for data in inline]
            else:
                output = value.get("output", value)
                if self.name == "kling":
                    tasks = value.get("data", {})
                    output = tasks[0] if isinstance(tasks, list) else tasks
                    status = str(output.get("status", "")).lower()
                    if status not in {"succeeded", "failed"}:
                        return QueryReceipt(status="RUNNING")
                elif self.name == "vidu":
                    status = str(value.get("state", "")).lower()
                    if status in {"created", "queueing", "processing", "running", "pending"}:
                        return QueryReceipt(status="RUNNING")
                    if status not in {"success", "failed"}:
                        return QueryReceipt(status="UNKNOWN")
                elif self.name == "minimax_video":
                    status = str(value.get("status", "")).lower()
                    if status not in {"fail", "failed", "success", "succeeded"}:
                        return QueryReceipt(status="RUNNING")
                else:
                    status = str(
                        output.get("task_status", value.get("task_status", value.get("status", "")))
                    ).lower()
                if status in {"queued", "running", "processing", "pending", "submitted"}:
                    return QueryReceipt(status="RUNNING")
                if status in {"cancelled", "canceled"}:
                    return QueryReceipt(status="CANCELLED")
                if status in {"failed", "fail"}:
                    return QueryReceipt(status="FAILED", error_code="PROVIDER_FAILED")
                if status not in {"succeeded", "success", "done"}:
                    return QueryReceipt(status="UNKNOWN")
                if self.name == "seedance":
                    sources = [(value["content"]["video_url"], "video/mp4")]
                elif self.name == "wan":
                    sources = [(output["video_url"], "video/mp4")]
                elif self.name == "cogvideo":
                    sources = [(item["url"], "video/mp4") for item in value["video_result"]]
                elif self.name == "kling":
                    urls = [
                        item
                        for item in output["outputs"]
                        if isinstance(item.get("url"), str) and item["url"]
                    ]
                    video = next((item for item in urls if item.get("type") == "video"), None)
                    sources = [((video or urls[0])["url"], "video/mp4")]
                elif self.name == "vidu":
                    sources = [(value["creations"][0]["url"], "video/mp4")]
                elif self.name == "minimax_video":
                    file_id = value["file_id"]
                    if type(file_id) is int:
                        file_id = str(file_id)
                    if not isinstance(file_id, str) or not 1 <= len(file_id) <= 200:
                        return QueryReceipt(status="INVALID_RESPONSE")
                    file = self._json("GET", f"/files/retrieve?file_id={quote(file_id, safe='')}")
                    sources = [(file["file"]["download_url"], "video/mp4")]
                else:
                    if value.get("video", {}).get("respect_moderation") is False:
                        return QueryReceipt(status="FAILED", error_code="PROVIDER_REJECTED")
                    sources = [(value["video"]["url"], "video/mp4")]
            return QueryReceipt(
                status="SUCCEEDED", result=self._success(request, sources, value.get("usage"))
            )
        except (httpx.HTTPError, DomainError, GatewayFailure):
            return QueryReceipt(status="QUERY_FAILED")
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return QueryReceipt(status="INVALID_RESPONSE")

    def cancel(self, lookup: ProviderLookup) -> CancellationReceipt:
        # These adapters only declare authoritative query support. A local cancel
        # intent never becomes a fabricated remote cancellation confirmation.
        return CancellationReceipt(status="UNSUPPORTED")

    def download(self, request: MediaSubmission, handle: str, max_bytes: int | None) -> MediaOutput:
        prefix = f"native/{self.name}/{request.job_id.hex}/{request.attempt_id.hex}/"
        match = re.fullmatch(
            re.escape(prefix) + r"0/([a-f0-9]{64})\.(png|jpeg|wav|mp3|opus|flac|mp4)", handle
        )
        if match is None:
            raise DomainError("MEDIA_OUTPUT_UNAVAILABLE", "结果标识不属于当前媒体尝试", 422)
        kind = {
            "png": "image/png",
            "jpeg": "image/jpeg",
            "wav": "audio/wav",
            "mp3": "audio/mpeg",
            "opus": "audio/ogg",
            "flac": "audio/flac",
            "mp4": "video/mp4",
        }[match[2]]
        return MediaOutput(
            self.store.read_generated_media(object_key(handle), max_bytes, match[1]), kind
        )
