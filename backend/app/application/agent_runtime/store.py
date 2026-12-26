"""Durable Agent intent/result journal and fenced execution."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from threading import Event, Thread
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.application.agent_limits import validate_agent_execution
from app.application.agent_runtime_state import scope_for_run
from app.application.audit import audit
from app.application.commands import require_project
from app.application.gateway_text import execution_actor
from app.application.generation_leases import DEFAULT_POLICY, LeasePolicy, clock, utc
from app.application.model_gateway import lock_gate
from app.core.errors import DomainError
from app.domain.agent_model import AgentModelRequest
from app.domain.agent_runtime import AgentHumanDecision, HumanDecisionRequest
from app.domain.versions import digest
from app.persistence.agent_loops import (
    AgentLoop,
    AgentLoopDecision,
    AgentLoopQuestion,
)
from app.persistence.models import Episode, User, WorkflowRun


def checked_loop(db: Session, loop_id: UUID, *, actor: str | None = None) -> AgentLoop:
    """Always re-read current authority; a checkpoint cannot grant execution rights."""
    lock_gate(db)
    loop = db.get(AgentLoop, loop_id, populate_existing=True)
    if loop is None:
        raise DomainError("NOT_FOUND", "Agent 循环不存在", 404)
    run = db.scalar(select(WorkflowRun).where(WorkflowRun.id == loop.run_id).with_for_update())
    episode = db.get(Episode, run.episode_id) if run else None
    if (
        run is None
        or episode is None
        or episode.project_id != loop.project_id
        or execution_actor(db, run) != loop.actor_id
        or scope_for_run(run, episode.project_id).input_sha256 != loop.input_sha256
    ):
        raise DomainError("AGENT_INPUT_CHANGED", "恢复作用域或冻结输入已变化", 409)
    if actor is not None:
        if actor != "service-owner":
            try:
                user = db.get(User, UUID(actor), populate_existing=True)
            except ValueError:
                user = None
            if user is None or user.disabled:
                raise DomainError("FORBIDDEN", "恢复操作者已不可执行", 403)
        require_project(db, loop.project_id, actor, write=True)
    seed = AgentModelRequest.model_validate(loop.seed_json)
    if seed.run_id != loop.run_id or digest(loop.seed_json) != loop.request_sha256:
        raise DomainError("AGENT_LOOP_INVALID", "持久运行合同无效", 409)
    validate_agent_execution(db, run.id, seed.stage)
    return loop


def submit_agent_decision(
    db: Session, loop_id: UUID, actor: str, decision: AgentHumanDecision
) -> AgentLoopDecision:
    """Persist an authenticated answer once; this never approves an asset or dispatches I/O."""
    decision = AgentHumanDecision.model_validate(decision.model_dump(mode="json"))
    loop = checked_loop(db, loop_id, actor=actor)
    question = db.get(AgentLoopQuestion, decision.question_id)
    if (
        question is None
        or question.loop_id != loop.id
        or decision.input_sha256 != question.input_sha256
        or question.input_sha256 != loop.input_sha256
    ):
        raise DomainError("AGENT_STALE_DECISION", "问题或输入版本已变化", 409)
    value = decision.model_dump(mode="json")
    previous = db.scalar(
        select(AgentLoopDecision).where(AgentLoopDecision.question_id == question.id)
    )
    if previous is not None:
        if previous.actor_id == actor and previous.decision_json == value:
            return previous
        raise DomainError("AGENT_DECISION_CONFLICT", "此问题已有不同人工决定", 409)
    if not loop.outcome_json or loop.outcome_json.get("question_id") != str(question.id):
        raise DomainError("AGENT_STALE_DECISION", "此问题已不再等待决定", 409)
    if loop.status != "WAITING_HUMAN":
        raise DomainError("AGENT_NOT_WAITING", "循环当前不等待人工决定", 409)
    requested = HumanDecisionRequest.model_validate(question.question_json)
    if (
        requested.options
        and decision.decision == "ANSWER"
        and decision.answer not in requested.options
    ):
        raise DomainError("AGENT_DECISION_INVALID", "请选择当前问题中的一个选项", 422)
    row = AgentLoopDecision(question_id=question.id, actor_id=actor, decision_json=value)
    db.add(row)
    db.flush()
    audit(
        db,
        loop.project_id,
        actor,
        "agent.decision_recorded",
        loop.id,
        {
            "question_id": str(question.id),
            "decision_id": str(row.id),
            "decision": decision.decision,
        },
    )
    return row


class AgentLoopStore:
    def __init__(self, factory: sessionmaker[Session], loop_id: UUID, token: UUID):
        self.factory, self.loop_id, self.token = factory, loop_id, token

    def guard(self, db: Session, *, execution: bool = True) -> AgentLoop:
        loop: AgentLoop | None
        if execution:
            loop = checked_loop(db, self.loop_id)
        else:
            # Inbound results must survive cancellation/revocation; they grant no new action.
            lock_gate(db)
            loop = db.get(AgentLoop, self.loop_id, populate_existing=True)
        if (
            loop is None
            or loop.lease_token != self.token
            or loop.lease_expires_at is None
            or utc(loop.lease_expires_at) <= clock(db)
        ):
            raise DomainError("AGENT_EXECUTION_LOST", "Agent 执行权已失效", 409)
        return loop


def claim_loop(db: Session, loop: AgentLoop, policy: LeasePolicy = DEFAULT_POLICY) -> UUID:
    stamp = clock(db)
    if (
        loop.lease_token is not None
        and loop.lease_expires_at is not None
        and utc(loop.lease_expires_at) > stamp
    ):
        raise DomainError("AGENT_LOOP_BUSY", "此循环已有有效执行者", 409)
    loop.lease_token = uuid4()
    loop.lease_expires_at = stamp + timedelta(seconds=policy.duration_seconds)
    return loop.lease_token


@contextmanager
def keep_loop_alive(store: AgentLoopStore, policy: LeasePolicy = DEFAULT_POLICY) -> Iterator[None]:
    stop = Event()

    def renew():
        while not stop.wait(policy.heartbeat_seconds):
            try:
                with store.factory.begin() as db:
                    loop = store.guard(db, execution=False)
                    loop.lease_expires_at = clock(db) + timedelta(seconds=policy.duration_seconds)
            except (SQLAlchemyError, DomainError):
                return

    thread = Thread(target=renew, name=f"agent-heartbeat-{store.loop_id}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        with store.factory.begin() as db:
            lock_gate(db)
            loop = db.get(AgentLoop, store.loop_id, populate_existing=True)
            if loop is not None and loop.lease_token == store.token:
                loop.lease_token = None
                loop.lease_expires_at = None
