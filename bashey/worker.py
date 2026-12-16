"""Background worker: `python -m bashey.worker`.

Reads DATABASE_URL, REDIS_URL, BASE_URL (required); BREVO_API_KEY, MAIL_FROM, SUPPORT_EMAIL,
LOG_LEVEL (optional; MAIL_FROM and SUPPORT_EMAIL are required when BREVO_API_KEY is set). Runs RQ queue "alerts" (email alert jobs) with the scheduler on, which RQ needs for
retry backoff. SIGTERM: RQ stops taking jobs, finishes the current one, then exits (warm
shutdown). A second SIGTERM/SIGINT forces a cold shutdown.

With RQ's maintenance tasks (at start, then every 10 minutes) it also marks fundings still
pending after an hour as failed (ledger.fail_stale_fundings).
"""

from __future__ import annotations

import logging
import os

from .config import check_brevo_env, require_env
from .logging_setup import configure_logging

log = logging.getLogger("bashey.worker")


def expire_stale_fundings(database_url: str) -> list[str]:
    """Mark fundings pending for over an hour as failed. Never moves money."""
    from .db import get_sessionmaker
    from .ledger import fail_stale_fundings

    with get_sessionmaker(database_url)() as db:
        return fail_stale_fundings(db)


def main() -> None:
    require_env(("DATABASE_URL", "REDIS_URL", "BASE_URL"), "worker")
    check_brevo_env("worker")
    configure_logging(os.environ.get("LOG_LEVEL", "INFO").upper())

    from redis import Redis
    from rq import Queue, Worker

    from .jobs import QUEUE_NAME

    database_url = os.environ["DATABASE_URL"]

    class BasheyWorker(Worker):
        def run_maintenance_tasks(self):
            super().run_maintenance_tasks()
            try:
                expire_stale_fundings(database_url)
            except Exception:  # a DB blip must not stop the worker; next run retries
                log.exception("stale funding sweep failed")

    conn = Redis.from_url(os.environ["REDIS_URL"])
    worker = BasheyWorker([Queue(QUEUE_NAME, connection=conn)], connection=conn)
    worker.work(with_scheduler=True, logging_level=os.environ.get("LOG_LEVEL", "INFO").upper())


if __name__ == "__main__":
    main()
