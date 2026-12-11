"""Background worker: `python -m bashey.worker`.

Reads DATABASE_URL, REDIS_URL, BASE_URL (required); BREVO_API_KEY, MAIL_FROM, SUPPORT_EMAIL,
LOG_LEVEL (optional; MAIL_FROM and SUPPORT_EMAIL are required when BREVO_API_KEY is set). Runs RQ queue "alerts" (email alert jobs) with the scheduler on, which RQ needs for
retry backoff. SIGTERM: RQ stops taking jobs, finishes the current one, then exits (warm
shutdown). A second SIGTERM/SIGINT forces a cold shutdown.
"""

from __future__ import annotations

import os

from .config import check_brevo_env, require_env
from .logging_setup import configure_logging


def main() -> None:
    require_env(("DATABASE_URL", "REDIS_URL", "BASE_URL"), "worker")
    check_brevo_env("worker")
    configure_logging(os.environ.get("LOG_LEVEL", "INFO").upper())

    from redis import Redis
    from rq import Queue, Worker

    from .jobs import QUEUE_NAME

    conn = Redis.from_url(os.environ["REDIS_URL"])
    worker = Worker([Queue(QUEUE_NAME, connection=conn)], connection=conn)
    worker.work(with_scheduler=True, logging_level=os.environ.get("LOG_LEVEL", "INFO").upper())


if __name__ == "__main__":
    main()
