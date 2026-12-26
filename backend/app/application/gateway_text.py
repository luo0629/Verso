"""Bind the existing five text operations to durable gateway governance."""

import json
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.model_gateway import (
    GatewayCapabilities,
    GatewayFailure,
    GatewayRequest,
    GatewayRoute,
    GatewayUsage,
)
from app.domain.versions import digest


@dataclass(frozen=True)
class TextRuntime:
    factory: sessionmaker
    settings: Settings
    run_id: UUID
    revision: int


_runtime: ContextVar[TextRuntime | None] = ContextVar("model_gateway_text_runtime", default=None)


@contextmanager
def runtime_scope(factory: sessionmaker, settings: Settings, run_id: UUID, revision: int):
    token = _runtime.set(TextRuntime(factory, settings, run_id, revision))
    try:
        yield
    finally:
        _runtime.reset(token)


def frozen_settings(settings: Settings) -> None:
    runtime = _runtime.get()
    if runtime is not None:
        _runtime.set(TextRuntime(runtime.factory, settings, runtime.run_id, runtime.revision))


def execution_actor(db: Session, run) -> str:
    from app.persistence.models import AuditEvent, Episode, Project

    actor = run.input_json.get("created_by") or db.scalar(
        select(AuditEvent.actor_id)
        .where(AuditEvent.resource_id == run.id)
        .order_by(AuditEvent.created_at)
        .limit(1)
    )
    if actor:
        return actor
    episode = db.get(Episode, run.episode_id)
    assert episode is not None
    project = db.get(Project, episode.project_id)
    assert project is not None
    return project.owner_id


def require_text_delivery(db: Session, run_id: UUID) -> None:
    """Fence writes after the provider returned, including after cancellation and redelivery."""
    from app.persistence.models import WorkflowRun

    runtime = _runtime.get()
    if not runtime or runtime.run_id != run_id:
        return
    current = db.get(WorkflowRun, run_id, with_for_update=True, populate_existing=True)
    if not current or current.status != "RUNNING" or current.revision != runtime.revision:
        raise DomainError("AGENT_EXECUTION_LOST", "此文字任务的执行权已经失效", 409)


def validate_publication(db: Session, run_id: UUID) -> None:
    """Recheck mutable scope after external I/O before publishing an artifact."""
    from app.application.commands import require_episode
    from app.persistence.models import User, WorkflowRun

    run = db.get(WorkflowRun, run_id)
    assert run is not None
    actor = execution_actor(db, run)
    require_episode(db, run.episode_id, actor, write=True)
    if actor != "service-owner":
        user = db.get(User, UUID(actor), populate_existing=True)
        if user is None or user.disabled:
            raise DomainError("FORBIDDEN", "调用者已不可执行", 403)


def invoke_text[T](provider, stage: str, data: dict, call: Callable[[], T]) -> T:
    runtime = _runtime.get()
    if runtime is None:
        return call()
    from app.application.model_gateway import invoke, route_id
    from app.persistence.models import Episode, WorkflowRun
    from app.providers.text import MockTextProvider

    settings = getattr(provider, "settings", runtime.settings)
    policy = settings.model_gateway_policy
    if not isinstance(provider, MockTextProvider):
        return call()
    with runtime.factory() as db:
        run = db.get(WorkflowRun, runtime.run_id)
        assert run is not None
        episode = db.get(Episode, run.episode_id)
        assert episode is not None
        actor = execution_actor(db, run)
        route = GatewayRoute(
            provider="mock",
            model="mock-text",
            config_version=digest(
                {
                    "provider": settings.provider,
                    "model": settings.llm_model,
                    "base_url": settings.llm_base_url,
                    "supplier": settings.llm_supplier,
                    "response_format": settings.llm_response_format,
                }
            ),
            credential_source="NONE",
            capabilities=GatewayCapabilities(
                version=f"text-{settings.llm_response_format}:1",
                tasks=frozenset({"script", "storyboard", "analyze", "outline", "rewrite"}),
                parameters=frozenset(),
            ),
        )
        request = GatewayRequest(
            project_id=episode.project_id,
            episode_id=episode.id,
            workflow_id=run.id,
            actor=actor,
            operation_key=f"text:{run.id}:{runtime.revision}:{stage}",
            task=stage,
            input_sha256=digest(data),
            parameters={},
            authorized_routes=frozenset({route_id(route)}),
            execution=_professional_execution(run, stage, runtime.revision),
        )

    def invoke_turn() -> tuple[T, GatewayUsage]:
        try:
            return call(), GatewayUsage(actual_cost=Decimal("0"))
        except Exception:
            raise GatewayFailure("PROVIDER_FAILED", not_accepted=True) from None

    try:
        result, _usage = invoke(
            runtime.factory,
            request,
            route,
            invoke_turn,
            policy=policy.model_copy(
                update={
                    "timeout_seconds": min(policy.timeout_seconds, settings.llm_timeout_seconds)
                }
            ),
            usage=lambda result: result[1],
        )
        return result
    except DomainError as exc:
        if exc.code == "GATEWAY_NOT_ACCEPTED":
            raise ValueError("Mock text execution failed") from None
        raise


def _professional_execution(run, stage, revision):
    from app.domain.agent_limits import AgentExecutionContext
    from app.domain.director_creation import DIRECTOR_VERSIONS
    from app.domain.screenwriter_creation import SCREENWRITER_VERSION
    from app.domain.screenwriter_revision import REVISION_WORKFLOWS

    if run.workflow_version not in {SCREENWRITER_VERSION} | REVISION_WORKFLOWS | DIRECTOR_VERSIONS:
        return None
    return AgentExecutionContext(
        run_id=run.id,
        agent_name="director" if stage == "storyboard" else "screenwriter",
        stage=stage,
        step_key=f"text:{revision}:{stage}",
    )


def complete_text(
    settings: Settings, stage: str, instruction: str, data: dict, schema: dict
) -> str:
    from app.application.harness_client import harness_client
    from app.application.harness_control import prepare_loop
    from app.domain.agent_model import AgentModelRequest, AgentUserMessage
    from app.persistence.agent_limits import AgentRunLimit

    runtime = _runtime.get()
    if not runtime:
        raise DomainError("GATEWAY_ADMISSION_REQUIRED", "文字生成需要运行作用域", 403)
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
    seed = AgentModelRequest(
        run_id=runtime.run_id,
        agent_name="director" if stage == "storyboard" else "screenwriter",
        stage=stage,
        operation_key=f"text:{runtime.revision}:{stage}",
        agent_version="text",
        prompt_version=digest(instruction),
        result_schema_version=digest(schema),
        system_instruction=instruction,
        messages=[AgentUserMessage(data=json.loads(encoded))],
    )
    with runtime.factory.begin() as db:
        previous = db.get(AgentRunLimit, runtime.run_id)
        scope = prepare_loop(
            db, seed, "text", schema, parent_id=previous.parent_run_id if previous else None
        )
        control = db.get(AgentRunLimit, runtime.run_id)
        assert control
        lineage = (
            {"parentRunId": str(control.parent_run_id), "rootRunId": str(control.root_run_id)}
            if control.parent_run_id
            else {}
        )
    with harness_client(settings) as client:
        reply = client.complete_text(
            {
                "runId": str(scope.run_id),
                "loopId": str(scope.loop_id),
                "stepKey": seed.operation_key,
                "context": {
                    "systemPrompt": instruction,
                    "messages": [
                        {
                            "role": "user",
                            "content": encoded,
                            "timestamp": 0,
                        }
                    ],
                },
                "schema": schema,
                **lineage,
            },
            scope,
        )
    return reply["text"]
