"""Conversions against real Postgres: maths, rejections, idempotency, concurrency, books."""

import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import case, func, select

from bashey import fx, ledger
from bashey.fx import FxError
from bashey.ledger import TransferError
from bashey.models import CURRENCIES, Account, Conversion, LedgerEntry

from .conftest import needs_db

pytestmark = needs_db

# Exact rates per 1 NGN: ₦1,250 per $1, ₦2,000 per £1, ₦1,600 per €1.
RATES = {"USD": "0.0008", "GBP": "0.0005", "EUR": "0.000625"}


def key() -> str:
    return uuid.uuid4().hex


def store_rates(db, age=timedelta(0), rates=RATES) -> fx.Rates:
    return fx.store(db, dict(rates), None, fetched_at=datetime.now(UTC) - age)


def convert(db, user, frm, to, amount, rates, k=None):
    return ledger.convert(
        db,
        user_id=user.id,
        from_currency=frm,
        to_currency=to,
        amount_minor=amount,
        fx_rate_id=rates.id,
        idempotency_key=k or key(),
    )


def wallet(db, user, currency) -> int:
    db.expire_all()
    acc = db.scalar(select(Account).where(Account.user_id == user.id, Account.currency == currency))
    return acc.balance_kobo if acc else 0


def assert_books_balance_per_currency(db):
    """Per currency: credits == debits, balances sum to zero (house and settlement accounts
    included), every balance equals its ledger sum, and no ledger row is in a currency other
    than its account's."""
    for cur in CURRENCIES:
        signed = func.coalesce(
            func.sum(
                case(
                    (LedgerEntry.direction == "credit", LedgerEntry.amount_kobo),
                    else_=-LedgerEntry.amount_kobo,
                )
            ),
            0,
        )
        assert db.scalar(select(signed).where(LedgerEntry.currency == cur)) == 0, cur
        total = db.scalar(
            select(func.coalesce(func.sum(Account.balance_kobo), 0)).where(Account.currency == cur)
        )
        assert total == 0, cur
    for acc in db.scalars(select(Account)):
        assert acc.balance_kobo == ledger.ledger_sum(db, acc.id), acc.display_name
    mismatched = db.scalar(
        select(func.count())
        .select_from(LedgerEntry)
        .join(Account, Account.id == LedgerEntry.account_id)
        .where(LedgerEntry.currency != Account.currency)
    )
    assert mismatched == 0


def test_conversion_maths_and_ledger_rows(db, make_user):
    user, ngn = make_user(balance_kobo=10_000_000)  # ₦100,000
    r = store_rates(db)

    res = convert(db, user, "NGN", "USD", 1_250_000, r)  # ₦12,500 -> $10.00
    c = res.conversion
    assert res.created and c.reference.startswith("BSH-X-")
    assert (c.from_currency, c.to_currency, c.from_amount, c.to_amount) == (
        "NGN",
        "USD",
        1_250_000,
        1_000,
    )
    assert str(c.rate) == "0.000800000000"
    assert c.fx_rate_id == r.id and c.rate_fetched_at == r.fetched_at
    assert wallet(db, user, "NGN") == 8_750_000 and wallet(db, user, "USD") == 1_000

    legs = db.execute(
        select(LedgerEntry.direction, LedgerEntry.amount_kobo, LedgerEntry.currency)
        .where(LedgerEntry.conversion_id == c.id)
        .order_by(LedgerEntry.id)
    ).all()
    assert [tuple(x) for x in legs] == [
        ("debit", 1_250_000, "NGN"),
        ("credit", 1_250_000, "NGN"),
        ("debit", 1_000, "USD"),
        ("credit", 1_000, "USD"),
    ]

    # Back again, and across two foreign currencies.
    convert(db, user, "USD", "NGN", 500, r)  # $5 -> ₦6,250
    assert wallet(db, user, "USD") == 500 and wallet(db, user, "NGN") == 9_375_000
    convert(db, user, "USD", "GBP", 500, r)  # $5 = ₦6,250 = £3.125 -> £3.12 (down)
    assert wallet(db, user, "USD") == 0 and wallet(db, user, "GBP") == 312
    assert_books_balance_per_currency(db)


def test_converted_amount_rounds_down(db, make_user):
    user, _ = make_user(balance_kobo=100_000)
    r = store_rates(db)
    c = convert(db, user, "NGN", "USD", 3_749, r).conversion  # ₦37.49 = 2.9992 cents
    assert c.to_amount == 2
    assert wallet(db, user, "NGN") == 100_000 - 3_749 and wallet(db, user, "USD") == 2
    with pytest.raises(FxError) as exc:
        convert(db, user, "NGN", "USD", 1_249, r)  # 0.9992 cents -> 0: refused, not taken
    assert exc.value.code == "too_small"
    assert wallet(db, user, "NGN") == 100_000 - 3_749
    assert_books_balance_per_currency(db)


@pytest.mark.parametrize(
    "frm,to,amount,code",
    [
        ("NGN", "USD", 100_001, "insufficient_funds"),
        ("USD", "NGN", 100, "insufficient_funds"),  # no USD wallet at all
        ("NGN", "NGN", 100, "same_currency"),
        ("NGN", "USD", 0, "bad_amount"),
        ("NGN", "USD", -100, "bad_amount"),
    ],
)
def test_rejections_move_nothing(db, make_user, frm, to, amount, code):
    user, _ = make_user(balance_kobo=100_000)
    r = store_rates(db)
    with pytest.raises(FxError) as exc:
        convert(db, user, frm, to, amount, r)
    assert exc.value.code == code
    assert wallet(db, user, "NGN") == 100_000
    assert db.scalar(select(func.count()).select_from(Conversion)) == 0
    assert_books_balance_per_currency(db)


