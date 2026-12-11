"""Background jobs. After a transfer commits: one receipt row, plus one email alert each to the
sender and the recipient (bashey/emails.py).

With REDIS_URL set, the web process enqueues the job on RQ queue "receipts" and the worker
process (python -m bashey.worker) runs it. Without REDIS_URL, it runs inline. Either way the
job is idempotent: receipts.transfer_id is UNIQUE and the insert is ON CONFLICT DO NOTHING;
email_alerts is UNIQUE (transfer_id, role) and claimed before sending.
"""

from __future__ import annotations

import logging
import os
import uuid
from functools import lru_cache

from sqlalchemy.dialects.postgresql import insert

from .config import normalise_db_url
from .db import get_sessionmaker
from .models import Account, Receipt, Transfer

log = logging.getLogger("bashey.jobs")
QUEUE_NAME = "receipts"
RECEIPT_RETRY = dict(max=3, interval=[5, 30, 120])
EMAIL_RETRY = dict(max=4, interval=[10, 60, 300, 900])  # backoff for Brevo 429/5xx/unreachable


def write_receipt(transfer_id: str, database_url: str | None = None) -> bool:
    """Write one receipt for the transfer. Safe to run any number of times."""
    url = database_url or normalise_db_url(os.environ["DATABASE_URL"])
    with get_sessionmaker(url)() as db:
        transfer = db.get(Transfer, uuid.UUID(transfer_id))
        if transfer is None:
            log.warning("receipt skipped: transfer not found", extra={"transfer_id": transfer_id})
            return False
        sender = db.get(Account, transfer.sender_account_id)
        recipient = db.get(Account, transfer.recipient_account_id)
        body = {
            "reference": transfer.reference,
            "amount_kobo": transfer.amount_kobo,
            "currency": "NGN",
            "from": {"name": sender.display_name, "account": "******" + sender.account_number[-4:]},
            "to": {"name": recipient.display_name, "account": "******" + recipient.account_number[-4:]},
            "note": transfer.note,
            "created_at": transfer.created_at.isoformat(),
            "test_mode": True,
        }
        result = db.execute(
            insert(Receipt)
            .values(id=uuid.uuid4(), transfer_id=transfer.id, body=body)
            .on_conflict_do_nothing(index_elements=["transfer_id"])
        )
        db.commit()
        created = result.rowcount == 1
        log.info("receipt written" if created else "receipt already existed",
                 extra={"transfer_id": transfer_id, "job": "write_receipt"})
        return created


@lru_cache(maxsize=2)
def _redis(url: str):
    from redis import Redis

    return Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)


def redis_ping(url: str) -> None:
    _redis(url).ping()


def dispatch_after_transfer(*, transfer_id: uuid.UUID, database_url: str,
                            redis_url: str | None) -> None:
    """Enqueue the receipt + two email jobs, or run them inline. Never raises: the transfer has
    already committed, so a failure here must not turn into an error page."""
    from .emails import ROLES, send_transfer_email

    tid = str(transfer_id)
    jobs = [(f"receipt-{tid}", write_receipt, (tid,), RECEIPT_RETRY)] + [
        (f"email-{tid}-{role}", send_transfer_email, (tid, role), EMAIL_RETRY) for role in ROLES
    ]
    if redis_url:
        try:
            from rq import Queue, Retry

            queue = Queue(QUEUE_NAME, connection=_redis(redis_url))
            for job_id, func, args, retry in jobs:
                queue.enqueue(func, *args, job_id=job_id, retry=Retry(**retry))
            return
        except Exception as exc:
            log.warning("enqueue failed, running jobs inline",
                        extra={"transfer_id": tid, "error": type(exc).__name__})
    for job_id, func, args, _ in jobs:
        try:
            func(*args, database_url=database_url)
        except Exception:  # inline mode has no retry; the row records what happened
            log.exception("inline job failed", extra={"transfer_id": tid, "job": job_id})
