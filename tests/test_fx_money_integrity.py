"""A conversion must move money, never create it.

Regression for the production report: NGN -> GBP on /fx credited GBP but the naira wallet was
not debited, and the full naira amount could still be sent. Everything here goes through the
real HTTP routes and checks balances the way the user sees them (/home) and the way transfers
check them (/send/review, /send/confirm).
"""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import case, func, select

from bashey import ledger
from bashey.models import CURRENCIES, Account, LedgerEntry

from .conftest import TEST_PIN, needs_db
from .test_conversions import assert_books_balance_per_currency
from .test_fx_web import confirm_data, hidden, review, store_rates

pytestmark = needs_db

# ₦1,250/$, ₦2,000/£, ₦1,600/€ (test_fx_web.RATES): ₦50,000 buys $40, £25, €31.25.
RECEIVE = {"USD": ("$40.00", 4_000), "GBP": ("£25.00", 2_500), "EUR": ("€31.25", 3_125)}


def ledger_totals(db) -> dict[str, int]:
    """Per currency: credits minus debits over every ledger row, all accounts included."""
    signed = func.coalesce(
        func.sum(
            case(
                (LedgerEntry.direction == "credit", LedgerEntry.amount_kobo),
                else_=-LedgerEntry.amount_kobo,
            )
        ),
        0,
    )
    return {cur: db.scalar(select(signed).where(LedgerEntry.currency == cur)) for cur in CURRENCIES}


def assert_every_balance_matches_ledger(db):
    db.expire_all()
    for acc in db.scalars(select(Account)):
        assert acc.balance_kobo == ledger.ledger_sum(db, acc.id), acc.display_name


def home_naira(client) -> str:
    page = client.get("/home")
    assert page.status_code == 200
    return re.search(r'<span class="balance-value">([^<]*)</span>', page.text).group(1).strip()


def wallet_balance(db, user, currency) -> int:
    db.expire_all()
    acc = db.scalar(select(Account).where(Account.user_id == user.id, Account.currency == currency))
    return acc.balance_kobo if acc else 0


@pytest.mark.parametrize("to", ["GBP", "USD", "EUR"])  # GBP: the reported case
def test_ngn_conversion_debits_naira_everywhere(app, db, make_user, login, to):
    alice, _ = make_user("Alice Ade", balance_kobo=10_000_000)  # ₦100,000
    bola_user, bola = make_user("Bola Eze")
    store_rates(db)
    before = ledger_totals(db)
    receive_text, receive_minor = RECEIVE[to]

    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        assert home_naira(client) == "₦100,000.00"

        # /fx preview -> review sheet -> confirm
        assert client.get("/fx", params={"from": "NGN", "to": to}).status_code == 200
        preview = client.get("/fx/quote", params={"from": "NGN", "to": to, "amount": "50,000"})
        assert preview.json()["ok"] and preview.json()["receive"] == receive_text
        sheet = review(client, csrf, frm="NGN", to=to, amount="50,000")
        assert sheet.status_code == 200 and receive_text in sheet.text
        done = client.post("/fx/confirm", data=confirm_data(csrf, sheet.text))
        assert done.status_code == 303 and "/fx/success/" in done.headers["location"]

        # As the user sees it: naira went down, the foreign wallet went up.
        assert home_naira(client) == "₦50,000.00"
        assert receive_text in client.get("/home").text

        # As transfers check it: only the ₦50,000 left can be sent.
        over = client.post(
            "/send/review",
            data={"csrf_token": csrf, "account": bola.account_number, "amount": "50,000.01"},
        )
        assert over.status_code == 422 and "Insufficient balance" in over.text
        full = client.post(
            "/send/confirm",
            data={
                "csrf_token": csrf,
                "account": bola.account_number,
                "amount_kobo": "10000000",  # the whole pre-conversion ₦100,000
                "note": "",
                "idempotency_key": "full-amount-after-fx",
                "pin": TEST_PIN,  # the right PIN, so the balance check is what refuses it
            },
        )
        assert full.status_code == 422 and "Insufficient balance" in full.text
        ok = client.post(
            "/send/review",
            data={"csrf_token": csrf, "account": bola.account_number, "amount": "50,000"},
        )
        assert ok.status_code == 200
        sent = client.post(
            "/send/confirm",
            data={
                "pin": TEST_PIN,
                **{
                    k: hidden(ok.text, k)
                    for k in ("csrf_token", "account", "amount_kobo", "note", "idempotency_key")
                },
            },
        )
        assert sent.status_code == 303
        assert home_naira(client) == "₦0.00"

    assert wallet_balance(db, alice, "NGN") == 0
    assert wallet_balance(db, alice, to) == receive_minor
    assert wallet_balance(db, bola_user, "NGN") == 5_000_000
    # The invariant: no currency's ledger total moved, every balance is its ledger sum.
    assert ledger_totals(db) == before
    assert_every_balance_matches_ledger(db)
    assert_books_balance_per_currency(db)


def test_gbp_round_trip_keeps_every_currency_whole(app, db, make_user, login):
    alice, _ = make_user("Alice Ade", balance_kobo=10_000_000)
    store_rates(db)
    before = ledger_totals(db)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        for frm, to, amount in (("NGN", "GBP", "16,000"), ("GBP", "EUR", "5"), ("GBP", "NGN", "3")):
            sheet = review(client, csrf, frm=frm, to=to, amount=amount)
            assert sheet.status_code == 200, sheet.text
            assert (
                client.post("/fx/confirm", data=confirm_data(csrf, sheet.text)).status_code == 303
            )
            assert ledger_totals(db) == before, (frm, to)
            assert_every_balance_matches_ledger(db)
    # ₦16,000 -> £8; £5 -> €6.25 (1.25 € per £); £3 -> ₦6,000.
    assert wallet_balance(db, alice, "NGN") == 10_000_000 - 1_600_000 + 600_000
    assert wallet_balance(db, alice, "GBP") == 0
    assert wallet_balance(db, alice, "EUR") == 625
    assert_books_balance_per_currency(db)
