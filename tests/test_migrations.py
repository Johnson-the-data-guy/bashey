"""Migration 0003 (FX wallets) on a database that already holds NGN data.

Downgrade to 0002, write NGN data with plain SQL (the 0002 schema), upgrade to head, and check
every existing row is identical, every balance included, and that the app works on it.
"""

import os
import uuid
from datetime import UTC, datetime

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from bashey import fx, ledger

from .conftest import TEST_DB, needs_db

pytestmark = needs_db
HERE = os.path.dirname(__file__)


def alembic_cfg() -> Config:
    cfg = Config(os.path.join(HERE, "..", "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(HERE, "..", "migrations"))
    cfg.attributes["database_url"] = TEST_DB
    return cfg


def snapshot(db) -> dict:
    """Every pre-existing row of the money tables, in the 0002 columns only."""
    q = {
        "accounts": "SELECT id, user_id, account_number, display_name, balance_kobo, is_system,"
        " created_at FROM accounts ORDER BY id",
        "ledger": "SELECT id, account_id, direction, amount_kobo, counterparty_account_id,"
        " transfer_id, funding_id, note, created_at FROM ledger_entries ORDER BY id",
        "transfers": "SELECT * FROM transfers ORDER BY id",
        "fundings": "SELECT * FROM fundings ORDER BY id",
        "users": "SELECT id, google_sub, email, name, avatar_url, created_at FROM users"
        " ORDER BY id",
    }
    return {name: [tuple(r) for r in db.execute(text(sql))] for name, sql in q.items()}


def seed_ngn_data(db) -> dict[str, uuid.UUID]:
    """Two users, a ₦1,000 funding and a ₦300 transfer, written as 0002 would hold them."""
    ids = {k: uuid.uuid4() for k in ("ua", "ub", "a", "b", "f", "t")}
    settlement = db.scalar(text("SELECT id FROM accounts WHERE account_number = '0000000000'"))
    db.execute(
        text(
            "INSERT INTO users (id, google_sub, email, name) VALUES"
            " (:ua, 'sub-mig-a', 'a@example.com', 'Ada Obi'),"
            " (:ub, 'sub-mig-b', 'b@example.com', 'Bola Ade')"
        ),
        ids,
    )
    db.execute(
        text(
            "INSERT INTO accounts (id, user_id, account_number, display_name, balance_kobo) VALUES"
            " (:a, :ua, '1234567890', 'Ada Obi', 70000),"
            " (:b, :ub, '2345678901', 'Bola Ade', 30000)"
        ),
        ids,
    )
    db.execute(
        text("UPDATE accounts SET balance_kobo = balance_kobo - 100000 WHERE id = :s"),
        {"s": settlement},
    )
    db.execute(
        text(
            "INSERT INTO fundings (id, reference, account_id, amount_kobo, provider, status,"
            " credited_at) VALUES (:f, 'BSH-F-MIG-1', :a, 100000, 'simulated', 'success', now())"
        ),
        ids,
    )
    db.execute(
        text(
            "INSERT INTO transfers (id, reference, sender_account_id, recipient_account_id,"
            " amount_kobo, note, idempotency_key) VALUES"
            " (:t, 'BSH-T-MIG-1', :a, :b, 30000, 'rent', 'mig-key-0001')"
        ),
        ids,
    )
    db.execute(
        text(
            "INSERT INTO ledger_entries (account_id, direction, amount_kobo,"
            " counterparty_account_id, funding_id, transfer_id, note) VALUES"
            " (:s, 'debit', 100000, :a, :f, NULL, 'Wallet funding'),"
            " (:a, 'credit', 100000, :s, :f, NULL, 'Wallet funding'),"
            " (:a, 'debit', 30000, :b, NULL, :t, 'rent'),"
            " (:b, 'credit', 30000, :a, NULL, :t, 'rent')"
        ),
        {**ids, "s": settlement},
    )
    db.commit()
    return ids


def test_upgrade_keeps_existing_ngn_data_identical(Session, db):
    cfg = alembic_cfg()
    db.close()
    command.downgrade(cfg, "0002")
    try:
        with Session() as s:
            ids = seed_ngn_data(s)
            before = snapshot(s)
            assert len(before["ledger"]) == 4
    finally:
        command.upgrade(cfg, "head")  # always leave the database at head for other tests

    with Session() as s:
        after = snapshot(s)
        # Every pre-existing row is unchanged, every balance included. The only new accounts
        # are the four FX houses, at zero.
        new_accounts = [a for a in after["accounts"] if a not in before["accounts"]]
        assert sorted((a[2], a[4], a[5]) for a in new_accounts) == [
            ("0000000566", 0, True),
            ("0000000826", 0, True),
            ("0000000840", 0, True),
            ("0000000978", 0, True),
        ]
        assert [a for a in after["accounts"] if a in before["accounts"]] == before["accounts"]
        for name in ("ledger", "transfers", "fundings", "users"):
            assert after[name] == before[name], name

        # Existing rows read as NGN; no conversion links.
        old_ids = [a[0] for a in before["accounts"]]
        currencies = dict(s.execute(text("SELECT id, currency FROM accounts")).all())
        assert {currencies[i] for i in old_ids} == {"NGN"}
        assert (
            s.scalar(
                text(
                    "SELECT count(*) FROM ledger_entries"
                    " WHERE currency <> 'NGN' OR conversion_id IS NOT NULL"
                )
            )
            == 0
        )
        balances = dict(s.execute(text("SELECT id, balance_kobo FROM accounts")).all())
        assert balances[ids["a"]] == 70_000 and balances[ids["b"]] == 30_000
        for acc_id, bal in balances.items():
            assert ledger.ledger_sum(s, acc_id) == bal
        s.commit()

        # The app works on the migrated data: NGN transfers, then a conversion.
        a = ledger.account_for_user(s, ids["ua"])
        assert a.id == ids["a"] and a.currency == "NGN"
        ledger.make_transfer(
            s,
            sender_account_id=a.id,
            recipient_account_number="2345678901",
            amount_kobo=10_000,
            note="",
            idempotency_key=uuid.uuid4().hex,
        )
        rates = fx.store(s, {"USD": "0.0008", "GBP": "0.0005", "EUR": "0.000625"}, None)
        c = ledger.convert(
            s,
            user_id=ids["ua"],
            from_currency="NGN",
            to_currency="USD",
            amount_minor=12_500,
            fx_rate_id=rates.id,
            idempotency_key=uuid.uuid4().hex,
            now=datetime.now(UTC),
        ).conversion
        assert c.to_amount == 10
        s.expire_all()
        assert ledger.account_for_user(s, ids["ua"]).balance_kobo == 70_000 - 10_000 - 12_500
