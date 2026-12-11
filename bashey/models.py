"""Tables. All money is integer kobo (BIGINT). Never floats."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SYSTEM_SETTLEMENT_ACCOUNT = "0000000000"  # Paystack settlement; user numbers never start with 0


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


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        CheckConstraint("is_system OR balance_kobo >= 0", name="ck_accounts_non_negative"),
        CheckConstraint("account_number ~ '^[0-9]{10}$'", name="ck_accounts_number_format"),
        CheckConstraint("is_system OR user_id IS NOT NULL", name="ck_accounts_owner"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), unique=True
    )
    account_number: Mapped[str] = mapped_column(String(10), unique=True)
    display_name: Mapped[str] = mapped_column(String(200))
    balance_kobo: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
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
            "(transfer_id IS NOT NULL) <> (funding_id IS NOT NULL)", name="ck_ledger_one_source"
        ),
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
    note: Mapped[str] = mapped_column(String(100), default="", server_default="")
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


class LoginEvent(Base):
    """One row per successful sign-in. Its id is the event the sign-in alert is keyed on."""

    __tablename__ = "login_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    device: Mapped[str] = mapped_column(String(100))  # e.g. "Chrome on Windows"; never the raw UA
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


ALERT_KINDS = ("signin", "transfer", "deposit")


class EmailAlert(Base):
    """One row per (kind, event, recipient). The unique key makes alerts at-most-once.

    event_id is a login_events.id (signin), transfers.id (transfer) or fundings.id (deposit).
    """

    __tablename__ = "email_alerts"
    __table_args__ = (
        UniqueConstraint("kind", "event_id", "user_id", name="uq_email_alerts_event_user"),
        CheckConstraint("kind IN ('signin', 'transfer', 'deposit')", name="ck_email_alerts_kind"),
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
