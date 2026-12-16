"""Email alerts via the Brevo transactional API: sign-in, transfer, deposit and PIN change.

One RQ job per (kind, event, recipient): send_alert("transfer", transfer_id, user_id).

Guarantees:
- At most one email per event per recipient. Before calling Brevo the job claims its
  email_alerts row (pending/retry -> sending) in its own committed transaction; only the job
  that wins the claim calls Brevo. UNIQUE (kind, event_id, user_id) backs this up.
- Retry with backoff only when we KNOW Brevo did not accept the email: connection refused,
  429, 5xx, or any other rejection (4xx, raised as BrevoRejectedError). The job marks the row
  'retry' and raises, so RQ marks the job failed and re-runs it (jobs.EMAIL_RETRY). Once the
  retries run out the row stays 'retry' with the last error, and the job is in RQ's failed
  registry.
  A timeout after the request was sent is ambiguous (Brevo may have sent it), so the row is
  marked 'unknown' and NOT retried: a missed alert is better than a duplicate.
- Without BREVO_API_KEY the email is not sent: we log kind, masked address, subject and size.
  Email bodies are never logged.
- Emails never contain full account numbers, balances, sign-in links, PINs or secrets.
- MAIL_FROM (e.g. alerts@...) sends every alert; Reply-To is SUPPORT_EMAIL, so a reply to an
  alert reaches support. The sign-in alert's "contact support" links to the same mailto as the
  app's Help & support menu.

Reads: DATABASE_URL, BASE_URL (logo + button links), BREVO_API_KEY, MAIL_FROM, SUPPORT_EMAIL.
"""

from __future__ import annotations

import base64
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parseaddr
from pathlib import Path

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from . import receipts
from .config import normalise_db_url
from .db import get_sessionmaker
from .models import (
    ALERT_KINDS,
    Account,
    EmailAlert,
    Funding,
    LoginEvent,
    PinEvent,
    Transfer,
    User,
)
from .money import format_naira
from .pdf import render_receipt_pdf
from .support import support_address, support_mailto, support_subject

log = logging.getLogger("bashey.emails")
BREVO_URL = "https://api.brevo.com/v3/smtp/email"
TEMPLATES = Path(__file__).resolve().parent.parent / "templates" / "emails"

_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES)),
    autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=False),
    trim_blocks=True,
    lstrip_blocks=True,
)


class RetryableEmailError(RuntimeError):
    """Raised so RQ schedules another attempt."""


class BrevoRejectedError(RuntimeError):
    """Brevo refused the email (4xx other than 429), e.g. a bad API key or unverified sender.
    Nothing was sent, so it's safe to retry; send_alert re-raises it so RQ does."""


def mask_email(addr: str) -> str:
    local, _, domain = addr.partition("@")
    return (local[:1] + "***@" + domain) if domain else "***"


# --------------------------------------------------------------------------- composing


@dataclass
class Email:
    subject: str
    title: str
    subtitle: str
    details: list[tuple[str, str]]
    button_label: str
    button_path: str
    extra_line: str = ""
    extra_link: tuple[str, str] | None = None  # (label, href) shown after extra_line in HTML
    extra_text: str = ""  # plain-text version of extra_line + link; defaults to extra_line
    attachment: tuple[str, bytes] | None = None
    preheader: str = field(default="")


def _party(name: str, masked: str) -> str:
    return f"{receipts.short_name(name)} · {masked}" if masked else name


def _support_line(support_email: str | None, account: Account | None) -> dict:
    if not support_email:
        return {"extra_line": "If this wasn't you, contact support."}
    number = account.account_number if account else None
    return {
        "extra_line": "If this wasn't you,",
        "extra_link": ("contact support", support_mailto(support_email, number)),
        "extra_text": (
            f"If this wasn't you, contact support: {support_email} "
            f"(subject: {support_subject(number)})"
        ),
    }


