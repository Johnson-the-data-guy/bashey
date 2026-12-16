"""FX wallets: currency on accounts and ledger entries, stored rates, conversions.

Expand only: existing columns, tables and values are untouched. New columns default to 'NGN',
so every existing row reads as an NGN row and the current code keeps working.

Two constraints are replaced by wider ones (the new one is added before the old one goes):
- accounts UNIQUE (user_id) -> UNIQUE (user_id, currency): one wallet per currency per user,
  still exactly one NGN account per user.
- ck_ledger_one_source (transfer XOR funding) -> exactly one of transfer, funding, conversion.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-16
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
CURRENCY_CHECK = "currency IN ('NGN', 'USD', 'GBP', 'EUR')"
# FX house accounts take the other side of each conversion leg, so every currency's ledger
# balances. Numbers are 000000 + the ISO 4217 numeric code; user numbers never start with 0.
FX_HOUSES = (
    ("0000000566", "FX house NGN", "NGN"),
    ("0000000840", "FX house USD", "USD"),
    ("0000000826", "FX house GBP", "GBP"),
    ("0000000978", "FX house EUR", "EUR"),
)


def _unique_constraint_on(table: str, columns: list[str]) -> str:
    """Name of the unique constraint on exactly `columns` (0001 let Postgres name it)."""
    insp = sa.inspect(op.get_bind())
    for uc in insp.get_unique_constraints(table):
        if uc["column_names"] == columns:
            return uc["name"]
    raise RuntimeError(f"no unique constraint on {table}{tuple(columns)}")


def upgrade() -> None:
    # 1. Currency columns. A constant default is metadata-only on Postgres 11+ (no rewrite).
    op.add_column(
        "accounts", sa.Column("currency", sa.String(3), nullable=False, server_default="NGN")
    )
    op.create_check_constraint("ck_accounts_currency", "accounts", CURRENCY_CHECK)
    op.add_column(
        "ledger_entries",
        sa.Column("currency", sa.String(3), nullable=False, server_default="NGN"),
    )
    op.create_check_constraint("ck_ledger_currency", "ledger_entries", CURRENCY_CHECK)

    # 2. New tables.
    op.create_table(
        "fx_rates",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("base", sa.String(3), nullable=False),
        sa.Column("rates", JSONB, nullable=False),  # {"USD": "0.00065", ...}: decimal strings
        sa.Column("provider_updated_at", sa.DateTime(timezone=True)),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
    )
    op.create_index("ix_fx_rates_fetched_at", "fx_rates", ["fetched_at"])

    op.create_table(
        "conversions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("reference", sa.String(40), nullable=False, unique=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "from_account_id", UUID(as_uuid=True), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column(
            "to_account_id", UUID(as_uuid=True), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column("from_currency", sa.String(3), nullable=False),
        sa.Column("to_currency", sa.String(3), nullable=False),
        sa.Column("from_amount", sa.BigInteger, nullable=False),
        sa.Column("to_amount", sa.BigInteger, nullable=False),
        sa.Column("rate", sa.Numeric(28, 12), nullable=False),
        sa.Column("fx_rate_id", sa.BigInteger, sa.ForeignKey("fx_rates.id"), nullable=False),
        sa.Column("rate_fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=NOW),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_conversions_idempotency"),
        sa.CheckConstraint("from_amount > 0 AND to_amount > 0", name="ck_conversions_positive"),
        sa.CheckConstraint("from_currency <> to_currency", name="ck_conversions_two_currencies"),
        sa.CheckConstraint(
            "from_currency IN ('NGN', 'USD', 'GBP', 'EUR') "
            "AND to_currency IN ('NGN', 'USD', 'GBP', 'EUR')",
            name="ck_conversions_currency",
        ),
        sa.CheckConstraint("rate > 0", name="ck_conversions_rate"),
    )
    op.create_index("ix_conversions_user_created", "conversions", ["user_id", "created_at"])

    op.add_column(
        "ledger_entries",
        sa.Column("conversion_id", UUID(as_uuid=True), sa.ForeignKey("conversions.id")),
    )
    op.create_index("ix_ledger_entries_conversion_id", "ledger_entries", ["conversion_id"])

    # 3. One wallet per (user, currency): add the wider unique first, then drop the old one.
    op.create_unique_constraint("uq_accounts_user_currency", "accounts", ["user_id", "currency"])
    op.drop_constraint(_unique_constraint_on("accounts", ["user_id"]), "accounts", type_="unique")

    # 4. Ledger rows: exactly one source, now including conversions. Every existing row (one of
    #    transfer/funding set, conversion NULL) satisfies the new check.
    op.create_check_constraint(
        "ck_ledger_one_source_v2",
        "ledger_entries",
        "num_nonnulls(transfer_id, funding_id, conversion_id) = 1",
    )
    op.drop_constraint("ck_ledger_one_source", "ledger_entries", type_="check")

    # 5. FX house accounts (system: may go negative).
    for number, name, currency in FX_HOUSES:
        op.execute(
            sa.text(
                "INSERT INTO accounts (id, user_id, account_number, display_name, balance_kobo, "
                "is_system, currency) VALUES (gen_random_uuid(), NULL, :n, :d, 0, true, :c)"
            ).bindparams(n=number, d=name, c=currency)
        )


def downgrade() -> None:
    # Test-mode money only: FX data is deleted so the old constraints can come back.
    op.execute("DELETE FROM ledger_entries WHERE conversion_id IS NOT NULL")
    op.execute("DELETE FROM conversions")
    op.execute(
        "DELETE FROM accounts WHERE currency <> 'NGN' OR account_number IN "
        "('0000000566', '0000000840', '0000000826', '0000000978')"
    )

    op.create_check_constraint(
        "ck_ledger_one_source",
        "ledger_entries",
        "(transfer_id IS NOT NULL) <> (funding_id IS NOT NULL)",
    )
    op.drop_constraint("ck_ledger_one_source_v2", "ledger_entries", type_="check")
    op.create_unique_constraint("accounts_user_id_key", "accounts", ["user_id"])
    op.drop_constraint("uq_accounts_user_currency", "accounts", type_="unique")

    op.drop_index("ix_ledger_entries_conversion_id", table_name="ledger_entries")
    op.drop_column("ledger_entries", "conversion_id")
    op.drop_index("ix_conversions_user_created", table_name="conversions")
    op.drop_table("conversions")
    op.drop_index("ix_fx_rates_fetched_at", table_name="fx_rates")
    op.drop_table("fx_rates")
    op.drop_constraint("ck_ledger_currency", "ledger_entries", type_="check")
    op.drop_column("ledger_entries", "currency")
    op.drop_constraint("ck_accounts_currency", "accounts", type_="check")
    op.drop_column("accounts", "currency")
