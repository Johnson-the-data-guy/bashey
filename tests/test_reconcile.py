"""python -m bashey.reconcile: finds broken books, says what's wrong, and never writes."""

import pytest
from sqlalchemy import delete, func, select, text, update

from bashey import ledger, reconcile
from bashey.models import Account, Conversion, LedgerEntry

from .conftest import needs_db
from .test_conversions import convert, store_rates

pytestmark = needs_db


def snapshot(db):
    """Everything reconcile could touch, to prove it touched nothing."""
    db.expire_all()
    return (
        db.execute(
            select(Account.id, Account.balance_kobo, Account.currency).order_by(Account.id)
        ).all(),
        db.execute(
            select(LedgerEntry.id, LedgerEntry.amount_kobo, LedgerEntry.direction).order_by(
                LedgerEntry.id
            )
        ).all(),
        db.scalar(select(func.count()).select_from(Conversion)),
    )


def run(capsys) -> tuple[int, str]:
    code = reconcile.main([])
    out = capsys.readouterr()
    return code, out.out + out.err


def ngn_to_gbp(db, make_user):
    """The reported case: ₦50,000 -> £25 for a user holding ₦100,000, plus a transfer."""
    user, ngn = make_user("Alice Ade", balance_kobo=10_000_000)
    _, bola = make_user("Bola Eze")
    c = convert(db, user, "NGN", "GBP", 5_000_000, store_rates(db)).conversion
    ledger.make_transfer(
        db,
        sender_account_id=ngn.id,
        recipient_account_number=bola.account_number,
        amount_kobo=1_000_000,
        note="",
        idempotency_key="reconcile-test-1",
    )
    return user, ngn, c


def test_clean_books_pass_and_nothing_changes(db, make_user, capsys):
    ngn_to_gbp(db, make_user)
    before = snapshot(db)
    report = reconcile.check(db)
    db.rollback()
    assert report.ok and report.conversions_checked == 1
    assert report.currency_totals["NGN"] == (0, 0) and report.currency_totals["GBP"] == (0, 0)

    code, out = run(capsys)
    assert code == 0, out
    assert "Conversions: 1 checked, 0 not balanced" in out
    assert "RESULT: books balance." in out
    assert snapshot(db) == before


@pytest.mark.books_may_be_broken
def test_finds_naira_balance_not_debited(db, make_user, capsys):
    """The production symptom: GBP credited, the naira balance left where it was."""
    _, ngn, c = ngn_to_gbp(db, make_user)
    db.execute(
        update(Account)
        .where(Account.id == ngn.id)
        .values(balance_kobo=Account.balance_kobo + c.from_amount)
    )
    db.commit()
    before = snapshot(db)

    code, out = run(capsys)
    assert code == 1, out
    assert f"NGN {ngn.account_number} (user) Alice Ade" in out
    assert "balance ₦90,000.00, ledger ₦40,000.00, difference +₦50,000.00" in out
    assert "NGN: ledger rows net ₦0.00, balances sum +₦50,000.00   <-- NOT BALANCED" in out
    assert "Conversions: 1 checked, 0 not balanced" in out  # the rows themselves are fine
    assert "RESULT: PROBLEMS FOUND" in out
    assert snapshot(db) == before


@pytest.mark.books_may_be_broken
def test_finds_conversion_missing_its_naira_debit(db, make_user, capsys):
    """Same symptom, other cause: the debit row was never written, balance agrees with it."""
    _, ngn, c = ngn_to_gbp(db, make_user)
    db.execute(
        delete(LedgerEntry).where(
            LedgerEntry.conversion_id == c.id, LedgerEntry.account_id == ngn.id
        )
    )
    db.execute(
        update(Account)
        .where(Account.id == ngn.id)
        .values(balance_kobo=Account.balance_kobo + c.from_amount)
    )
    db.commit()

    code, out = run(capsys)
    assert code == 1, out
    assert "where balance != ledger sum" in out and "0 where balance != ledger sum" in out
    assert "Conversions: 1 checked, 1 not balanced" in out
    assert c.reference in out
    for fault in (
        "3 ledger rows, expected 4",
        "user NGN wallet debited 0 time(s)",
        "NGN rows net +₦50,000.00 (money created or lost)",
    ):
        assert fault in out
    assert "NGN: ledger rows net +₦50,000.00, balances sum +₦50,000.00" in out


@pytest.mark.books_may_be_broken
def test_finds_row_in_wrong_currency(db, make_user):
    _, ngn, c = ngn_to_gbp(db, make_user)
    db.execute(
        update(LedgerEntry)
        .where(LedgerEntry.conversion_id == c.id, LedgerEntry.account_id == ngn.id)
        .values(currency="GBP")
    )
    db.commit()
    report = reconcile.check(db)
    db.rollback()
    assert len(report.wrong_currency_rows) == 1
    assert [p.reference for p in report.conversion_problems] == [c.reference]
    assert not report.ok


def test_its_transaction_refuses_writes(db, make_user, capsys, monkeypatch):
    """Even if a check tried to write, Postgres would refuse: the session is read-only."""
    ngn_to_gbp(db, make_user)
    before = snapshot(db)

    def writes(conn):
        conn.execute(text("UPDATE accounts SET balance_kobo = balance_kobo + 1"))

    monkeypatch.setattr(reconcile, "check", writes)
    code, out = run(capsys)
    assert code == 2
    assert "read-only transaction" in out
    assert snapshot(db) == before


def test_needs_database_url(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    code, out = run(capsys)
    assert code == 2 and "DATABASE_URL is not set" in out
