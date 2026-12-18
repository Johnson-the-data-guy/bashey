"""Idle timeout: sessions.last_seen_at.

Expand only: one nullable column, no rewrite. Existing sessions have NULL there and keep working:
their first request after the deploy records it (bashey/sessions.py), and from then on the idle
and 12-hour rules apply to them like any other session.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-16
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("last_seen_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("sessions", "last_seen_at")
