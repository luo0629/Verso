"""Private HTTP surface. Authenticate bytes before JSON parsing or opening a transaction."""

import json
import math
import re
import secrets
from decimal import InvalidOperation
from http.cookies import CookieError, SimpleCookie
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.api.dependencies import current_actor
from app.application import harness_control as control
from app.application import harness_gateway as gateway
from app.application import harness_tools
from app.application.commands import require_run
from app.application.harness_auth import decode_run_scope, signed_body, unauthorized
from app.application.harness_delivery import submit
from app.core.errors import DomainError
from app.core.security import decode_token, session_user

internal_harness_router = APIRouter(prefix="/internal/harness", include_in_schema=False)
SignedBody = Annotated[bytes, Depends(signed_body)]


def verify_run(request: Request, db: Session, data: dict, token: str) -> bool:
    settings = request.app.state.settings
    try:
        run_id = UUID(data["runId"])
        if (
            token != str(run_id)
            and decode_run_scope(settings.internal_harness_secret, token).run_id != run_id
        ):
            return False
        if data.get("action") not in ("agent-stream", "steer"):
            return False
        write = data["action"] == "steer"
        authorization = data.get("authorization")
        if authorization:
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() != "bearer" or not value:
                return False
            actor = current_actor(
                request, db, HTTPAuthorizationCredentials(scheme=scheme, credentials=value)
            )
        else:
            cookies = SimpleCookie()
            cookies.load(data.get("cookie", ""))
            if write:
                allowed = {str(request.base_url).rstrip("/"), *settings.auth_allowed_origins}
                csrf = data.get("csrf")
                if (
                    data.get("origin") not in allowed
                    or not csrf
                    or not secrets.compare_digest(cookies["verso_csrf"].value, csrf)
                ):
                    return False
            claims = decode_token(cookies["verso_access"].value, settings, "access")
            actor = str(session_user(db, claims).id)
        require_run(db, run_id, actor, lock=write)
        return True
    except (DomainError, ValueError, KeyError, TypeError, AttributeError, CookieError):
        return False


_TOOL_OPS = ("tool-catalog", "invoke-tool")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _tool_request(request: Request, body: bytes, op: str) -> dict:
    headers = request.headers
    if not headers.get("x-verso-lease"):
        raise unauthorized()
    origins = headers.getlist("origin")
    allowed = {str(request.base_url).rstrip("/"), *request.app.state.settings.auth_allowed_origins}
    if origins and (len(origins) != 1 or origins[0] not in allowed):
        raise control.denied()
    if (
        request.scope["query_string"]
        or len(headers.getlist("content-type")) != 1
        or not re.fullmatch(
            r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?',
            headers["content-type"].strip(),
            re.IGNORECASE,
        )
    ):
        raise ValueError
    data = json.loads(
        body.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_finite,
        parse_float=_finite,
    )
    if not isinstance(data, dict):
        raise ValueError
    harness_tools.validate_envelope(op, data)
    return data


def dispatch(request: Request, db: Session, data: dict) -> Response:
    settings = request.app.state.settings
    token = request.headers["x-verso-run-scope"]
    path = request.url.path
    op = path.rsplit("/", 1)[-1]
    headers = {"Cache-Control": "no-store"}
    if op == "verify-run":
        return JSONResponse({"allowed": verify_run(request, db, data, token)}, headers=headers)
    scope = decode_run_scope(settings.internal_harness_secret, token)
    loop_id = str(scope.loop_id)
    lease = request.headers.get("x-verso-lease")
    if request.path_params.get("loop_id", loop_id) != loop_id or (
        request.method != "GET" and (data.get("loopId") != loop_id or data.get("leaseId") != lease)
    ):
        raise control.denied()
    if op != "claim" and not lease:
        raise unauthorized()
    try:
        loop, run = control.authority(db, scope, settling=op == "settle")
        if op != "claim":
            control.require_lease(
                db, loop, lease, draining=op in {"questions", "state", "actions", "finish"}
            )
    except DomainError as exc:
        if op in _TOOL_OPS and exc.code in {"NOT_FOUND", "PROJECT_ARCHIVED"}:
            raise control.denied() from None
        if op == "heartbeat":
            return JSONResponse({"valid": False}, headers=headers)
        raise
    result = None
    match op:
        case "tool-catalog":
            result = harness_tools.tool_catalog(db, settings, run, scope, loop)
        case "invoke-tool":
            result = harness_tools.invoke(db, settings, run, scope, loop, data)
        case "claim":
            if lease:
                raise control.denied()
            result = control.claim(db, loop, data)
        case "heartbeat":
            result = control.heartbeat(db, loop)
        case "state" if request.method == "GET":
            result = control.load_state(db, loop)
        case "state":
            control.save_state(db, loop, data["state"])
        case "actions":
            control.record(db, loop, data)
        case "questions":
            result = control.question(db, loop, data)
        case "submit":
            result = submit(db, settings, run, loop, data)
            if not result["accepted"]:
                return JSONResponse(result, status_code=422, headers=headers)
        case "delegate":
            result = control.delegate(db, loop, run, data, settings)
        case "finish":
            control.finish_loop(db, loop, data)
        case "admit":
            result = gateway.admit(db, settings, run, loop, data)
        case "settle":
            result = gateway.settle(db, settings, loop, data)
        case _:
            raise control.denied()
    if result is None:
        return Response(status_code=204, headers=headers)
    return JSONResponse(result, headers=headers)


def handle_tool(request: Request, body: SignedBody) -> Response:
    try:
        data = _tool_request(request, body, request.url.path.rsplit("/", 1)[-1])
    except (ValueError, TypeError, RecursionError):
        raise DomainError("INVALID_REQUEST", "工具请求格式无效", 422) from None
    with request.app.state.session_factory.begin() as db:
        return dispatch(request, db, data)


def handle(request: Request, body: SignedBody) -> Response:
    try:
        data = json.loads(body or b"{}")
        if not isinstance(data, dict):
            raise ValueError
        with request.app.state.session_factory.begin() as db:
            return dispatch(request, db, data)
    except (ValueError, KeyError, TypeError, InvalidOperation, AttributeError):
        raise DomainError("INVALID_REQUEST", "内部请求格式无效", 422) from None


for operation in (
    *_TOOL_OPS,
    "claim",
    "heartbeat",
    "actions",
    "questions",
    "submit",
    "delegate",
    "finish",
    "state",
):
    internal_harness_router.add_api_route(
        "/loops/{loop_id}/" + operation,
        handle_tool if operation in _TOOL_OPS else handle,
        methods=["GET", "PUT"] if operation == "state" else ["POST"],
    )
for path in ("/gateway/admit", "/gateway/settle", "/auth/verify-run"):
    internal_harness_router.add_api_route(path, handle, methods=["POST"])
