"""Paystack webhook and callback: signature check, idempotent crediting, failed fundings."""

import hashlib
import hmac
import json
import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from bashey import ledger
from bashey.models import Funding, LedgerEntry

from .conftest import needs_db

pytestmark = needs_db
SECRET = "sk_test_dummy"  # matches conftest PAYSTACK_SECRET_KEY


def signed(payload: dict, secret: str = SECRET) -> tuple[bytes, dict]:
    raw = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha512).hexdigest()
    return raw, {"x-paystack-signature": sig, "content-type": "application/json"}


def charge(reference: str, amount: int, currency: str = "NGN") -> dict:
    return {
        "event": "charge.success",
        "data": {
            "reference": reference,
            "amount": amount,
            "currency": currency,
            "status": "success",
        },
    }


def pending_funding(db, account, amount):
    return ledger.create_funding(db, account_id=account.id, amount_kobo=amount, provider="paystack")


def test_rejects_bad_signature(app, db, make_user):
    _, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    raw, headers = signed(charge(f.reference, 50_000), secret="sk_test_wrong")
    with TestClient(app) as client:
        assert client.post("/webhooks/paystack", content=raw, headers=headers).status_code == 401
        no_sig = {"content-type": "application/json"}
        assert client.post("/webhooks/paystack", content=raw, headers=no_sig).status_code == 401
        # Valid signature but body tampered after signing
        raw2, headers2 = signed(charge(f.reference, 50_000))
        tampered = raw2.replace(b"50000", b"99999")
        assert (
            client.post("/webhooks/paystack", content=tampered, headers=headers2).status_code == 401
        )
    db.refresh(acc)
    assert acc.balance_kobo == 0
    assert db.get(Funding, f.id).status == "pending"


def test_credits_once_for_repeated_reference(app, db, make_user):
    _, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    raw, headers = signed(charge(f.reference, 50_000))
    with TestClient(app) as client:
        first = client.post("/webhooks/paystack", content=raw, headers=headers)
        second = client.post("/webhooks/paystack", content=raw, headers=headers)
    assert first.json() == {"status": "credited"}
    assert second.json() == {"status": "duplicate"}
    db.refresh(acc)
    assert acc.balance_kobo == 50_000
    assert (
        db.scalar(
            select(func.count()).select_from(LedgerEntry).where(LedgerEntry.funding_id == f.id)
        )
        == 2
    )  # one debit + one credit


def test_concurrent_duplicate_webhooks_credit_once(app, db, make_user):
    _, acc = make_user()
    f = pending_funding(db, acc, 20_000)
    raw, headers = signed(charge(f.reference, 20_000))
    statuses = []
    barrier = threading.Barrier(6)

    with TestClient(app) as client:

        def hit():
            barrier.wait()
            statuses.append(
                client.post("/webhooks/paystack", content=raw, headers=headers).json()["status"]
            )

        threads = [threading.Thread(target=hit) for _ in range(6)]
        [t.start() for t in threads]
        [t.join(timeout=30) for t in threads]
    assert sorted(statuses) == ["credited"] + ["duplicate"] * 5
    db.refresh(acc)
    assert acc.balance_kobo == 20_000


def test_amount_mismatch_not_credited(app, db, make_user):
    _, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    raw, headers = signed(charge(f.reference, 5_000_000))
    with TestClient(app) as client:
        assert client.post("/webhooks/paystack", content=raw, headers=headers).json() == {
            "status": "mismatch"
        }
    db.refresh(acc)
    assert acc.balance_kobo == 0


def test_unknown_reference_and_other_events_ignored(app, db, make_user):
    raw, headers = signed(charge("BSH-F-NOPE", 100))
    raw2, headers2 = signed({"event": "transfer.success", "data": {}})
    with TestClient(app) as client:
        assert client.post("/webhooks/paystack", content=raw, headers=headers).json() == {
            "status": "unknown"
        }
        assert client.post("/webhooks/paystack", content=raw2, headers=headers2).json() == {
            "status": "ignored"
        }


def test_callback_page_never_credits(app, db, make_user, login, monkeypatch):
    user, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    from bashey import paystack

    monkeypatch.setattr(paystack, "verify", lambda secret, ref: "success")  # Paystack says paid…
    with TestClient(app) as client:
        login(client, user)
        page = client.get(f"/fund/callback?reference={f.reference}")
    assert page.status_code == 200 and "Confirming payment" in page.text
    db.refresh(acc)
    assert acc.balance_kobo == 0  # …but only the signed webhook moves money


