"""Transaction PIN: PIN columns on users, pin_events, and a 'pin' email alert kind.

Expand only: the new users columns are nullable (pin_failed_attempts defaults to 0), so every
existing user keeps working with "PIN not set" (pin_hash NULL). One constraint is replaced by a
wider one (the new one is added before the old one goes): email_alerts.kind also allows 'pin'.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-16
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

NOW = sa.text("now()")


def upgrade() -> None:
    # 1. PIN columns on users. All nullable: metadata-only on Postgres 11+, no rewrite.
    op.add_column("users", sa.Column("pin_hash", sa.String(200)))
    op.add_column("users", sa.Column("pin_set_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("pin_failed_attempts", sa.Integer, server_default="0"))
    op.add_column("users", sa.Column("pin_locked_until", sa.DateTime(timezone=True)))

    # 2. One row per PIN set / change / reset: the event the PIN alert email is keyed on.
    op.create_table(
        "pin_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.CheckConstraint("kind IN ('set', 'changed', 'reset')", name="ck_pin_events_kind"),
    )
    op.create_index("ix_pin_events_user_id", "pin_events", ["user_id"])

    # 3. Email alerts: allow kind 'pin'. Wider check first, then drop the old one.
    op.create_check_constraint(
        "ck_email_alerts_kind_v2",
        "email_alerts",
        "kind IN ('signin', 'transfer', 'deposit', 'pin')",
    )
    op.drop_constraint("ck_email_alerts_kind", "email_alerts", type_="check")


def downgrade() -> None:
    op.execute("DELETE FROM email_alerts WHERE kind = 'pin'")
    op.create_check_constraint(
        "ck_email_alerts_kind", "email_alerts", "kind IN ('signin', 'transfer', 'deposit')"
    )
    op.drop_constraint("ck_email_alerts_kind_v2", "email_alerts", type_="check")
    op.drop_index("ix_pin_events_user_id", table_name="pin_events")
    op.drop_table("pin_events")
    for column in ("pin_locked_until", "pin_failed_attempts", "pin_set_at", "pin_hash"):
        op.drop_column("users", column)
