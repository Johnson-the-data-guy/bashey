"""Money movement. Every function here owns its transaction: it commits on success and rolls
back on any error, so callers must not hold uncommitted writes when calling in.

Rules:
- integer kobo only;
- one transaction writes the debit row, the credit row and both balance updates;
- account rows are locked with SELECT ... FOR UPDATE in a fixed (id) order, so concurrent
  transfers serialise per account and can't deadlock;
- transfers are idempotent per (sender, idempotency_key); fundings per reference.
"""

from __future__ import annotations

import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import (
    BigInteger,
    String,
    and_,
    case,
    cast,
    func,
    literal,
    null,
    select,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from . import fx
from .models import (
    FX_HOUSE_ACCOUNTS,
    SYSTEM_SETTLEMENT_ACCOUNT,
    Account,
    Conversion,
    Funding,
    LedgerEntry,
    Transfer,
    User,
)
from .money import AmountError, validate_kobo, validate_minor

log = logging.getLogger("bashey.ledger")
LAGOS = ZoneInfo("Africa/Lagos")
ACCOUNT_NUMBER_RE = re.compile(r"^\d{10}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
NOTE_MAX = 100


class TransferError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class TransferResult:
    transfer: Transfer
    created: bool  # False when an earlier request with the same idempotency key already ran


# --------------------------------------------------------------------------- helpers


def new_reference(kind: str) -> str:
    """BSH-T-20261211-3F9A1C7D2B0E (kind T=transfer, F=funding, X=conversion)."""
    day = datetime.now(LAGOS).strftime("%Y%m%d")
    return f"BSH-{kind}-{day}-{secrets.token_hex(6).upper()}"


def new_account_number() -> str:
    # First digit 1-9: user numbers never collide with the reserved system number 0000000000.
    return str(secrets.randbelow(9) + 1) + "".join(str(secrets.randbelow(10)) for _ in range(9))


def clean_note(raw: str | None) -> str:
    text = "".join(ch for ch in (raw or "") if ch.isprintable()).strip()
    if len(text) > NOTE_MAX:
        raise TransferError("note_too_long", f"Keep the note under {NOTE_MAX} characters")
    return text


def _lock_accounts(db: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, Account]:
    rows = db.scalars(
        select(Account)
        .where(Account.id.in_(ids))
        .order_by(Account.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    return {a.id: a for a in rows}


def _find_transfer(db: Session, sender_id: uuid.UUID, key: str) -> Transfer | None:
    return db.scalar(
        select(Transfer).where(
            Transfer.sender_account_id == sender_id, Transfer.idempotency_key == key
        )
    )


# --------------------------------------------------------------------------- accounts


def get_or_create_user(
    db: Session, *, google_sub: str, email: str, name: str, avatar_url: str | None
) -> User:
    """Upsert the Google user; create their account (random 10-digit number) on first login."""
    try:
        user = db.scalar(select(User).where(User.google_sub == google_sub))
        if user is None:
            user = User(google_sub=google_sub, email=email, name=name, avatar_url=avatar_url)
            db.add(user)
            db.flush()
            for _ in range(10):
                number = new_account_number()
                if db.scalar(select(Account.id).where(Account.account_number == number)) is None:
                    break
            else:  # pragma: no cover - 1 in 10^9 odds, ten times over
                raise RuntimeError("could not allocate an account number")
            db.add(Account(user_id=user.id, account_number=number, display_name=name))
        else:
            user.email, user.name, user.avatar_url = email, name, avatar_url
            db.execute(
                Account.__table__.update()
                .where(Account.user_id == user.id)
                .values(display_name=name)
            )
        db.commit()
        return user
    except IntegrityError:
        # Two first-logins raced (double click). The other one won; use its row.
        db.rollback()
        user = db.scalar(select(User).where(User.google_sub == google_sub))
        if user is None:
            raise
        return user
    except Exception:
        db.rollback()
        raise


def account_for_user(db: Session, user_id: uuid.UUID) -> Account | None:
    """The user's NGN account: the one with the account number, used by transfers and funding."""
    return db.scalar(select(Account).where(Account.user_id == user_id, Account.currency == "NGN"))


def find_account_by_number(db: Session, number: str) -> Account | None:
    """A user's NGN account by number. Foreign wallets are never reachable by number."""
    if not ACCOUNT_NUMBER_RE.match(number or ""):
        return None
    return db.scalar(
        select(Account).where(
            Account.account_number == number,
            Account.is_system.is_(False),
            Account.currency == "NGN",
        )
    )


def settlement_account(db: Session) -> Account:
    acc = db.scalar(select(Account).where(Account.account_number == SYSTEM_SETTLEMENT_ACCOUNT))
    if acc is None:
        raise RuntimeError("settlement account missing: run `alembic upgrade head`")
    return acc


# --------------------------------------------------------------------------- transfers


def make_transfer(
    db: Session,
    *,
    sender_account_id: uuid.UUID,
    recipient_account_number: str,
    amount_kobo: int,
    note: str,
    idempotency_key: str,
) -> TransferResult:
    if not IDEMPOTENCY_KEY_RE.match(idempotency_key or ""):
        raise TransferError("bad_key", "This form has expired. Please start the transfer again.")
    try:
        amount_kobo = validate_kobo(amount_kobo)
    except ValueError as exc:
        raise TransferError("bad_amount", str(exc)) from exc
    note = clean_note(note)

    try:
        existing = _find_transfer(db, sender_account_id, idempotency_key)
        if existing is not None:
            db.commit()
            return TransferResult(existing, created=False)

        recipient = find_account_by_number(db, recipient_account_number)
        if recipient is None:
            raise TransferError("unknown_account", "No Bashey account has that number")
        if recipient.id == sender_account_id:
            raise TransferError("self_transfer", "You can't send money to yourself")

        locked = _lock_accounts(db, [sender_account_id, recipient.id])
        sender, recipient = locked[sender_account_id], locked[recipient.id]
        if sender.currency != "NGN" or recipient.currency != "NGN":  # transfers are NGN only
            raise TransferError("unknown_account", "Transfers are in naira only")

        # Re-check under the lock: a concurrent request with the same key may have just committed.
        existing = _find_transfer(db, sender_account_id, idempotency_key)
        if existing is not None:
            db.commit()
            return TransferResult(existing, created=False)

        if sender.balance_kobo < amount_kobo:
            raise TransferError("insufficient_funds", "Insufficient balance for this transfer")

        transfer = Transfer(
            reference=new_reference("T"),
            sender_account_id=sender.id,
            recipient_account_id=recipient.id,
            amount_kobo=amount_kobo,
            note=note,
            idempotency_key=idempotency_key,
        )
        db.add(transfer)
        db.flush()
        sender.balance_kobo -= amount_kobo
        recipient.balance_kobo += amount_kobo
        db.add_all(
            [
                LedgerEntry(
                    account_id=sender.id,
                    direction="debit",
                    amount_kobo=amount_kobo,
                    counterparty_account_id=recipient.id,
                    transfer_id=transfer.id,
                    note=note,
                ),
                LedgerEntry(
                    account_id=recipient.id,
                    direction="credit",
                    amount_kobo=amount_kobo,
                    counterparty_account_id=sender.id,
                    transfer_id=transfer.id,
                    note=note,
                ),
            ]
        )
        db.commit()
        return TransferResult(transfer, created=True)
    except IntegrityError:
        # Unique (sender, key) fired: a twin request beat us to it. Return its result.
        db.rollback()
        existing = _find_transfer(db, sender_account_id, idempotency_key)
        db.commit()
        if existing is None:
            raise
        return TransferResult(existing, created=False)
    except Exception:
        db.rollback()
        raise


# --------------------------------------------------------------------------- conversions


@dataclass
class ConversionResult:
    conversion: Conversion
    created: bool  # False when an earlier request with the same idempotency key already ran


def _find_conversion(db: Session, user_id: uuid.UUID, key: str) -> Conversion | None:
    return db.scalar(
        select(Conversion).where(Conversion.user_id == user_id, Conversion.idempotency_key == key)
    )


def wallets_for_user(db: Session, user_id: uuid.UUID) -> dict[str, Account]:
    """Every wallet the user holds, by currency (NGN always; others once converted into)."""
    rows = db.scalars(select(Account).where(Account.user_id == user_id)).all()
    return {a.currency: a for a in rows}


def _wallet_id(db: Session, user_id: uuid.UUID, currency: str, display_name: str) -> uuid.UUID:
    """The user's wallet in `currency`, created on first use. Safe under concurrency: a racing
    insert is a no-op (ON CONFLICT on (user_id, currency)) and both read the same row."""
    found = db.scalar(
        select(Account.id).where(Account.user_id == user_id, Account.currency == currency)
    )
    if found is not None:
        return found
    for _ in range(10):  # internal number only: foreign wallets are never found by number
        number = new_account_number()
        if db.scalar(select(Account.id).where(Account.account_number == number)) is None:
            break
    else:  # pragma: no cover - 1 in 10^9 odds, ten times over
        raise RuntimeError("could not allocate an account number")
    db.execute(
        pg_insert(Account)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            account_number=number,
            display_name=display_name,
            currency=currency,
        )
        .on_conflict_do_nothing(constraint="uq_accounts_user_currency")
    )
    return db.scalar(
        select(Account.id).where(Account.user_id == user_id, Account.currency == currency)
    )


def _fx_houses(db: Session, *currencies: str) -> dict[str, uuid.UUID]:
    numbers = {FX_HOUSE_ACCOUNTS[c]: c for c in currencies}
    rows = db.execute(
        select(Account.id, Account.account_number).where(
            Account.account_number.in_(numbers), Account.is_system.is_(True)
        )
    ).all()
    found = {numbers[r.account_number]: r.id for r in rows}
    if len(found) != len(numbers):
        raise RuntimeError("FX house accounts missing: run `alembic upgrade head`")
    return found


def convert(
    db: Session,
    *,
    user_id: uuid.UUID,
    from_currency: str,
    to_currency: str,
    amount_minor: int,
    fx_rate_id: int,
    idempotency_key: str,
    now: datetime | None = None,
) -> ConversionResult:
    """Convert between two of the user's wallets in one transaction, at the pinned rate.

    Four ledger rows, through the FX house accounts, so each currency balances on its own:
    user source wallet debit / FX house (source currency) credit, FX house (target currency)
    debit / user target wallet credit. The target wallet is created on first use.

    `fx_rate_id` is the rate the user was shown. It must still be the newest stored rate and
    not stale, or FxError("rate_changed" / "rate_stale") is raised and nothing moves.
    Raises fx.FxError for every rejection. Idempotent per (user, idempotency_key).
    """
    if not IDEMPOTENCY_KEY_RE.match(idempotency_key or ""):
        raise fx.FxError("bad_key", "This form has expired. Please start the conversion again.")
    if from_currency == to_currency:
        raise fx.FxError("same_currency", "Choose two different currencies")
    try:
        amount_minor = validate_minor(amount_minor, from_currency)
    except AmountError as exc:
        raise fx.FxError("bad_amount", str(exc)) from exc

    try:
        existing = _find_conversion(db, user_id, idempotency_key)
        if existing is not None:
            db.commit()
            return ConversionResult(existing, created=False)

        rates = fx.by_id(db, fx_rate_id)
        newest = fx.latest(db)
        if rates is not None and newest is not None and newest.id != rates.id:
            raise fx.FxError(
                "rate_changed", "The exchange rate has just updated. Check the new amount."
            )
        quote = fx.quote(rates, from_currency, to_currency, amount_minor, now=now)

        ngn = account_for_user(db, user_id)
        if ngn is None:
            raise fx.FxError("no_account", "We couldn't find your account")
        source_id = db.scalar(
            select(Account.id).where(Account.user_id == user_id, Account.currency == from_currency)
        )
        if source_id is None:
            raise fx.FxError("insufficient_funds", "Insufficient balance for this conversion")
        target_id = _wallet_id(db, user_id, to_currency, ngn.display_name)
        houses = _fx_houses(db, from_currency, to_currency)

        locked = _lock_accounts(
            db, [source_id, target_id, houses[from_currency], houses[to_currency]]
        )
        source, target = locked[source_id], locked[target_id]
        house_from, house_to = locked[houses[from_currency]], locked[houses[to_currency]]

        # Re-check under the lock: a concurrent request with the same key may have committed.
        existing = _find_conversion(db, user_id, idempotency_key)
        if existing is not None:
            db.commit()
            return ConversionResult(existing, created=False)

        if source.balance_kobo < quote.from_amount:
            raise fx.FxError("insufficient_funds", "Insufficient balance for this conversion")

        conversion = Conversion(
            reference=new_reference("X"),
            user_id=user_id,
            from_account_id=source.id,
            to_account_id=target.id,
            from_currency=from_currency,
            to_currency=to_currency,
            from_amount=quote.from_amount,
            to_amount=quote.to_amount,
            rate=quote.rate,
            fx_rate_id=quote.rates_id,
            rate_fetched_at=quote.rate_fetched_at,
            idempotency_key=idempotency_key,
        )
        db.add(conversion)
        db.flush()
        source.balance_kobo -= quote.from_amount
        house_from.balance_kobo += quote.from_amount
        house_to.balance_kobo -= quote.to_amount
        target.balance_kobo += quote.to_amount
        note = f"{from_currency} to {to_currency}"

        def leg(account, direction, amount, counterparty, currency):
            return LedgerEntry(
                account_id=account.id,
                direction=direction,
                amount_kobo=amount,
                counterparty_account_id=counterparty.id,
                conversion_id=conversion.id,
                currency=currency,
                note=note,
            )

        db.add_all(
            [
                leg(source, "debit", quote.from_amount, house_from, from_currency),
                leg(house_from, "credit", quote.from_amount, source, from_currency),
                leg(house_to, "debit", quote.to_amount, target, to_currency),
                leg(target, "credit", quote.to_amount, house_to, to_currency),
            ]
        )
        db.commit()
        return ConversionResult(conversion, created=True)
    except IntegrityError:
        # Unique (user, key) fired: a twin request beat us to it. Return its result.
        db.rollback()
        existing = _find_conversion(db, user_id, idempotency_key)
        db.commit()
        if existing is None:
            raise
        return ConversionResult(existing, created=False)
    except Exception:
        db.rollback()
        raise


# --------------------------------------------------------------------------- funding


def create_funding(
    db: Session, *, account_id: uuid.UUID, amount_kobo: int, provider: str
) -> Funding:
    funding = Funding(
        reference=new_reference("F"),
        account_id=account_id,
        amount_kobo=validate_kobo(amount_kobo),
        provider=provider,
        status="pending",
    )
    db.add(funding)
    db.commit()
    return funding


def credit_funding(db: Session, *, reference: str, amount_kobo: int, currency: str = "NGN") -> str:
    """Credit a pending funding exactly once. Returns credited|duplicate|unknown|mismatch|ignored.

    Called by the Paystack webhook (after signature check) and by the simulate button.
    The funding row is locked, so the same reference arriving twice at once credits once.
    """
    try:
        funding = db.scalar(
            select(Funding)
            .where(Funding.reference == reference)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if funding is None:
            db.commit()
            return "unknown"
        if funding.status == "success":
            db.commit()
            return "duplicate"
        if funding.status != "pending":
            if funding.status == "failed":
                # Never credit a funding we already marked failed. If Paystack did take the
                # money, this log line is what support reconciles from.
                log.warning(
                    "charge for failed funding ignored",
                    extra={"reference": reference, "amount_kobo": amount_kobo},
                )
            db.commit()
            return "ignored"
        if amount_kobo != funding.amount_kobo or currency != "NGN":
            funding.status = "failed"
            db.commit()
            return "mismatch"

        settlement = settlement_account(db)
        locked = _lock_accounts(db, [settlement.id, funding.account_id])
        settlement, account = locked[settlement.id], locked[funding.account_id]
        settlement.balance_kobo -= funding.amount_kobo
        account.balance_kobo += funding.amount_kobo
        db.add_all(
            [
                LedgerEntry(
                    account_id=settlement.id,
                    direction="debit",
                    amount_kobo=funding.amount_kobo,
                    counterparty_account_id=account.id,
                    funding_id=funding.id,
                    note="Wallet funding",
                ),
                LedgerEntry(
                    account_id=account.id,
                    direction="credit",
                    amount_kobo=funding.amount_kobo,
                    counterparty_account_id=settlement.id,
                    funding_id=funding.id,
                    note="Wallet funding",
                ),
            ]
        )
        funding.status = "success"
        funding.credited_at = datetime.now(UTC)
        db.commit()
        return "credited"
    except Exception:
        db.rollback()
        raise


# Paystack verify statuses after which the payment can no longer succeed.
FAILED_PROVIDER_STATUSES = frozenset({"failed", "abandoned"})
STALE_FUNDING_AFTER = timedelta(hours=1)


def fail_funding(db: Session, *, reference: str) -> bool:
    """Mark a pending funding failed. Never moves money. True if this call changed it.

    The status check is in the UPDATE itself, so it can't race credit_funding: whichever
    commits first wins and the other sees a non-pending row.
    """
    try:
        result = db.execute(
            update(Funding)
            .where(Funding.reference == reference, Funding.status == "pending")
            .values(status="failed")
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return result.rowcount == 1
    except Exception:
        db.rollback()
        raise


def fail_stale_fundings(
    db: Session, *, older_than: timedelta = STALE_FUNDING_AFTER, now: datetime | None = None
) -> list[str]:
    """Mark fundings still pending after `older_than` as failed. Returns their references.

    Run periodically by the worker (bashey/worker.py). Never moves money.
    """
    cutoff = (now or datetime.now(UTC)) - older_than
    try:
        refs = list(
            db.scalars(
                update(Funding)
                .where(Funding.status == "pending", Funding.created_at < cutoff)
                .values(status="failed")
                .returning(Funding.reference)
                .execution_options(synchronize_session=False)
            )
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    if refs:
        log.info("stale fundings marked failed", extra={"count": len(refs)})
    return refs


# --------------------------------------------------------------------------- read models


@dataclass
class ActivityRow:
    direction: str
    amount_kobo: int  # minor units of `currency`
    counterparty: str
    counterparty_account: str  # full number; templates only ever show it masked
    note: str
    reference: str
    kind: str  # transfer | funding | conversion
    created_at: datetime
    simulated: bool = False
    currency: str = "NGN"
    # Conversions only: what the user received
    to_amount: int | None = None
    to_currency: str = ""


ACTIVITY_FILTERS = ("all", "transfers", "deposits", "conversions")


def activity(
    db: Session, account_id: uuid.UUID, *, limit: int = 50, offset: int = 0, kind: str = "all"
) -> list[ActivityRow]:
    """Newest first: the NGN account's transfers and deposits, plus one row per conversion by
    the account's owner (any pair of currencies, showing both amounts). The ledger legs of a
    conversion are not listed separately."""
    cp = aliased(Account)
    ledger_rows = (
        select(
            literal("ledger").label("src"),
            LedgerEntry.direction.label("direction"),
            LedgerEntry.amount_kobo.label("amount"),
            LedgerEntry.currency.label("currency"),
            LedgerEntry.note.label("note"),
            LedgerEntry.created_at.label("created_at"),
            (LedgerEntry.funding_id.is_not(None)).label("is_funding"),
            cp.display_name.label("cp_name"),
            cp.account_number.label("cp_number"),
            Funding.provider.label("provider"),
            func.coalesce(Transfer.reference, Funding.reference).label("reference"),
            cast(null(), BigInteger).label("to_amount"),
            cast(null(), String).label("to_currency"),
        )
        .join(cp, cp.id == LedgerEntry.counterparty_account_id)
        .outerjoin(Transfer, Transfer.id == LedgerEntry.transfer_id)
        .outerjoin(Funding, Funding.id == LedgerEntry.funding_id)
        .where(LedgerEntry.account_id == account_id, LedgerEntry.conversion_id.is_(None))
    )
    if kind == "transfers":
        ledger_rows = ledger_rows.where(LedgerEntry.transfer_id.is_not(None))
    elif kind == "deposits":
        ledger_rows = ledger_rows.where(LedgerEntry.funding_id.is_not(None))
    owner = select(Account.user_id).where(Account.id == account_id).scalar_subquery()
    conversion_rows = select(
        literal("conversion").label("src"),
        literal("debit").label("direction"),
        Conversion.from_amount.label("amount"),
        Conversion.from_currency.label("currency"),
        literal("").label("note"),
        Conversion.created_at.label("created_at"),
        literal(False).label("is_funding"),
        literal("").label("cp_name"),
        literal("").label("cp_number"),
        cast(null(), String).label("provider"),
        Conversion.reference.label("reference"),
        Conversion.to_amount.label("to_amount"),
        Conversion.to_currency.label("to_currency"),
    ).where(Conversion.user_id == owner)

    if kind in ("transfers", "deposits"):
        parts = [ledger_rows]
    elif kind == "conversions":
        parts = [conversion_rows]
    else:
        parts = [ledger_rows, conversion_rows]
    rows = union_all(*parts).subquery() if len(parts) > 1 else parts[0].subquery()
    stmt = (
        select(rows)
        .order_by(rows.c.created_at.desc(), rows.c.reference.desc())
        .limit(limit)
        .offset(offset)
    )
    out = []
    for r in db.execute(stmt):
        if r.src == "conversion":
            out.append(
                ActivityRow(
                    direction="debit",
                    amount_kobo=r.amount,
                    counterparty=f"{r.currency} to {r.to_currency}",
                    counterparty_account="",
                    note="",
                    reference=r.reference,
                    kind="conversion",
                    created_at=r.created_at,
                    currency=r.currency,
                    to_amount=r.to_amount,
                    to_currency=r.to_currency,
                )
            )
            continue
        out.append(
            ActivityRow(
                direction=r.direction,
                amount_kobo=r.amount,
                counterparty="Wallet funding" if r.is_funding else r.cp_name,
                counterparty_account="" if r.is_funding else r.cp_number,
                note="" if r.is_funding else r.note,
                reference=r.reference,
                kind="funding" if r.is_funding else "transfer",
                created_at=r.created_at,
                simulated=r.provider == "simulated",
                currency=r.currency,
            )
        )
    return out


def month_totals(db: Session, account_id: uuid.UUID) -> tuple[int, int]:
    """(money_in, money_out) in kobo for the current calendar month, Lagos time. Conversions
    are left out: moving money between your own wallets is neither."""
    now = datetime.now(LAGOS)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    row = db.execute(
        select(
            func.coalesce(
                func.sum(
                    case((LedgerEntry.direction == "credit", LedgerEntry.amount_kobo), else_=0)
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case((LedgerEntry.direction == "debit", LedgerEntry.amount_kobo), else_=0)
                ),
                0,
            ),
        ).where(
            and_(
                LedgerEntry.account_id == account_id,
                LedgerEntry.conversion_id.is_(None),  # moving ₦ into $ isn't spending
                LedgerEntry.created_at >= start,
                LedgerEntry.created_at < end,
            )
        )
    ).one()
    return int(row[0]), int(row[1])


def setup_progress(db: Session, account_id: uuid.UUID) -> dict[str, bool]:
    funded = (
        db.scalar(
            select(func.count())
            .select_from(Funding)
            .where(Funding.account_id == account_id, Funding.status == "success")
        )
        or 0
    )
    sent = (
        db.scalar(
            select(func.count())
            .select_from(Transfer)
            .where(Transfer.sender_account_id == account_id)
        )
        or 0
    )
    return {"created": True, "funded": funded > 0, "sent": sent > 0}


def ledger_sum(db: Session, account_id: uuid.UUID) -> int:
    """Balance recomputed from the ledger alone. Tests assert it equals accounts.balance_kobo."""
    return int(
        db.scalar(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (LedgerEntry.direction == "credit", LedgerEntry.amount_kobo),
                            else_=-LedgerEntry.amount_kobo,
                        )
                    ),
                    0,
                )
            ).where(LedgerEntry.account_id == account_id)
        )
    )
