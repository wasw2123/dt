"""Celery application configuration (strict JSON serialization, Redis broker, Beat cleanup)."""

from celery import Celery
from celery.schedules import crontab

from dt_backend.core.config import get_settings
from dt_backend.core.logging import configure_logging


def build_celery_app(broker_url: str | None = None) -> Celery:
    settings = get_settings()
    configure_logging(log_format=settings.log_format, log_level=settings.log_level)
    resolved_url = broker_url or settings.redis_url
    app = Celery(
        "dt_backend",
        broker=resolved_url,
        backend=resolved_url,
        include=["dt_backend.worker.tasks"],
    )
    app.conf.update(
        # Security: strictly JSON-only serialization (never allow pickle deserialization)
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        result_expires=3600,
        beat_schedule={
            "cleanup-expired-demo-users-hourly": {
                "task": "dt_backend.worker.tasks.cleanup_expired_demo_users",
                "schedule": crontab(minute=0),
            },
        },
    )
    return app


celery_app = build_celery_app()
