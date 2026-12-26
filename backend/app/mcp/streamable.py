"""Stateless Streamable HTTP. Each exchange ends before the response is sent."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.application.agent_tools import AgentToolRegistry
from app.application.harness_auth import RunScope, decode_run_scope, signed_body, unauthorized
from app.application.harness_control import authority, require_lease
from app.core.errors import DomainError
from app.mcp.domain_tools import catalog, content, declaration, invoke
from app.persistence.agent_loops import AgentLoop
from app.persistence.models import WorkflowRun

mcp_router = APIRouter(include_in_schema=False)


def rpc(
    db: Session, request: Request, scope: RunScope, loop: AgentLoop, run: WorkflowRun, data: dict
) -> dict:
    reply = {"jsonrpc": "2.0", "id": data.get("id")}
    method = data.get("method")
    if data.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return reply | {"error": {"code": -32600, "message": "Invalid Request"}}
    params = data.get("params", {})
    if not isinstance(params, dict):
        return reply | {"error": {"code": -32602, "message": "Invalid params"}}
    if method == "initialize":
        versions = ("2025-11-25", "2025-06-18", "2025-03-26")
        version = params.get("protocolVersion")
        result: dict = {
            "protocolVersion": version if version in versions else versions[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "verso", "version": "1.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method in ("tools/list", "tools/call"):
        tools = catalog(db, request.app.state.settings, run, scope)
        if method == "tools/list":
            result = {"tools": [declaration(tool) for tool in tools]}
        else:
            try:
                with db.begin_nested():
                    result = invoke(db, AgentToolRegistry(tools), scope, loop, params)
            except (KeyError, TypeError, ValueError):
                result = content({"code": "INVALID_ARGUMENTS"}, True)
            except DomainError as exc:
                result = content({"code": exc.code}, True)
    else:
        return reply | {"error": {"code": -32601, "message": "Method not found"}}
    return reply | {"result": result}


@mcp_router.api_route("/internal/mcp", methods=["POST", "GET", "DELETE"])
def streamable(request: Request, body: Annotated[bytes, Depends(signed_body)]) -> Response:
    settings = request.app.state.settings
    scope = decode_run_scope(settings.internal_harness_secret, request.headers["x-verso-run-scope"])
    lease = request.headers.get("x-verso-lease")
    if not lease:
        raise unauthorized()
    origin = request.headers.get("origin")
    if origin and origin not in {str(request.base_url).rstrip("/"), *settings.auth_allowed_origins}:
        raise DomainError("FORBIDDEN", "来源未授权", 403)
    with request.app.state.session_factory.begin() as db:
        loop, run = authority(db, scope)
        require_lease(db, loop, lease)
        if request.method == "GET":
            return Response(status_code=405, headers={"Allow": "POST, DELETE"})
        if request.method == "DELETE":
            return Response(status_code=204)
        try:
            data = json.loads(body)
        except ValueError:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                status_code=400,
            )
        if not isinstance(data, dict):
            return Response(status_code=400)
        if "id" not in data and data.get("jsonrpc") == "2.0":
            return Response(status_code=202)
        accept = request.headers.get("accept", "*/*").lower()
        as_json = "application/json" in accept or "*/*" in accept
        if not as_json and "text/event-stream" not in accept:
            return Response(status_code=406)
        result = rpc(db, request, scope, loop, run, data)
    headers = {"Cache-Control": "no-store"}
    if as_json:
        return JSONResponse(result, headers=headers)
    return Response(
        "event: message\ndata: " + json.dumps(result) + "\n\n",
        media_type="text/event-stream",
        headers=headers,
    )