def compose(
    db: Session, kind: str, event_id: uuid.UUID, user: User, support_email: str | None = None
) -> Email | None:
    """Build the email for one recipient, or None if the event doesn't involve them."""
    account = db.scalar(
        select(Account).where(Account.user_id == user.id, Account.currency == "NGN")
    )

    if kind == "signin":
        ev = db.get(LoginEvent, event_id)
        if ev is None or ev.user_id != user.id:
            return None
        return Email(
            subject="New sign-in to Bashey",
            title="New sign-in to Bashey",
            subtitle="Your Bashey account was just signed in to.",
            details=[("Time", receipts.lagos_time(ev.created_at)), ("Device", ev.device)],
            button_label="View activity",
            button_path="/activity",
            **_support_line(support_email, account),
        )

    if kind == "pin":
        pe = db.get(PinEvent, event_id)
        if pe is None or pe.user_id != user.id:
            return None
        verb = "set" if pe.kind == "set" else "changed"
        how = {
            "set": "New PIN set",
            "changed": "Changed with your current PIN",
            "reset": "Reset after Google sign-in",
        }[pe.kind]
        return Email(
            subject=f"Your Bashey transaction PIN was {verb}",
            title=f"Transaction PIN {verb}",
            subtitle=f"Your Bashey transaction PIN was {verb}.",
            details=[("Time", receipts.lagos_time(pe.created_at)), ("What happened", how)],
            button_label="View security settings",
            button_path="/pin/change",
            **_support_line(support_email, account),
        )

    if account is None:
        return None

    if kind == "transfer":
        t = db.get(Transfer, event_id)
        if t is None or account.id not in (t.sender_account_id, t.recipient_account_id):
            return None
        r = receipts.for_transfer(db, t)
        amount = format_naira(t.amount_kobo)
        if account.id == t.sender_account_id:
            title = f"You sent {amount} to {receipts.short_name(r.to_name)}"
            counterparty = ("To", _party(r.to_name, r.to_account))
        else:
            title = f"You received {amount} from {receipts.short_name(r.from_name)}"
            counterparty = ("From", _party(r.from_name, r.from_account))
        details = [
            ("Amount", amount),
            counterparty,
            ("Reference", r.reference),
            ("Date and time", r.when),
        ]
        if r.note:
            details.append(("Note", r.note))
        details.append(("Fee", format_naira(0)))
        return Email(
            subject=title,
            title=title,
            subtitle="Transfer completed",
            details=details,
            button_label="View receipt",
            button_path=f"/receipts/{r.reference}",
            attachment=(f"bashey-receipt-{r.reference}.pdf", render_receipt_pdf(r)),
        )

    if kind == "deposit":
        f = db.get(Funding, event_id)
        if f is None or f.account_id != account.id or f.status != "success":
            return None
        r = receipts.for_funding(db, f)
        title = f"{r.amount} added to your wallet"
        return Email(
            subject=title,
            title=title,
            subtitle="Simulated funding (test mode)"
            if r.simulated
            else "Paystack payment confirmed",
            details=[
                ("Amount", r.amount),
                ("Method", r.from_name),
                ("Reference", r.reference),
                ("Date and time", r.when),
                ("Fee", format_naira(0)),
            ],
            button_label="View receipt",
            button_path=f"/receipts/{r.reference}",
            attachment=(f"bashey-receipt-{r.reference}.pdf", render_receipt_pdf(r)),
        )
    raise ValueError(f"unknown alert kind {kind!r}")


def render(email: Email, base_url: str) -> tuple[str, str]:
    """(html, text). HTML uses inline CSS only; email clients drop <style> and external CSS."""
    ctx = {
        "e": email,
        "base_url": base_url.rstrip("/"),
        "logo_url": base_url.rstrip("/") + "/static/brand/bashey-logo-light.png",
    }
    return _env.get_template("alert.html").render(ctx), _env.get_template("alert.txt").render(ctx)


# --------------------------------------------------------------------------- sending


