"""Receipts on demand + three alert types.

- Drop `receipts`: receipts (page and PDF) are now built from the ledger on each request.
- Add `login_events`: one row per sign-in; the sign-in alert is keyed on its id.
- Rework `email_alerts` from (transfer_id, role) to (kind, event_id, user_id) so sign-in,
  transfer and deposit alerts share one at-most-once table.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
STATUS_CHECK = "status IN ('pending', 'sending', 'retry', 'sent', 'logged', 'failed', 'unknown')"


def upgrade() -> None:
    op.drop_table("receipts")
    op.drop_table("email_alerts")  # demo data only; old rows can't map to the new key

    op.create_table(
        "login_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("device", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
    )
    op.create_index("ix_login_events_user_id", "login_events", ["user_id"])

    op.create_table(
        "email_alerts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("event_id", UUID(as_uuid=True), nullable=False),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("to_email", sa.String(320), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("provider_message_id", sa.String(200)),
        sa.Column("last_error", sa.String(300)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.UniqueConstraint("kind", "event_id", "user_id", name="uq_email_alerts_event_user"),
        sa.CheckConstraint(
            "kind IN ('signin', 'transfer', 'deposit')", name="ck_email_alerts_kind"
        ),
        sa.CheckConstraint(STATUS_CHECK, name="ck_email_alerts_status"),
    )


def downgrade() -> None:
    op.drop_table("email_alerts")
    op.drop_index("ix_login_events_user_id", table_name="login_events")
    op.drop_table("login_events")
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
        sa.CheckConstraint(STATUS_CHECK, name="ck_email_alerts_status"),
    )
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
