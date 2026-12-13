"""Queueing for email alert jobs (bashey/emails.py).

With REDIS_URL set, the web process enqueues jobs on RQ queue "alerts" and the worker process
(python -m bashey.worker) runs them, retrying with backoff. Without REDIS_URL they run inline
in the web process after the response has been sent (no retries). Either way the request has
already succeeded: an email problem never turns into an error page.
"""

from __future__ import annotations

import logging
import uuid
from functools import lru_cache

log = logging.getLogger("bashey.jobs")
QUEUE_NAME = "alerts"
EMAIL_RETRY = dict(max=4, interval=[10, 60, 300, 900])  # Brevo unreachable, 429, 5xx or 4xx

Alert = tuple[str, uuid.UUID, uuid.UUID]  # (kind, event_id, user_id)


@lru_cache(maxsize=2)
def _redis(url: str):
    from redis import Redis

    return Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)


def redis_ping(url: str) -> None:
    _redis(url).ping()


def dispatch_alerts(alerts: list[Alert], *, database_url: str, redis_url: str | None) -> None:
    """Enqueue one send_alert job per (kind, event, user), or run them inline. Never raises."""
    from .emails import send_alert

    jobs = [(kind, str(event_id), str(user_id)) for kind, event_id, user_id in alerts]
    if redis_url:
        try:
            from rq import Queue, Retry

            queue = Queue(QUEUE_NAME, connection=_redis(redis_url))
            for kind, event_id, user_id in jobs:
                queue.enqueue(
                    send_alert,
                    kind,
                    event_id,
                    user_id,
                    job_id=f"alert-{kind}-{event_id}-{user_id}",
                    retry=Retry(**EMAIL_RETRY),
                )
            return
        except Exception as exc:
            log.warning(
                "enqueue failed, sending alerts inline", extra={"error": type(exc).__name__}
            )
    for kind, event_id, user_id in jobs:
        try:
            send_alert(kind, event_id, user_id, database_url=database_url)
        except Exception:  # inline mode has no retry; the email_alerts row records the outcome
            log.exception("inline alert failed", extra={"kind": kind, "event": event_id})
