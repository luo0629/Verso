"""Signed synchronous Pi client and isolated loopback runtime for integration tests."""

import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Queue
from uuid import UUID

import httpx
import uvicorn
from fastapi import FastAPI

from app.application.harness_auth import RunScope, encode_run_scope, sign_harness_headers
from app.core.config import Settings
from app.core.errors import DomainError


class HarnessClient:
    def __init__(self, settings: Settings):
        self.url = settings.pi_harness_url.rstrip("/")
        if not self.url:
            raise ValueError("Missing Pi harness URL")
        self._secret = settings.internal_harness_secret

    def _post(self, path: str, data: dict, scope: RunScope | str) -> dict:
        token = scope if isinstance(scope, str) else encode_run_scope(self._secret, scope)
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        headers = sign_harness_headers(self._secret, token, "POST", path, body)
        headers["Content-Type"] = "application/json"
        with httpx.Client(trust_env=False, timeout=httpx.Timeout(3600, connect=10)) as client:
            response = client.post(self.url + path, content=body, headers=headers)
        if not response.is_success:
            import re

            try:
                code = response.json().get("code")
            except (ValueError, AttributeError):
                code = None
            if not isinstance(code, str) or not re.fullmatch("[A-Z_]{2,64}", code):
                code = "HARNESS_REJECTED"
            raise DomainError(code, "Pi 执行请求未成功", response.status_code)
        return response.json()

    def execute(self, request: dict, scope: RunScope | str) -> dict:
        return self._post("/internal/runs/execute", request, scope)

    def cancel(self, run_id: UUID | str, scope: RunScope | str) -> dict:
        return self._post(f"/internal/runs/{UUID(str(run_id))}/cancel", {}, scope)

    def probe_turn(self, request: dict) -> dict:
        return self._post("/internal/probe/turn", request, "capability-probe")

    def complete_text(self, request: dict, scope: RunScope | str) -> dict:
        try:
            return self._post("/internal/text/complete", request, scope)
        except DomainError as exc:
            if exc.code != "UNKNOWN_OUTCOME":
                raise
            raise DomainError(
                "GATEWAY_RECONCILIATION_REQUIRED", "模型调用结果需要对账", 409
            ) from None


@contextmanager
def local_harness_runtime(
    app: FastAPI, settings: Settings, *, api_port: int = 0, harness_port: int = 0
) -> Iterator[HarnessClient]:
    if settings.pi_harness_url:
        yield HarnessClient(settings)
        return
    if settings.environment != "test":
        raise ValueError("Local harness requires isolated test settings")
    entry = Path(__file__).resolve().parents[3] / "pi-harness" / "dist" / "index.js"
    if not entry.is_file():
        raise FileNotFoundError(f"Build pi-harness before testing: {entry}")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", api_port))
        api = f"http://127.0.0.1:{sock.getsockname()[1]}"
        config = uvicorn.Config(
            app,
            access_log=False,
            log_level="critical",
            lifespan="off" if hasattr(app.state, "session_factory") else "on",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not server.started:
                raise RuntimeError("Loopback API failed to start")
            env = {
                k: v
                for k, v in os.environ.items()
                if k.upper()
                in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR", "HOME", "USERPROFILE"}
            }
            env.update(
                VERSO_API_URL=api,
                VERSO_HARNESS_HOST="127.0.0.1",
                NO_PROXY="*",
                VERSO_INTERNAL_HARNESS_SECRET=settings.internal_harness_secret.get_secret_value(),
            )
            with subprocess.Popen(
                ["node", str(entry), "--port", str(harness_port)],
                cwd=entry.parents[1],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                assert process.stdout
                stdout = process.stdout
                ready: Queue[str] = Queue()
                reader = threading.Thread(target=lambda: ready.put(stdout.readline()), daemon=True)
                reader.start()
                try:
                    try:
                        # Crash tests cold-start a dedicated Node process alongside all
                        # active workers. This deadline only bounds test fixture startup.
                        line = ready.get(timeout=60)
                    except Empty:
                        raise RuntimeError("Pi harness startup timed out after 60s") from None
                    if not line:
                        raise RuntimeError(
                            f"Pi harness closed stdout before ready (exit={process.poll()})"
                        )
                    try:
                        event = json.loads(line)
                    except ValueError:
                        raise RuntimeError("Invalid Pi harness startup JSON") from None
                    port = event.get("port") if isinstance(event, dict) else None
                    if (
                        type(port) is not int
                        or not 0 < port < 65536
                        or event.get("ready") is not True
                    ):
                        raise RuntimeError("Invalid harness ready event")
                    url = f"http://127.0.0.1:{port}"
                    yield HarnessClient(settings.model_copy(update={"pi_harness_url": url}))
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    reader.join(timeout=2)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("Loopback API failed to stop")


@contextmanager
def harness_client(settings: Settings) -> Iterator[HarnessClient]:
    if settings.pi_harness_url:
        yield HarnessClient(settings)
        return
    if settings.environment != "test":
        raise DomainError("HARNESS_UNAVAILABLE", "尚未配置 Pi 服务", 503)
    from app.main import create_app

    with local_harness_runtime(create_app(settings), settings) as client:
        yield client
