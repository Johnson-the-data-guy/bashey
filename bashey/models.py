"""Tables. All money is integer minor units (BIGINT): kobo, cents, pence. Never floats.

Columns named *_kobo predate FX wallets and keep their names (expand-only migrations): they hold
minor units of the row's `currency`, which is NGN for every row written before FX existed.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SYSTEM_SETTLEMENT_ACCOUNT = "0000000000"  # Paystack settlement; user numbers never start with 0
CURRENCIES = ("NGN", "USD", "GBP", "EUR")
FOREIGN_CURRENCIES = ("USD", "GBP", "EUR")
# FX house accounts (system): the other side of every conversion leg, one per currency.
FX_HOUSE_ACCOUNTS = {
    "NGN": "0000000566",
    "USD": "0000000840",
    "GBP": "0000000826",
    "EUR": "0000000978",
}
_CURRENCY_CHECK = "currency IN ('NGN', 'USD', 'GBP', 'EUR')"


class Base(DeclarativeBase):
    pass


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    google_sub: Mapped[str] = mapped_column(String(255), unique=True)
    email: Mapped[str] = mapped_column(String(320))
    name: Mapped[str] = mapped_column(String(200))
    avatar_url: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Transaction PIN (bashey/pin.py). pin_hash NULL means "PIN not set". Never the PIN itself.
    pin_hash: Mapped[str | None] = mapped_column(String(200))
    pin_set_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pin_failed_attempts: Mapped[int | None] = mapped_column(Integer, server_default="0")
    pin_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PinEvent(Base):
    """One row per PIN set, change or reset; the PIN alert email is keyed on its id."""

    __tablename__ = "pin_events"
    __table_args__ = (
        CheckConstraint("kind IN ('set', 'changed', 'reset')", name="ck_pin_events_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        CheckConstraint("is_system OR balance_kobo >= 0", name="ck_accounts_non_negative"),
        CheckConstraint("account_number ~ '^[0-9]{10}$'", name="ck_accounts_number_format"),
        CheckConstraint("is_system OR user_id IS NOT NULL", name="ck_accounts_owner"),
        CheckConstraint(_CURRENCY_CHECK, name="ck_accounts_currency"),
        UniqueConstraint("user_id", "currency", name="uq_accounts_user_currency"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT")
    )
    account_number: Mapped[str] = mapped_column(String(10), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    balance_kobo: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    currency: Mapped[str] = mapped_column(String(3), default="NGN", server_default="NGN")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Transfer(Base):
    __tablename__ = "transfers"
    __table_args__ = (
        UniqueConstraint("sender_account_id", "idempotency_key", name="uq_transfers_idempotency"),
        CheckConstraint("amount_kobo > 0", name="ck_transfers_positive"),
        CheckConstraint("sender_account_id <> recipient_account_id", name="ck_transfers_not_self"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    reference: Mapped[str] = mapped_column(String(40), unique=True)
    sender_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id")
    )
    recipient_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id")
    )
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    note: Mapped[str] = mapped_column(String(100), default="", server_default="")
    idempotency_key: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Funding(Base):
    __tablename__ = "fundings"
    __table_args__ = (
        CheckConstraint("amount_kobo > 0", name="ck_fundings_positive"),
        CheckConstraint("status IN ('pending', 'success', 'failed')", name="ck_fundings_status"),
        CheckConstraint("provider IN ('paystack', 'simulated')", name="ck_fundings_provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    reference: Mapped[str] = mapped_column(String(100), unique=True)
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id"))
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    provider: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    credited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LedgerEntry(Base):
    """Double-entry ledger. Every money movement writes one debit and one credit row."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint("amount_kobo > 0", name="ck_ledger_positive"),
        CheckConstraint("direction IN ('debit', 'credit')", name="ck_ledger_direction"),
        CheckConstraint(
            "num_nonnulls(transfer_id, funding_id, conversion_id) = 1",
            name="ck_ledger_one_source_v2",
        ),
        CheckConstraint(_CURRENCY_CHECK, name="ck_ledger_currency"),
        Index("ix_ledger_account_created", "account_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id"))
    direction: Mapped[str] = mapped_column(String(6))
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    counterparty_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id")
    )
    transfer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transfers.id"), index=True
    )
    funding_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("fundings.id"), index=True
    )
    conversion_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversions.id"), index=True
    )
    currency: Mapped[str] = mapped_column(String(3), default="NGN", server_default="NGN")
    note: Mapped[str] = mapped_column(String(100), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FxRate(Base):
    """One row per successful rate fetch. `rates` maps currency -> units per 1 NGN, as decimal
    strings (never floats)."""

    __tablename__ = "fx_rates"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    base: Mapped[str] = mapped_column(String(3))
    rates: Mapped[dict] = mapped_column(JSONB)
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class Conversion(Base):
    __tablename__ = "conversions"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_conversions_idempotency"),
        CheckConstraint("from_amount > 0 AND to_amount > 0", name="ck_conversions_positive"),
        CheckConstraint("from_currency <> to_currency", name="ck_conversions_two_currencies"),
        CheckConstraint(
            "from_currency IN ('NGN', 'USD', 'GBP', 'EUR') "
            "AND to_currency IN ('NGN', 'USD', 'GBP', 'EUR')",
            name="ck_conversions_currency",
        ),
        CheckConstraint("rate > 0", name="ck_conversions_rate"),
        Index("ix_conversions_user_created", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    reference: Mapped[str] = mapped_column(String(40), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    from_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id")
    )
    to_account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id"))
    from_currency: Mapped[str] = mapped_column(String(3))
    to_currency: Mapped[str] = mapped_column(String(3))
    from_amount: Mapped[int] = mapped_column(BigInteger)  # minor units of from_currency
    to_amount: Mapped[int] = mapped_column(BigInteger)  # minor units of to_currency
    rate: Mapped[Decimal] = mapped_column(Numeric(28, 12))  # to-units per 1 from-unit
    fx_rate_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("fx_rates.id"))
    rate_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WebSession(Base):
    """Server-side session. `id` is an HMAC of the cookie token, never the token itself."""

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    csrf_token: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # Last recorded activity, for the idle timeout. Written at most once a minute; NULL on
    # sessions from before migration 0005 until their next request.
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginEvent(Base):
    """One row per successful sign-in. Its id is the event the sign-in alert is keyed on."""

    __tablename__ = "login_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    device: Mapped[str] = mapped_column(String(100))  # e.g. "Chrome on Windows"; never the raw UA
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


ALERT_KINDS = ("signin", "transfer", "deposit", "pin")


class EmailAlert(Base):
    """One row per (kind, event, recipient). The unique key makes alerts at-most-once.

    event_id is a login_events.id (signin), transfers.id (transfer), fundings.id (deposit) or
    pin_events.id (pin).
    """

    __tablename__ = "email_alerts"
    __table_args__ = (
        UniqueConstraint("kind", "event_id", "user_id", name="uq_email_alerts_event_user"),
        CheckConstraint(
            "kind IN ('signin', 'transfer', 'deposit', 'pin')", name="ck_email_alerts_kind_v2"
        ),
        CheckConstraint(
            "status IN ('pending', 'sending', 'retry', 'sent', 'logged', 'failed', 'unknown')",
            name="ck_email_alerts_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    kind: Mapped[str] = mapped_column(String(10))
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    to_email: Mapped[str] = mapped_column(String(320))
    status: Mapped[str] = mapped_column(String(10), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    provider_message_id: Mapped[str | None] = mapped_column(String(200))
    last_error: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
