"""Transfer maths, rejections, idempotency and concurrency against real Postgres."""

import threading
import uuid

import pytest
from sqlalchemy import func, select

from bashey import ledger
from bashey.ledger import TransferError
from bashey.models import LedgerEntry, Transfer

from .conftest import needs_db

pytestmark = needs_db


def key() -> str:
    return uuid.uuid4().hex


def balance(db, account) -> int:
    db.refresh(account)
    return account.balance_kobo


def assert_books_balance(db, *accounts):
    """Balance column == ledger sum for each account, and credits == debits overall."""
    for acc in accounts:
        assert balance(db, acc) == ledger.ledger_sum(db, acc.id)
    credits = db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
            LedgerEntry.direction == "credit"
        )
    )
    debits = db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
            LedgerEntry.direction == "debit"
        )
    )
    assert credits == debits


def test_transfer_maths(db, make_user):
    _, a = make_user("Ada Obi", balance_kobo=100_000)
    _, b = make_user("Bayo Ade")
    res = ledger.make_transfer(
        db,
        sender_account_id=a.id,
        recipient_account_number=b.account_number,
        amount_kobo=12_345,
        note="lunch",
        idempotency_key=key(),
    )
    assert res.created
    assert balance(db, a) == 100_000 - 12_345
    assert balance(db, b) == 12_345
    rows = db.scalars(select(LedgerEntry).where(LedgerEntry.transfer_id == res.transfer.id)).all()
    assert sorted((r.direction, r.amount_kobo) for r in rows) == [
        ("credit", 12_345),
        ("debit", 12_345),
    ]
    assert_books_balance(db, a, b)


def test_insufficient_funds(db, make_user):
    _, a = make_user(balance_kobo=5_000)
    _, b = make_user()
    with pytest.raises(TransferError) as exc:
        ledger.make_transfer(
            db,
            sender_account_id=a.id,
            recipient_account_number=b.account_number,
            amount_kobo=5_001,
            note="",
            idempotency_key=key(),
        )
    assert exc.value.code == "insufficient_funds"
    assert balance(db, a) == 5_000 and balance(db, b) == 0
    assert db.scalar(select(func.count()).select_from(Transfer)) == 0


@pytest.mark.parametrize("amount", [0, -1, -100_000])
def test_rejects_non_positive(db, make_user, amount):
    _, a = make_user(balance_kobo=5_000)
    _, b = make_user()
    with pytest.raises(TransferError) as exc:
        ledger.make_transfer(
            db,
            sender_account_id=a.id,
            recipient_account_number=b.account_number,
            amount_kobo=amount,
            note="",
            idempotency_key=key(),
        )
    assert exc.value.code == "bad_amount"


def test_rejects_self_and_unknown(db, make_user):
    _, a = make_user(balance_kobo=5_000)
    with pytest.raises(TransferError) as exc:
        ledger.make_transfer(
            db,
            sender_account_id=a.id,
            recipient_account_number=a.account_number,
            amount_kobo=100,
            note="",
            idempotency_key=key(),
        )
    assert exc.value.code == "self_transfer"
    with pytest.raises(TransferError) as exc:
        ledger.make_transfer(
            db,
            sender_account_id=a.id,
            recipient_account_number="9999999999",
            amount_kobo=100,
            note="",
            idempotency_key=key(),
        )
    assert exc.value.code == "unknown_account"
    # The system settlement account is never a valid recipient.
    with pytest.raises(TransferError):
        ledger.make_transfer(
            db,
            sender_account_id=a.id,
            recipient_account_number="0000000000",
            amount_kobo=100,
            note="",
            idempotency_key=key(),
        )
    assert balance(db, a) == 5_000


def test_idempotent_transfer(db, make_user):
    _, a = make_user(balance_kobo=10_000)
    _, b = make_user()
    k = key()
    first = ledger.make_transfer(
        db,
        sender_account_id=a.id,
        recipient_account_number=b.account_number,
        amount_kobo=3_000,
        note="rent",
        idempotency_key=k,
    )
    again = ledger.make_transfer(
        db,
        sender_account_id=a.id,
        recipient_account_number=b.account_number,
        amount_kobo=3_000,
        note="rent",
        idempotency_key=k,
    )
    assert first.created and not again.created
    assert again.transfer.reference == first.transfer.reference
    assert balance(db, a) == 7_000 and balance(db, b) == 3_000
    assert db.scalar(select(func.count()).select_from(Transfer)) == 1


def _run_concurrently(n, fn):
    barrier = threading.Barrier(n)
    results, errors = [], []

    def worker(i):
        barrier.wait()
        try:
            results.append(fn(i))
        except Exception as exc:  # collected and inspected by the test
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results, errors


def test_concurrent_transfers_cannot_overspend(Session, db, make_user):
    _, a = make_user(balance_kobo=100_000)
    _, b = make_user()
    _, c = make_user()

    def send(i):
        with Session() as s:  # each thread has its own connection, like separate app copies
            target = b if i % 2 else c
            return ledger.make_transfer(
                s,
                sender_account_id=a.id,
                recipient_account_number=target.account_number,
                amount_kobo=30_000,
                note="",
                idempotency_key=key(),
            )

    results, errors = _run_concurrently(10, send)
    assert len(results) == 3, errors  # 3 x 30,000 fits in 100,000; a 4th would overdraw
    assert len(errors) == 7
    assert all(isinstance(e, TransferError) and e.code == "insufficient_funds" for e in errors)
    assert balance(db, a) == 10_000
    assert balance(db, b) + balance(db, c) == 90_000
    assert_books_balance(db, a, b, c)


def test_concurrent_same_key_creates_one_transfer(Session, db, make_user):
    _, a = make_user(balance_kobo=100_000)
    _, b = make_user()
    k = key()

    def send(_):
        with Session() as s:
            return ledger.make_transfer(
                s,
                sender_account_id=a.id,
                recipient_account_number=b.account_number,
                amount_kobo=10_000,
                note="",
                idempotency_key=k,
            )

    results, errors = _run_concurrently(8, send)
    assert not errors
    assert len({r.transfer.reference for r in results}) == 1
    assert sum(r.created for r in results) == 1
    assert balance(db, a) == 90_000 and balance(db, b) == 10_000
