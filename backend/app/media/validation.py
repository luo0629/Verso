"""Decode in a credential-free child with CPU, memory and wall-clock limits."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass

from app.core.errors import DomainError
from app.domain.file_policy import POLICIES, check_file_policy
from app.media.execution import MediaExecutionError, MediaObserver, execute_media
from app.media.limits import GENERATED_PROBE_SECONDS

PARSER_TIMEOUT = 20


@dataclass(frozen=True)
class ValidatedFile:
    data: bytes
    checksum: str
    media_type: str
    details: dict


def validate_file(
    data: bytes, purpose: str, name: str, media_type: str, checksum: str | None = None
) -> ValidatedFile:
    check_file_policy(purpose, name, media_type, len(data))
    digest = hashlib.sha256(data).hexdigest()
    if checksum is not None and digest != checksum:
        raise DomainError("INVALID_FILE", "文件哈希与声明不一致", 422)
    details = probe(data, media_type)
    return ValidatedFile(data, digest, media_type, details)


def _probe(
    data: bytes,
    media_type: str,
    *,
    operation: str,
    timeout: float,
    observer: MediaObserver | None,
) -> dict:
    policy = POLICIES.get(media_type)
    if policy is None:
        raise MediaExecutionError("PROBE_MEDIA_TYPE")
    if not data or (policy.max_bytes is not None and len(data) > policy.max_bytes):
        raise MediaExecutionError("PROBE_INPUT_LIMIT")
    raw = execute_media(operation, media_type, data, timeout=timeout, observer=observer)
    try:
        details = json.loads(raw)
    except ValueError:
        raise MediaExecutionError("INVALID_OUTPUT") from None
    if not isinstance(details, dict) or details.get("media_type") != media_type:
        raise MediaExecutionError("INVALID_OUTPUT")
    return details


def probe(data: bytes, media_type: str, *, observer: MediaObserver | None = None) -> dict:
    try:
        return _probe(
            data, media_type, operation="probe", timeout=PARSER_TIMEOUT, observer=observer
        )
    except MediaExecutionError as exc:
        if exc.reason == "BUSY":
            raise DomainError("VALIDATION_BUSY", "文件校验繁忙，请重试", 503) from None
        if exc.reason in {"PROBE_INPUT_LIMIT", "PROBE_MEDIA_TYPE"}:
            raise DomainError("INVALID_FILE", "文件类型或大小不符合允许范围", 422) from None
        raise DomainError("INVALID_FILE", "文件无效、不完整或超出安全解析限制", 422) from None


def probe_generated_media(
    data: bytes,
    media_type: str,
    *,
    cancelled: Callable[[], bool] | None = None,
    shot_video: bool = False,
    capture_tail: bool = False,
) -> dict:
    def observe(_progress: int | None) -> None:
        if cancelled is not None and cancelled():
            raise DomainError("MEDIA_IMPORT_CANCELLED", "本地媒体处理已取消", 409)

    observe(None)
    timeout = GENERATED_PROBE_SECONDS.get(media_type.partition("/")[0])
    if timeout is None:
        raise DomainError("MEDIA_FORMAT_UNSUPPORTED", "生成的媒体格式暂不支持", 422)
    try:
        return _probe(
            data,
            media_type,
            operation=("shot-tail-probe" if capture_tail else "shot-probe")
            if shot_video and media_type == "video/mp4"
            else "generated-probe",
            timeout=timeout,
            observer=observe if cancelled is not None else None,
        )
    except MediaExecutionError as exc:
        code, message, http_status = _GENERATED_PROBE_ERRORS.get(
            exc.reason, ("MEDIA_OUTPUT_INVALID", "生成的媒体文件未通过校验", 422)
        )
        raise DomainError(code, message, http_status) from None


_GENERATED_PROBE_ERRORS = {
    "TIME_LIMIT": ("MEDIA_VALIDATION_TIMEOUT", "本地媒体校验超时", 503),
    "BUSY": ("MEDIA_VALIDATION_BUSY", "本地媒体校验繁忙", 503),
    "UNAVAILABLE": ("MEDIA_VALIDATION_UNAVAILABLE", "本地媒体校验暂不可用", 503),
    "SANDBOX_UNAVAILABLE": ("MEDIA_VALIDATION_UNAVAILABLE", "本地媒体校验暂不可用", 503),
    "INVALID_OUTPUT": ("MEDIA_VALIDATION_UNAVAILABLE", "本地媒体校验暂不可用", 503),
    "FAILED": ("MEDIA_VALIDATION_UNAVAILABLE", "本地媒体校验暂不可用", 503),
    "MEMORY_LIMIT": ("MEDIA_MEMORY_LIMIT", "本地媒体处理内存不足", 422),
    "RESOURCE_LIMIT": ("MEDIA_RESOURCE_LIMIT", "本地媒体校验进程被系统终止", 422),
    "MEDIA_CORRUPTED": ("MEDIA_FILE_CORRUPTED", "生成的媒体文件损坏", 422),
    "MEDIA_UNSUPPORTED": ("MEDIA_FORMAT_UNSUPPORTED", "生成的媒体格式暂不支持", 422),
    "PROBE_MEDIA_TYPE": ("MEDIA_FORMAT_UNSUPPORTED", "生成的媒体格式暂不支持", 422),
}