@pytest.mark.parametrize("provider_status", ["failed", "abandoned"])
def test_callback_marks_failed_when_verify_says_failed(
    app, db, make_user, login, monkeypatch, provider_status
):
    user, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    from bashey import paystack

    monkeypatch.setattr(paystack, "verify", lambda secret, ref: provider_status)
    with TestClient(app) as client:
        login(client, user)
        page = client.get(f"/fund/callback?reference={f.reference}")
    assert page.status_code == 200
    assert "Payment failed" in page.text and ">Failed<" in page.text
    assert 'http-equiv="refresh"' not in page.text
    db.refresh(f)
    assert f.status == "failed" and f.credited_at is None
    db.refresh(acc)
    assert acc.balance_kobo == 0


def test_callback_leaves_pending_when_verify_inconclusive(app, db, make_user, login, monkeypatch):
    user, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    from bashey import paystack

    for status in (None, "ongoing"):  # Paystack unreachable, or payment still in progress
        monkeypatch.setattr(paystack, "verify", lambda secret, ref, s=status: s)
        with TestClient(app) as client:
            login(client, user)
            assert (
                "Confirming payment" in client.get(f"/fund/callback?reference={f.reference}").text
            )
        db.refresh(f)
        assert f.status == "pending"


def test_stale_pending_fundings_marked_failed(db, make_user):
    _, acc = make_user(balance_kobo=10_000)  # one old *successful* funding: must stay success
    old = pending_funding(db, acc, 50_000)
    fresh = pending_funding(db, acc, 60_000)
    two_hours_ago = datetime.now(UTC) - timedelta(hours=2)
    db.execute(
        update(Funding)
        .where(Funding.id.in_([old.id]) | (Funding.status == "success"))
        .values(created_at=two_hours_ago)
    )
    db.commit()

    assert ledger.fail_stale_fundings(db) == [old.reference]
    assert ledger.fail_stale_fundings(db) == []  # idempotent

    statuses = dict(db.execute(select(Funding.reference, Funding.status)).all())
    assert statuses[old.reference] == "failed"
    assert statuses[fresh.reference] == "pending"
    assert sorted(statuses.values()) == ["failed", "pending", "success"]
    db.refresh(acc)
    assert acc.balance_kobo == 10_000


def test_worker_sweep_marks_stale_fundings(settings, db, make_user):
    from bashey.worker import expire_stale_fundings

    _, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    db.execute(
        update(Funding)
        .where(Funding.id == f.id)
        .values(created_at=datetime.now(UTC) - timedelta(minutes=61))
    )
    db.commit()
    assert expire_stale_fundings(settings.database_url) == [f.reference]
    db.refresh(f)
    assert f.status == "failed"


def test_late_success_webhook_never_credits_failed_funding(app, db, make_user, caplog):
    _, acc = make_user()
    f = pending_funding(db, acc, 50_000)
    assert ledger.fail_funding(db, reference=f.reference) is True
    assert ledger.fail_funding(db, reference=f.reference) is False  # already failed

    raw, headers = signed(charge(f.reference, 50_000))
    with TestClient(app) as client:
        assert client.post("/webhooks/paystack", content=raw, headers=headers).json() == {
            "status": "ignored"
        }
    # Capture on the ledger logger itself: the app's logging setup swaps out the root handlers
    # (caplog's included), and the in-process migrations' fileConfig() disables loggers that
    # already exist, which in tests includes bashey.ledger.
    ledger_log = logging.getLogger("bashey.ledger")
    was_disabled, ledger_log.disabled = ledger_log.disabled, False
    ledger_log.addHandler(caplog.handler)
    try:
        assert ledger.credit_funding(db, reference=f.reference, amount_kobo=50_000) == "ignored"
    finally:
        ledger_log.removeHandler(caplog.handler)
        ledger_log.disabled = was_disabled
    assert any(
        r.getMessage() == "charge for failed funding ignored" and r.reference == f.reference
        for r in caplog.records
    )

    db.refresh(f)
    assert f.status == "failed" and f.credited_at is None
    db.refresh(acc)
    assert acc.balance_kobo == 0
    assert (
        db.scalar(
            select(func.count()).select_from(LedgerEntry).where(LedgerEntry.funding_id == f.id)
        )
        == 0
    )
