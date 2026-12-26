"""Byte-exact service authentication. Scope and lease carry no provider credentials."""

import base64
import hashlib
import hmac
import re
import time
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict, SecretStr

from app.core.errors import DomainError
from app.domain.agent_state import AgentStepId
from app.domain.agent_tools import AgentName


class RunScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    run_id: UUID
    project_id: UUID
    episode_id: UUID
    actor_id: str
    agent_name: AgentName
    stage: AgentStepId
    loop_id: UUID


def _mac(secret: str | SecretStr, data: str) -> str:
    key = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
    if not key:
        raise ValueError("Missing harness secret")
    return hmac.digest(key.encode(), data.encode(), "sha256").hex()


def encode_run_scope(secret: str | SecretStr, scope: RunScope | dict) -> str:
    raw = RunScope.model_validate(scope).model_dump_json().encode()
    value = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return value + "." + _mac(secret, "scope\n" + value)


def unauthorized() -> DomainError:
    return DomainError("UNAUTHORIZED", "内部请求认证失败", 401)


def decode_run_scope(secret: str | SecretStr, token: str) -> RunScope:
    try:
        value, signature = token.split(".")
        if not hmac.compare_digest(signature, _mac(secret, "scope\n" + value)):
            raise unauthorized()
        return RunScope.model_validate_json(base64.urlsafe_b64decode(value + "==="))
    except (TypeError, ValueError):
        raise unauthorized() from None


def sign_harness_headers(
    secret: str | SecretStr,
    scope: str,
    method: str,
    path: str,
    body: bytes = b"",
    timestamp: int | None = None,
    lease_id: str | None = None,
) -> dict[str, str]:
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    parts = [stamp, method.upper(), path, scope]
    if lease_id:
        parts.append(lease_id)
    if not scope or any("\n" in p or "\r" in p for p in parts):
        raise ValueError("Invalid harness headers")
    parts.append(hashlib.sha256(body).hexdigest())
    return {
        "X-Verso-Timestamp": stamp,
        "X-Verso-Run-Scope": scope,
        "X-Verso-Signature": _mac(secret, "\n".join(parts)),
        **({"X-Verso-Lease": lease_id} if lease_id else {}),
    }


async def signed_body(request: Request) -> bytes:
    headers = request.headers
    stamp = headers.get("x-verso-timestamp", "")
    signature = headers.get("x-verso-signature", "")
    scope = headers.get("x-verso-run-scope", "")
    lease = headers.get("x-verso-lease")
    if (
        not scope
        or not re.fullmatch("[0-9]{10}", stamp)
        or not re.fullmatch("[a-f0-9]{64}", signature)
        or abs(int(time.time()) - int(stamp)) > 300
        or any(
            len(headers.getlist("x-verso-" + key)) > 1
            for key in ("timestamp", "signature", "run-scope", "lease")
        )
    ):
        raise unauthorized()
    body = await request.body()
    query = request.scope["query_string"]
    path = request.scope["raw_path"] + (b"?" + query if query else b"")
    try:
        expected = sign_harness_headers(
            request.app.state.settings.internal_harness_secret,
            scope,
            request.method,
            path.decode("ascii"),
            body,
            int(stamp),
            lease,
        )
    except ValueError:
        raise unauthorized() from None
    if not hmac.compare_digest(signature, expected["X-Verso-Signature"]):
        raise unauthorized()
    return body
