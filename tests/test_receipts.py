"""Receipt page + PDF: owners only, built on demand."""

import pytest
from fastapi.testclient import TestClient

from bashey import ledger

from .conftest import needs_db

pytestmark = needs_db


@pytest.fixture
def setup(db, make_user):
    alice, a = make_user("Alice Ade", balance_kobo=100_000)
    bola, b = make_user("Bola Eze")
    eve, _ = make_user("Eve Stranger")
    t = ledger.make_transfer(
        db,
        sender_account_id=a.id,
        recipient_account_number=b.account_number,
        amount_kobo=12_345,
        note="suya",
        idempotency_key="r" * 16,
    ).transfer
    deposit = ledger.activity(db, a.id, kind="deposits")[0].reference
    db.commit()
    return alice, a, bola, b, eve, t.reference, deposit


def test_receipt_visible_to_both_parties(app, setup, login):
    alice, a, bola, b, _, ref, _ = setup
    for user in (alice, bola):
        with TestClient(app) as client:
            login(client, user)
            r = client.get(f"/receipts/{ref}")
        assert r.status_code == 200
        for text in (
            "Transaction receipt",
            "Completed",
            "₦123.45",
            "suya",
            "₦0.00",
            "WAT",
            f"****{a.account_number[-4:]}",
            f"****{b.account_number[-4:]}",
            "Download PDF",
        ):
            assert text in r.text, text
        assert a.account_number not in r.text and b.account_number not in r.text


def test_deposit_receipt(app, setup, login):
    alice, *_, deposit = setup
    with TestClient(app) as client:
        login(client, alice)
        r = client.get(f"/receipts/{deposit}")
    assert r.status_code == 200
    assert "Deposit receipt" in r.text and "Simulated funding" in r.text and "₦1,000.00" in r.text


def test_receipt_404_for_anyone_not_on_the_transaction(app, setup, login):
    alice, _, bola, _, eve, ref, deposit = setup
    with TestClient(app) as client:
        login(client, eve)
        for path in (
            f"/receipts/{ref}",
            f"/receipts/{ref}.pdf",
            f"/receipts/{deposit}",
            f"/receipts/{deposit}.pdf",
            "/receipts/BSH-T-NOPE",
        ):
            assert client.get(path).status_code == 404, path
        login(client, bola)  # Bola was on the transfer, but not on Alice's deposit
        assert client.get(f"/receipts/{deposit}").status_code == 404
    with TestClient(app, follow_redirects=False) as anon:
        assert anon.get(f"/receipts/{ref}").status_code == 303  # not signed in -> landing


def test_pdf_route_returns_pdf(app, setup, login):
    alice, *_, ref, deposit = setup
    with TestClient(app) as client:
        login(client, alice)
        for reference in (ref, deposit):
            r = client.get(f"/receipts/{reference}.pdf")
            assert r.status_code == 200
            assert r.headers["content-type"] == "application/pdf"
            assert r.content.startswith(b"%PDF") and len(r.content) > 2_000
            assert f'filename="bashey-receipt-{reference}.pdf"' in r.headers["content-disposition"]