def test_stale_rate_blocks_conversion(db, make_user):
    user, _ = make_user(balance_kobo=100_000)
    r = store_rates(db, age=timedelta(hours=48, minutes=1))
    with pytest.raises(FxError) as exc:
        convert(db, user, "NGN", "USD", 50_000, r)
    assert exc.value.code == "rate_stale"
    assert wallet(db, user, "NGN") == 100_000 and wallet(db, user, "USD") == 0
    assert db.scalar(select(func.count()).select_from(Conversion)) == 0


def test_missing_or_superseded_rate_blocks_conversion(db, make_user):
    user, _ = make_user(balance_kobo=100_000)
    with pytest.raises(FxError) as exc:
        ledger.convert(
            db,
            user_id=user.id,
            from_currency="NGN",
            to_currency="USD",
            amount_minor=50_000,
            fx_rate_id=999_999,
            idempotency_key=key(),
        )
    assert exc.value.code == "rate_missing"
    old = store_rates(db, age=timedelta(hours=1))
    store_rates(db)  # a newer rate arrived after the user saw `old`
    with pytest.raises(FxError) as exc:
        convert(db, user, "NGN", "USD", 50_000, old)
    assert exc.value.code == "rate_changed"
    assert wallet(db, user, "NGN") == 100_000


def test_idempotent_conversion(db, make_user):
    user, _ = make_user(balance_kobo=100_000)
    r = store_rates(db)
    k = key()
    first = convert(db, user, "NGN", "USD", 12_500, r, k)
    second = convert(db, user, "NGN", "USD", 12_500, r, k)
    assert first.created and not second.created
    assert first.conversion.id == second.conversion.id
    assert wallet(db, user, "NGN") == 87_500 and wallet(db, user, "USD") == 10
    assert db.scalar(select(func.count()).select_from(Conversion)) == 1


def _run_concurrently(n, fn):
    results, errors = [], []
    barrier = threading.Barrier(n)

    def run(i):
        barrier.wait()
        try:
            results.append(fn(i))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results, errors


def test_concurrent_conversions_cannot_overspend(Session, db, make_user):
    user, _ = make_user(balance_kobo=100_000)  # ₦1,000
    r = store_rates(db)

    def go(i):
        with Session() as s:  # own connection per thread, like separate app copies
            return convert(s, user, "NGN", "USD" if i % 2 else "EUR", 30_000, r)

    results, errors = _run_concurrently(10, go)
    assert len(results) == 3, errors  # 3 x ₦300 fits in ₦1,000; a 4th would overdraw
    assert len(errors) == 7
    assert all(isinstance(e, FxError) and e.code == "insufficient_funds" for e in errors)
    assert wallet(db, user, "NGN") == 10_000
    assert_books_balance_per_currency(db)


def test_concurrent_same_key_creates_one_conversion(Session, db, make_user):
    user, _ = make_user(balance_kobo=100_000)
    r = store_rates(db)
    k = key()

    def go(_):
        with Session() as s:
            return convert(s, user, "NGN", "GBP", 20_000, r, k)

    results, errors = _run_concurrently(8, go)
    assert not errors
    assert len({x.conversion.reference for x in results}) == 1
    assert sum(x.created for x in results) == 1
    assert wallet(db, user, "NGN") == 80_000 and wallet(db, user, "GBP") == 10
    assert_books_balance_per_currency(db)


def test_books_balance_with_transfers_fundings_and_conversions(db, make_user):
    a, a_ngn = make_user(balance_kobo=500_000)
    b, _ = make_user(balance_kobo=200_000)
    r = store_rates(db)
    convert(db, a, "NGN", "USD", 125_000, r)
    convert(db, b, "NGN", "EUR", 160_000, r)
    convert(db, a, "USD", "EUR", 50, r)
    ledger.make_transfer(
        db,
        sender_account_id=a_ngn.id,
        recipient_account_number=ledger.account_for_user(db, b.id).account_number,
        amount_kobo=10_000,
        note="rent",
        idempotency_key=key(),
    )
    convert(db, b, "EUR", "NGN", 30, r)
    assert_books_balance_per_currency(db)


def test_transfers_stay_ngn_only(db, make_user):
    a, a_ngn = make_user(balance_kobo=100_000)
    b, _ = make_user(balance_kobo=100_000)
    convert(db, b, "NGN", "USD", 12_500, store_rates(db))
    usd = db.scalar(select(Account).where(Account.user_id == b.id, Account.currency == "USD"))
    # A foreign wallet is never found by number, so it can't receive a transfer.
    assert ledger.find_account_by_number(db, usd.account_number) is None
    with pytest.raises(TransferError) as exc:
        ledger.make_transfer(
            db,
            sender_account_id=a_ngn.id,
            recipient_account_number=usd.account_number,
            amount_kobo=1_000,
            note="",
            idempotency_key=key(),
        )
    assert exc.value.code == "unknown_account"
    assert ledger.account_for_user(db, b.id).currency == "NGN"
    assert set(ledger.wallets_for_user(db, b.id)) == {"NGN", "USD"}
