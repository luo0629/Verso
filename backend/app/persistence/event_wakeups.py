"""Coalesce committed workflow and audit changes. Redis is only a wake signal."""

import json
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from threading import BoundedSemaphore
from uuid import UUID

from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from sqlalchemy import select
from sqlalchemy.orm import Session, SessionTransaction

from app.persistence.models import AuditEvent, Episode, WorkflowEvent, WorkflowRun

type Wake = tuple[UUID, UUID | None]
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="event-wake")
_slots = BoundedSemaphore(64)


def channel(project_id: UUID, run_id: UUID | None) -> str:
    return f"verso:events:run:{run_id}" if run_id else f"verso:events:project:{project_id}"


@lru_cache(maxsize=4)
def publisher(url: str) -> Redis:
    return Redis.from_url(
        url, socket_connect_timeout=0.2, socket_timeout=0.2, retry=Retry(NoBackoff(), 0)
    )


def publish(url: str, changes: set[Wake]) -> None:
    try:
        with publisher(url).pipeline(transaction=False) as pipe:
            for project, run in changes:
                data = json.dumps({"project_id": str(project), "run_id": str(run) if run else None})
                pipe.publish(channel(project, None), data)
                if run:
                    pipe.publish(channel(project, run), data)
            pipe.execute()
    except Exception:
        # A missed hint is recovered by the stream's next cursor read.
        pass
    finally:
        _slots.release()


def collect(db: Session, _flush: object) -> None:
    # Both emit() and audit() insert ORM records. Collect here so direct inserts
    # participate too, without storing any payload or keeping ORM references.
    settings = db.info.get("settings")
    if not settings or not settings.redis_url:
        return
    changes: set[Wake] = {(row.project_id, None) for row in db.new if isinstance(row, AuditEvent)}
    runs = {row.run_id for row in db.new if isinstance(row, WorkflowEvent)}
    if runs:
        rows = db.connection().execute(
            select(Episode.project_id, WorkflowRun.id)
            .join(WorkflowRun, WorkflowRun.episode_id == Episode.id)
            .where(WorkflowRun.id.in_(runs))
        )
        changes.update((project, run) for project, run in rows)
    if changes:
        tx = db.get_nested_transaction() or db.get_transaction()
        db.info.setdefault("event_wakes", {}).setdefault(tx, set()).update(changes)


def committed(db: Session) -> None:
    tx = db.get_nested_transaction() or db.get_transaction()
    pending = db.info.get("event_wakes", {})
    changes = pending.pop(tx, None)
    if not changes or not tx:
        return
    if tx.parent:
        pending.setdefault(tx.parent, set()).update(changes)
    elif _slots.acquire(blocking=False):
        try:
            _pool.submit(publish, db.info["settings"].redis_url, changes)
        except RuntimeError:
            _slots.release()


def discard(db: Session, tx: SessionTransaction) -> None:
    db.info.get("event_wakes", {}).pop(tx, None)
