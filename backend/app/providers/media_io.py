"""Bound worker waiting and normalize native provider responses."""

import json
from collections.abc import Callable
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import cast

import httpx

from app.core.errors import DomainError
from app.domain.model_gateway import GatewayFailure
from app.providers.chat import raise_for_provider_status

JSON_RESPONSE_LIMIT = 2 * 1024 * 1024
_CAPACITY = BoundedSemaphore(32)


class ProviderIOCapacity(TimeoutError):
    """Local capacity was unavailable before the adapter was invoked."""


def media_timeout(seconds: float, wait_for_response: bool) -> httpx.Timeout:
    return httpx.Timeout(seconds, read=None if wait_for_response else seconds)


def bounded_call[T](
    call: Callable[[], T],
    seconds: float | None,
    *,
    slots: BoundedSemaphore = _CAPACITY,
    cancelled: Callable[[], bool] | None = None,
) -> T:
    if seconds is not None and seconds <= 0:
        raise TimeoutError("Provider call deadline reached")
    if cancelled is not None and cancelled():
        raise DomainError("MEDIA_IMPORT_CANCELLED", "本地媒体处理已取消", 409)
    if not slots.acquire(blocking=False):
        raise ProviderIOCapacity("Provider I/O capacity is occupied")
    output: Queue[tuple[bool, object]] = Queue(maxsize=1)

    def invoke() -> None:
        try:
            output.put((True, call()))
        except BaseException as exc:
            output.put((False, exc))
        finally:
            slots.release()

    # A timed-out thread retains its slot until it exits. Waiting is bounded, not the
    # external operation; durable generation capacity requires authoritative evidence.
    try:
        Thread(target=invoke, name="provider-io", daemon=True).start()
    except RuntimeError:
        slots.release()
        raise
    deadline = monotonic() + seconds if seconds is not None else None
    while True:
        if cancelled is not None and cancelled():
            raise DomainError("MEDIA_IMPORT_CANCELLED", "本地媒体处理已取消", 409)
        remaining = max(0.0, deadline - monotonic()) if deadline is not None else None
        wait = remaining
        if cancelled is not None:
            wait = 0.25 if remaining is None else min(0.25, remaining)
        try:
            successful, value = output.get(timeout=wait)
            break
        except Empty as exc:
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError(
                    "Provider response was not received before the deadline"
                ) from exc
    if cancelled is not None and cancelled():
        raise DomainError("MEDIA_IMPORT_CANCELLED", "本地媒体处理已取消", 409)
    if not successful:
        assert isinstance(value, BaseException)
        raise value
    return cast(T, value)


def read_provider_response(response: httpx.Response, *, maximum: int | None) -> bytes:
    raw = bytearray()
    for chunk in response.iter_bytes():
        if maximum is not None and len(raw) + len(chunk) > maximum:
            raise GatewayFailure("INVALID_RESPONSE")
        raw.extend(chunk)
    try:
        error = json.loads(raw) if response.is_error else {}
    except ValueError:
        error = {}
    if isinstance(error, dict) and error.get("code") and not error.get("error"):
        error = {"error": error}
    raise_for_provider_status(response, error if isinstance(error, dict) else {})
    return bytes(raw)
