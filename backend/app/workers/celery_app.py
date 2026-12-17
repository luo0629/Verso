from celery import Celery

from app.core.config import get_settings

settings = get_settings()
celery_app = Celery("verso", broker=settings.redis_url, include=["app.workers.tasks"])
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="workflow",
    task_routes={
        "verso.execute_generation": {"queue": "generation.interactive"},
        "verso.execute_preview": {"queue": "generation.batch"},
        "verso.execute_render": {"queue": "generation.batch"},
        "verso.advance_short_drama": {"queue": "workflow"},
        "verso.purge_expired_media_trash": {"queue": "scheduler.control"},
        "verso.dispatch_outbox": {"queue": "scheduler.control"},
        "verso.coordinate_production": {"queue": "scheduler.control"},
        "verso.recover_generation": {"queue": "generation.recovery"},
        "verso.import_generation_media": {"queue": "generation.import"},
    },
    broker_transport_options={"visibility_timeout": 7200},
    broker_connection_retry_on_startup=True,
    # Only scans expire. Work is durable in the database and the next scan picks it up.
    beat_schedule={
        name: {"task": task, "schedule": interval, "options": {"expires": interval}}
        for name, task, interval in (
            ("dispatch-outbox", "verso.dispatch_outbox", 3.0),
            ("advance-short-drama", "verso.advance_short_drama", 3.0),
            ("purge-expired-media-trash", "verso.purge_expired_media_trash", 3600.0),
        )
    },
)
