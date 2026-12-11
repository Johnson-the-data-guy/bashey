"""Transfer email alerts via the Brevo transactional API.

One job per (transfer, role) where role is "sender" or "recipient". Guarantees:

- At most one email per transfer per recipient. Before calling Brevo the job *claims* the
  email_alerts row (pending/retry -> sending) in its own committed transaction. Only the job
  that wins the claim calls Brevo.
- Retry with backoff only when we KNOW Brevo did not accept the email: connection refused, 429
  or 5xx. The job sets status 'retry' and raises, and RQ re-runs it (see jobs.EMAIL_RETRY).
  A read timeout is ambiguous (Brevo may have sent it), so it is marked 'unknown' and NOT
  retried: we accept a possibly-missed alert over a duplicate.
- Without BREVO_API_KEY the email is logged (masked address + subject) and marked 'logged'.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime

import httpx
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from .config import normalise_db_url
from .db import get_sessionmaker
from .models import Account, EmailAlert, Transfer, User
from .money import format_naira

log = logging.getLogger("bashey.emails")
BREVO_URL = "https://api.brevo.com/v3/smtp/email"
ROLES = ("sender", "recipient")


class RetryableEmailError(RuntimeError):
    """Raised so RQ schedules another attempt."""


def mask_email(addr: str) -> str:
    local, _, domain = addr.partition("@")
    return (local[:1] + "***@" + domain) if domain else "***"


def _compose(role: str, transfer: Transfer, sender: Account, recipient: Account) -> tuple[str, str]:
    amount = format_naira(transfer.amount_kobo)
    if role == "sender":
        subject = f"You sent {amount} to {recipient.display_name}"
        lead = f"You sent {amount} to {recipient.display_name} (******{recipient.account_number[-4:]})."
    else:
        subject = f"You received {amount} from {sender.display_name}"
        lead = f"You received {amount} from {sender.display_name}."
    note = f'\nNote: "{transfer.note}"' if transfer.note else ""
    text = (
        f"{lead}{note}\n"
        f"Reference: {transfer.reference}\n"
        f"Time: {transfer.created_at.isoformat(timespec='seconds')}\n\n"
        "Bashey is a fictional demo app in TEST MODE. No real money moved."
    )
    return subject, text


def _send_brevo(api_key: str, sender_email: str, to_email: str, to_name: str,
                subject: str, text: str) -> str:
    """Returns Brevo's messageId. Raises RetryableEmailError / TimeoutError / RuntimeError."""
    try:
        resp = httpx.post(
            BREVO_URL,
            headers={"api-key": api_key, "accept": "application/json"},
            json={
                "sender": {"name": "Bashey (test mode)", "email": sender_email},
                "to": [{"email": to_email, "name": to_name}],
                "subject": subject,
                "textContent": text,
            },
            timeout=httpx.Timeout(10.0, connect=5.0),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise RetryableEmailError("Brevo unreachable") from exc
    except httpx.TimeoutException as exc:
        raise TimeoutError("Brevo timed out after the request was sent") from exc
    if resp.status_code == 429 or resp.status_code >= 500:
        raise RetryableEmailError(f"Brevo returned {resp.status_code}")
    if resp.status_code not in (200, 201, 202):
        raise RuntimeError(f"Brevo rejected the email ({resp.status_code})")
    try:
        return str(resp.json().get("messageId", ""))
    except ValueError:
        return ""


def send_transfer_email(transfer_id: str, role: str, database_url: str | None = None) -> str:
    """RQ job. Returns the final status for this (transfer, role)."""
    if role not in ROLES:
        raise ValueError(f"bad role {role!r}")
    url = database_url or normalise_db_url(os.environ["DATABASE_URL"])
    tid = uuid.UUID(transfer_id)
    Session = get_sessionmaker(url)

    # 1. Make sure the row exists, then try to claim it. Separate committed transaction so the
    #    claim is visible to any twin job before we talk to Brevo.
    with Session() as db:
        transfer = db.get(Transfer, tid)
        if transfer is None:
            log.warning("email skipped: transfer not found", extra={"transfer_id": transfer_id})
            return "missing"
        sender = db.get(Account, transfer.sender_account_id)
        recipient = db.get(Account, transfer.recipient_account_id)
        target = db.get(User, (sender if role == "sender" else recipient).user_id)
        db.execute(
            insert(EmailAlert)
            .values(id=uuid.uuid4(), transfer_id=tid, role=role, to_email=target.email)
            .on_conflict_do_nothing(index_elements=["transfer_id", "role"])
        )
        claimed = db.execute(
            update(EmailAlert)
            .where(EmailAlert.transfer_id == tid, EmailAlert.role == role,
                   EmailAlert.status.in_(("pending", "retry")))
            .values(status="sending", attempts=EmailAlert.attempts + 1,
                    updated_at=datetime.now(UTC))
            .returning(EmailAlert.id)
        ).scalar_one_or_none()
        db.commit()
        if claimed is None:
            status = db.scalar(select(EmailAlert.status).where(
                EmailAlert.transfer_id == tid, EmailAlert.role == role))
            log.info("email already handled", extra={"transfer_id": transfer_id, "event": status})
            return status or "missing"
        subject, text = _compose(role, transfer, sender, recipient)
        to_email, to_name = target.email, target.name

    # 2. Send (or log), then record the outcome.
    api_key = os.environ.get("BREVO_API_KEY", "").strip()
    sender_email = os.environ.get("BREVO_SENDER_EMAIL", "").strip()
    message_id, error, retry = None, None, False
    if not api_key:
        status = "logged"
        log.info("email not sent (BREVO_API_KEY unset): %s -> %s", subject, mask_email(to_email),
                 extra={"transfer_id": transfer_id, "job": "send_transfer_email"})
    else:
        try:
            message_id = _send_brevo(api_key, sender_email, to_email, to_name, subject, text)
            status = "sent"
        except RetryableEmailError as exc:
            status, error, retry = "retry", str(exc), True
        except TimeoutError as exc:
            status, error = "unknown", str(exc)
        except Exception as exc:
            status, error = "failed", f"{type(exc).__name__}: {exc}"[:300]

    with Session() as db:
        db.execute(
            update(EmailAlert)
            .where(EmailAlert.transfer_id == tid, EmailAlert.role == role)
            .values(status=status, provider_message_id=message_id, last_error=error,
                    sent_at=datetime.now(UTC) if status in ("sent", "logged") else None,
                    updated_at=datetime.now(UTC))
        )
        db.commit()

    log.info("email %s", status, extra={"transfer_id": transfer_id, "job": "send_transfer_email",
                                        "event": role, "error": error})
    if retry:
        raise RetryableEmailError(error)  # RQ schedules the next attempt with backoff
    return status