def _send_brevo(
    api_key: str,
    mail_from: str,
    to_email: str,
    to_name: str,
    subject: str,
    html: str,
    text: str,
    attachment: tuple[str, bytes] | None,
    reply_to: str | None = None,
) -> str:
    """Returns Brevo's messageId. Raises RetryableEmailError / TimeoutError / RuntimeError."""
    from_name, from_addr = parseaddr(mail_from)
    payload = {
        "sender": {"name": from_name or "Bashey (test mode)", "email": from_addr},
        "to": [{"email": to_email, "name": to_name}],
        "subject": subject,
        "htmlContent": html,
        "textContent": text,
    }
    if reply_to:
        payload["replyTo"] = {"email": reply_to, "name": "Bashey Support"}
    if attachment:
        payload["attachment"] = [
            {"name": attachment[0], "content": base64.b64encode(attachment[1]).decode()}
        ]
    try:
        resp = httpx.post(
            BREVO_URL,
            headers={"api-key": api_key, "accept": "application/json"},
            json=payload,
            timeout=httpx.Timeout(15.0, connect=5.0),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise RetryableEmailError("Brevo unreachable") from exc
    except httpx.TimeoutException as exc:
        raise TimeoutError("Brevo timed out after the request was sent") from exc
    if resp.status_code == 429 or resp.status_code >= 500:
        raise RetryableEmailError(f"Brevo returned {resp.status_code}")
    if resp.status_code not in (200, 201, 202):
        raise BrevoRejectedError(
            f"Brevo rejected the email ({resp.status_code}{_brevo_code(resp)})"
        )
    try:
        return str(resp.json().get("messageId", ""))
    except ValueError:
        return ""


def _brevo_code(resp: httpx.Response) -> str:
    """Brevo's short error code (e.g. "unauthorized"), never its free-text message, which can
    echo the recipient address."""
    try:
        code = resp.json().get("code")
    except (ValueError, AttributeError):
        return ""
    return f", {code}" if isinstance(code, str) and code.isidentifier() else ""


def send_alert(kind: str, event_id: str, user_id: str, database_url: str | None = None) -> str:
    """RQ job. Returns the final status of this (kind, event, recipient)."""
    if kind not in ALERT_KINDS:
        raise ValueError(f"bad alert kind {kind!r}")
    url = database_url or normalise_db_url(os.environ["DATABASE_URL"])
    eid, uid = uuid.UUID(event_id), uuid.UUID(user_id)
    key = (EmailAlert.kind == kind, EmailAlert.event_id == eid, EmailAlert.user_id == uid)
    meta = {"kind": kind, "event": event_id, "job": "send_alert"}
    Session = get_sessionmaker(url)
    try:
        support_email = support_address(os.environ.get("SUPPORT_EMAIL"))
    except ValueError:  # checked at startup; never block an alert on it
        support_email = None

    # 1. Create the row if needed and try to claim it, committed before talking to Brevo.
    with Session() as db:
        user = db.get(User, uid)
        email = compose(db, kind, eid, user, support_email) if user else None
        if email is None:
            log.warning("alert skipped: event not found for this user", extra=meta)
            return "missing"
        db.execute(
            insert(EmailAlert)
            .values(id=uuid.uuid4(), kind=kind, event_id=eid, user_id=uid, to_email=user.email)
            .on_conflict_do_nothing(constraint="uq_email_alerts_event_user")
        )
        claimed = db.execute(
            update(EmailAlert)
            .where(*key, EmailAlert.status.in_(("pending", "retry")))
            .values(
                status="sending", attempts=EmailAlert.attempts + 1, updated_at=datetime.now(UTC)
            )
            .returning(EmailAlert.id)
        ).scalar_one_or_none()
        db.commit()
        if claimed is None:
            status = db.scalar(select(EmailAlert.status).where(*key))
            log.info("alert already handled", extra={**meta, "status": status})
            return status or "missing"
        to_email, to_name = user.email, user.name

    # 2. Send (or log), then record the outcome.
    base_url = os.environ.get("BASE_URL", "").strip().rstrip("/")
    api_key = os.environ.get("BREVO_API_KEY", "").strip()
    html, text = render(email, base_url)
    message_id, error, retry = None, None, False
    reraise: BaseException | None = None
    if not api_key:
        status = "logged"
        log.info(
            "email not sent (BREVO_API_KEY unset)",
            extra={
                **meta,
                "to": mask_email(to_email),
                "subject": email.subject,
                "bytes": len(html.encode()) + (len(email.attachment[1]) if email.attachment else 0),
            },
        )
    else:
        try:
            message_id = _send_brevo(
                api_key,
                os.environ.get("MAIL_FROM", ""),
                to_email,
                to_name,
                email.subject,
                html,
                text,
                email.attachment,
                reply_to=support_email,
            )
            status = "sent"
        except RetryableEmailError as exc:
            status, error, retry = "retry", str(exc), True
        except BrevoRejectedError as exc:
            # Record first so the next attempt can claim the row, then raise the real error.
            status, error, reraise = "retry", str(exc), exc
        except TimeoutError as exc:
            status, error = "unknown", str(exc)
        except Exception as exc:
            status, error = "failed", f"{type(exc).__name__}: {exc}"[:300]

    with Session() as db:
        db.execute(
            update(EmailAlert)
            .where(*key)
            .values(
                status=status,
                provider_message_id=message_id,
                last_error=error,
                sent_at=datetime.now(UTC) if status in ("sent", "logged") else None,
                updated_at=datetime.now(UTC),
            )
        )
        db.commit()

    log.info("alert %s", status, extra={**meta, "status": status, "error": error})
    if reraise is not None:
        raise reraise  # RQ marks the job failed and schedules the next attempt with backoff
    if retry:
        raise RetryableEmailError(error)  # RQ schedules the next attempt with backoff
    return status
