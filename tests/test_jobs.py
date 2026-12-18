"""Email alert jobs: one email per event per recipient, retries, content rules (Brevo mocked)."""

import base64
import re
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from bashey import emails, google_oauth, ledger
from bashey.models import EmailAlert, LoginEvent

from .conftest import needs_db

pytestmark = needs_db


class FakeBrevo:
    """Stands in for httpx.post to Brevo. Records every email it 'sends'."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.sent: list[dict] = []

    def __call__(self, url, headers, json, timeout):
        assert url == emails.BREVO_URL and headers["api-key"] == "xkeysib-test"
        self.sent.append(json)
        r = self.responses.pop(0) if self.responses else 201
        if isinstance(r, Exception):
            raise r
        if isinstance(r, httpx.Response):
            return r
        return httpx.Response(
            r, json={"messageId": f"<m{len(self.sent)}@brevo>"} if r == 201 else {}
        )

    def to(self):
        return sorted(m["to"][0]["email"] for m in self.sent)


@pytest.fixture
def brevo(monkeypatch):
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test")
    monkeypatch.setenv("MAIL_FROM", "Bashey Alerts <alerts@example.com>")
    monkeypatch.setenv("SUPPORT_EMAIL", "support@example.com")
    fake = FakeBrevo()
    monkeypatch.setattr(emails.httpx, "post", fake)
    return fake


@pytest.fixture
def pair(db, make_user):
    ua, a = make_user("Johnson Ade", balance_kobo=1_000_000)
    ub, b = make_user("Ada Obi")
    t = ledger.make_transfer(
        db,
        sender_account_id=a.id,
        recipient_account_number=b.account_number,
        amount_kobo=500_000,
        note="rent",
        idempotency_key="k" * 16,
    ).transfer
    return ua, a, ub, b, t


def alert(db, kind, event_id, user_id):
    db.expire_all()
    return db.scalar(
        select(EmailAlert).where(
            EmailAlert.kind == kind, EmailAlert.event_id == event_id, EmailAlert.user_id == user_id
        )
    )


def run(kind, event_id, user_id, settings):
    return emails.send_alert(kind, str(event_id), str(user_id), settings.database_url)


def test_duplicate_transfer_jobs_send_one_email_per_recipient(settings, db, pair, brevo):
    ua, a, ub, b, t = pair
    for _ in range(3):  # e.g. RQ re-delivery, a double enqueue, a manual re-run
        for user in (ua, ub):
            run("transfer", t.id, user.id, settings)
    assert brevo.to() == sorted([ua.email, ub.email])
    subjects = sorted(m["subject"] for m in brevo.sent)
    assert subjects == ["You received ₦5,000.00 from Johnson A.", "You sent ₦5,000.00 to Ada O."]
    for m in brevo.sent:
        assert m["sender"] == {"name": "Bashey Alerts", "email": "alerts@example.com"}
        assert m["replyTo"] == {"email": "support@example.com", "name": "Bashey Support"}
        assert m["textContent"] and m["htmlContent"]
        pdf = base64.b64decode(m["attachment"][0]["content"])
        assert pdf.startswith(b"%PDF") and m["attachment"][0]["name"].endswith(".pdf")
        body = m["htmlContent"] + m["textContent"]
        # Never full account numbers or balances; logo by absolute URL; inline CSS only
        assert a.account_number not in body and b.account_number not in body
        assert "balance" not in body.lower()
        assert "http://testserver/static/brand/bashey-logo-light.png" in m["htmlContent"]
        assert "<style" not in m["htmlContent"] and "stylesheet" not in m["htmlContent"]
        assert "Test mode · no real money · Bashey is a demo app" in body
    assert alert(db, "transfer", t.id, ua.id).status == "sent"


def test_duplicate_deposit_jobs_send_one_email(settings, db, make_user, brevo):
    user, acc = make_user("Ada Obi")
    f = ledger.create_funding(db, account_id=acc.id, amount_kobo=1_000_000, provider="paystack")
    ledger.credit_funding(db, reference=f.reference, amount_kobo=1_000_000)
    for _ in range(3):
        run("deposit", f.id, user.id, settings)
    assert len(brevo.sent) == 1
    assert brevo.sent[0]["subject"] == "₦10,000.00 added to your wallet"
    assert "attachment" in brevo.sent[0]
    assert all(m["replyTo"]["email"] == "support@example.com" for m in brevo.sent)


def test_alert_refused_for_someone_not_on_the_event(settings, db, pair, make_user, brevo):
    *_, t = pair
    eve, _ = make_user("Eve")
    assert run("transfer", t.id, eve.id, settings) == "missing"
    assert brevo.sent == []


def test_login_sends_exactly_one_signin_alert(app, db, brevo, monkeypatch):
    monkeypatch.setattr(
        google_oauth,
        "finish",
        lambda settings, code, code_verifier: {
            "sub": "g-555",
            "email": "tolu@example.com",
            "email_verified": True,
            "name": "Tolu Bello",
        },
    )
    ua = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) Safari/604.1"}
    with TestClient(app, follow_redirects=False, headers=ua) as client:
        start = client.get("/auth/google/login")
        state = re.search(r"state=([^&]+)", start.headers["location"]).group(1)
        assert client.get(f"/auth/google/callback?code=c&state={state}").status_code == 303
    assert len(brevo.sent) == 1
    msg = brevo.sent[0]
    assert msg["subject"] == "New sign-in to Bashey" and msg["to"][0]["email"] == "tolu@example.com"
    assert "Safari on iPhone" in msg["textContent"]
    acct = ledger.account_for_user(db, db.scalar(select(LoginEvent)).user_id)
    subject = f"Bashey support · account ****{acct.account_number[-4:]}"
    assert (
        f"If this wasn't you, contact support: support@example.com (subject: {subject})"
        in msg["textContent"]
    )
    links = [unquote(h) for h in re.findall(r'href="(mailto:[^"]+)"', msg["htmlContent"])]
    assert links == [f"mailto:support@example.com?subject={subject}"]
    assert acct.account_number not in msg["htmlContent"] + msg["textContent"]
    assert msg["sender"]["email"] == "alerts@example.com"
    assert msg["replyTo"]["email"] == "support@example.com"
    assert "attachment" not in msg
    # Re-running the same job (e.g. RQ retry after a crash) doesn't send again.
    event = db.scalar(select(LoginEvent))
    run("signin", event.id, event.user_id, app.state.settings)
    assert len(brevo.sent) == 1


def test_logged_not_sent_without_brevo_key(settings, db, pair, caplog):
    ua, *_, t = pair
    import logging

    with caplog.at_level(logging.INFO, logger="bashey.emails"):
        assert run("transfer", t.id, ua.id, settings) == "logged"
        assert run("transfer", t.id, ua.id, settings) == "logged"
    row = alert(db, "transfer", t.id, ua.id)
    assert row.attempts == 1
    logged = " ".join(r.getMessage() + str(getattr(r, "subject", "")) for r in caplog.records)
    assert "View receipt" not in logged and "rent" not in logged  # body is never logged


def test_retries_on_5xx_then_succeeds(settings, db, pair, brevo):
    ua, *_, t = pair
    brevo.responses = [503, httpx.ConnectError("down"), 201]
    for _ in range(2):
        with pytest.raises(emails.RetryableEmailError):  # RQ sees the error and schedules a retry
            run("transfer", t.id, ua.id, settings)
        assert alert(db, "transfer", t.id, ua.id).status == "retry"
    assert run("transfer", t.id, ua.id, settings) == "sent"
    assert alert(db, "transfer", t.id, ua.id).attempts == 3 and len(brevo.sent) == 3


def test_ambiguous_timeout_not_retried(settings, db, pair, brevo):
    ua, *_, t = pair
    brevo.responses = [httpx.ReadTimeout("slow")]
    assert run("transfer", t.id, ua.id, settings) == "unknown"
    assert run("transfer", t.id, ua.id, settings) == "unknown"
    assert len(brevo.sent) == 1  # Brevo may have sent it: never risk a duplicate


@pytest.mark.parametrize("status_code", [400, 401])
def test_brevo_rejection_raises_so_rq_retries(settings, db, pair, brevo, status_code):
    ua, *_, t = pair
    brevo.responses = [httpx.Response(status_code, json={"code": "unauthorized", "message": "x"})]
    # The job raises (RQ marks it failed and schedules a retry) instead of swallowing it.
    with pytest.raises(emails.BrevoRejectedError, match=f"rejected the email \\({status_code}"):
        run("transfer", t.id, ua.id, settings)
    row = alert(db, "transfer", t.id, ua.id)
    assert row.status == "retry" and row.attempts == 1 and "unauthorized" in row.last_error
    # The retry can claim the row again and, once Brevo accepts, sends exactly one email.
    assert run("transfer", t.id, ua.id, settings) == "sent"
    assert run("transfer", t.id, ua.id, settings) == "sent"
    assert alert(db, "transfer", t.id, ua.id).attempts == 2 and len(brevo.sent) == 2


def test_pin_set_and_change_send_one_alert_each(app, db, make_user, login, brevo, settings):
    from bashey.models import PinEvent

    user, _ = make_user("Ada Obi", pin=None)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, user)
        r = client.post(
            "/pin/set", data={"csrf_token": csrf, "new_pin": "246813", "confirm_pin": "246813"}
        )
        assert r.status_code == 303
        r = client.post(
            "/pin/change",
            data={
                "csrf_token": csrf,
                "current_pin": "246813",
                "new_pin": "975310",
                "confirm_pin": "975310",
            },
        )
        assert r.status_code == 303
    events = db.scalars(select(PinEvent).order_by(PinEvent.created_at)).all()
    assert [e.kind for e in events] == ["set", "changed"]
    for _ in range(2):  # re-delivered jobs don't send twice
        for e in events:
            run("pin", e.id, user.id, settings)
    assert [m["subject"] for m in brevo.sent] == [
        "Your Bashey transaction PIN was set",
        "Your Bashey transaction PIN was changed",
    ]
    changed = brevo.sent[1]
    assert "Your Bashey transaction PIN was changed." in changed["htmlContent"]
    assert (
        "Your Bashey transaction PIN was changed.\n" in changed["textContent"]
        and "If this wasn't you, contact support: support@example.com" in changed["textContent"]
    )
    for m in brevo.sent:
        body = m["textContent"] + m["htmlContent"]
        assert "246813" not in body and "975310" not in body  # never the PIN itself
        assert m["to"][0]["email"] == user.email and "attachment" not in m
    assert {alert(db, "pin", e.id, user.id).status for e in events} == {"sent"}


def test_pin_alert_refused_for_another_user(settings, db, make_user, brevo):
    from bashey import pin as pins

    ada, _ = make_user("Ada Obi", pin=None)
    eve, _ = make_user("Eve")
    event = pins.set_pin(db, user_id=ada.id, pin="246813", pepper=settings.pin_pepper, kind="set")
    assert run("pin", event.id, eve.id, settings) == "missing"
    assert brevo.sent == []
