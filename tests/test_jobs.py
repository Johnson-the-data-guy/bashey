"""Receipt and email-alert jobs: idempotency and retry behaviour (Brevo mocked)."""

import httpx
import pytest
from sqlalchemy import func, select

from bashey import emails, jobs, ledger
from bashey.models import EmailAlert, Receipt

from .conftest import needs_db

pytestmark = needs_db


@pytest.fixture
def transfer(db, make_user):
    _, a = make_user("Ada Obi", balance_kobo=10_000)
    _, b = make_user("Bayo Ade")
    return ledger.make_transfer(db, sender_account_id=a.id, recipient_account_number=b.account_number,
                                amount_kobo=1_000, note="", idempotency_key="k" * 16).transfer


def alert(db, transfer, role):
    db.expire_all()
    return db.scalar(select(EmailAlert).where(EmailAlert.transfer_id == transfer.id,
                                              EmailAlert.role == role))


def test_receipt_is_idempotent(settings, db, transfer):
    assert jobs.write_receipt(str(transfer.id), settings.database_url) is True
    assert jobs.write_receipt(str(transfer.id), settings.database_url) is False
    assert db.scalar(select(func.count()).select_from(Receipt)) == 1


def test_email_logged_without_brevo_key(settings, db, transfer):
    for _ in range(3):
        emails.send_transfer_email(str(transfer.id), "sender", settings.database_url)
    row = alert(db, transfer, "sender")
    assert row.status == "logged" and row.attempts == 1


class FakeBrevo:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers, json, timeout):
        self.calls.append(json["to"][0]["email"])
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r, json={"messageId": "<m1@brevo>"} if r == 201 else {})


@pytest.fixture
def brevo_env(monkeypatch):
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test")
    monkeypatch.setenv("BREVO_SENDER_EMAIL", "alerts@example.com")


def test_email_sent_at_most_once(settings, db, transfer, brevo_env, monkeypatch):
    fake = FakeBrevo(201)
    monkeypatch.setattr(emails.httpx, "post", fake)
    assert emails.send_transfer_email(str(transfer.id), "recipient", settings.database_url) == "sent"
    assert emails.send_transfer_email(str(transfer.id), "recipient", settings.database_url) == "sent"
    assert len(fake.calls) == 1
    row = alert(db, transfer, "recipient")
    assert row.status == "sent" and row.provider_message_id == "<m1@brevo>"


def test_email_retries_on_5xx_then_succeeds(settings, db, transfer, brevo_env, monkeypatch):
    fake = FakeBrevo(503, httpx.ConnectError("down"), 201)
    monkeypatch.setattr(emails.httpx, "post", fake)
    for _ in range(2):
        with pytest.raises(emails.RetryableEmailError):  # RQ sees the error and schedules a retry
            emails.send_transfer_email(str(transfer.id), "sender", settings.database_url)
        assert alert(db, transfer, "sender").status == "retry"
    assert emails.send_transfer_email(str(transfer.id), "sender", settings.database_url) == "sent"
    row = alert(db, transfer, "sender")
    assert row.attempts == 3 and len(fake.calls) == 3


def test_ambiguous_timeout_is_not_retried(settings, db, transfer, brevo_env, monkeypatch):
    fake = FakeBrevo(httpx.ReadTimeout("slow"))
    monkeypatch.setattr(emails.httpx, "post", fake)
    assert emails.send_transfer_email(str(transfer.id), "sender", settings.database_url) == "unknown"
    assert emails.send_transfer_email(str(transfer.id), "sender", settings.database_url) == "unknown"
    assert len(fake.calls) == 1  # never risk a duplicate email


def test_permanent_rejection_not_retried(settings, db, transfer, brevo_env, monkeypatch):
    fake = FakeBrevo(400)
    monkeypatch.setattr(emails.httpx, "post", fake)
    assert emails.send_transfer_email(str(transfer.id), "sender", settings.database_url) == "failed"
    assert emails.send_transfer_email(str(transfer.id), "sender", settings.database_url) == "failed"
    assert len(fake.calls) == 1
