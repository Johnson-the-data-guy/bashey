"""Initial schema: users, accounts, transfers, fundings, ledger, receipts, email alerts, sessions.

Revision ID: 0001
Revises:
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("google_sub", sa.String(255), nullable=False, unique=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("avatar_url", sa.String(1000)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
    )
    op.create_table(
        "accounts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            unique=True,
        ),
        sa.Column("account_number", sa.String(10), nullable=False, unique=True),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.Column("balance_kobo", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("is_system", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.CheckConstraint("is_system OR balance_kobo >= 0", name="ck_accounts_non_negative"),
        sa.CheckConstraint("account_number ~ '^[0-9]{10}$'", name="ck_accounts_number_format"),
        sa.CheckConstraint("is_system OR user_id IS NOT NULL", name="ck_accounts_owner"),
    )
    op.create_table(
        "transfers",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("reference", sa.String(40), nullable=False, unique=True),
        sa.Column(
            "sender_account_id", UUID(as_uuid=True), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column(
            "recipient_account_id", UUID(as_uuid=True), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column("amount_kobo", sa.BigInteger, nullable=False),
        sa.Column("note", sa.String(100), nullable=False, server_default=""),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.UniqueConstraint(
            "sender_account_id", "idempotency_key", name="uq_transfers_idempotency"
        ),
        sa.CheckConstraint("amount_kobo > 0", name="ck_transfers_positive"),
        sa.CheckConstraint(
            "sender_account_id <> recipient_account_id", name="ck_transfers_not_self"
        ),
    )
    op.create_table(
        "fundings",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("reference", sa.String(100), nullable=False, unique=True),
        sa.Column("account_id", UUID(as_uuid=True), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger, nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("credited_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.CheckConstraint("amount_kobo > 0", name="ck_fundings_positive"),
        sa.CheckConstraint("status IN ('pending', 'success', 'failed')", name="ck_fundings_status"),
        sa.CheckConstraint("provider IN ('paystack', 'simulated')", name="ck_fundings_provider"),
    )
    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("account_id", UUID(as_uuid=True), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("direction", sa.String(6), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger, nullable=False),
        sa.Column(
            "counterparty_account_id",
            UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"),
            nullable=False,
        ),
        sa.Column("transfer_id", UUID(as_uuid=True), sa.ForeignKey("transfers.id")),
        sa.Column("funding_id", UUID(as_uuid=True), sa.ForeignKey("fundings.id")),
        sa.Column("note", sa.String(100), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.CheckConstraint("amount_kobo > 0", name="ck_ledger_positive"),
        sa.CheckConstraint("direction IN ('debit', 'credit')", name="ck_ledger_direction"),
        sa.CheckConstraint(
            "(transfer_id IS NOT NULL) <> (funding_id IS NOT NULL)", name="ck_ledger_one_source"
        ),
    )
    op.create_index("ix_ledger_account_created", "ledger_entries", ["account_id", "created_at"])
    op.create_index("ix_ledger_entries_transfer_id", "ledger_entries", ["transfer_id"])
    op.create_index("ix_ledger_entries_funding_id", "ledger_entries", ["funding_id"])
    op.create_table(
        "receipts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "transfer_id",
            UUID(as_uuid=True),
            sa.ForeignKey("transfers.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("body", JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
    )
    op.create_table(
        "email_alerts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("transfer_id", UUID(as_uuid=True), sa.ForeignKey("transfers.id"), nullable=False),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("to_email", sa.String(320), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("provider_message_id", sa.String(200)),
        sa.Column("last_error", sa.String(300)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.UniqueConstraint("transfer_id", "role", name="uq_email_alerts_transfer_role"),
        sa.CheckConstraint("role IN ('sender', 'recipient')", name="ck_email_alerts_role"),
        sa.CheckConstraint(
            "status IN ('pending', 'sending', 'retry', 'sent', 'logged', 'failed', 'unknown')",
            name="ck_email_alerts_status",
        ),
    )
    op.create_table(
        "sessions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("csrf_token", sa.String(64), nullable=False),
        sa.Column("data", JSONB, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"])
    op.create_index("ix_sessions_expires_at", "sessions", ["expires_at"])

    # The Paystack settlement account takes the debit side of every wallet funding, so the
    # ledger always balances to zero. It may go negative (it represents money held by Paystack).
    op.execute(
        "INSERT INTO accounts (id, user_id, account_number, display_name, balance_kobo, is_system) "
        "VALUES (gen_random_uuid(), NULL, '0000000000', 'Paystack settlement', 0, true)"
    )


def downgrade() -> None:
    for table in (
        "sessions",
        "email_alerts",
        "receipts",
        "ledger_entries",
        "fundings",
        "transfers",
        "accounts",
        "users",
    ):
        op.drop_table(table)
