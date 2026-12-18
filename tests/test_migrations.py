"""Migrations on a database that already holds data: 0003 (FX wallets), 0004 (transaction PIN),
0005 (session idle timeout).

Each test downgrades to the revision before, writes data with plain SQL (that older schema),
upgrades to head, and checks every existing row is identical, every balance included, and that
the app works on it.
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


def test_pin_migration_keeps_existing_users_working(Session, db, settings):
    """0004 only adds: existing users, accounts and alerts are untouched, nobody has a PIN yet,
    and those users can still sign in, set a PIN and send money."""
    from fastapi.testclient import TestClient

    from bashey import sessions as sess

    from .conftest import build_app

    cfg = alembic_cfg()
    db.close()
    command.downgrade(cfg, "0003")
    try:
        with Session() as s:
            ids = seed_ngn_data(s)
            s.execute(
                text(
                    "INSERT INTO email_alerts (id, kind, event_id, user_id, to_email, status)"
                    " VALUES (:id, 'signin', :ev, :ua, 'a@example.com', 'sent')"
                ),
                {"id": uuid.uuid4(), "ev": uuid.uuid4(), "ua": ids["ua"]},
            )
            s.commit()
            before = snapshot(s)
            alerts_before = s.execute(text("SELECT * FROM email_alerts ORDER BY id")).all()
    finally:
        command.upgrade(cfg, "head")

    with Session() as s:
        after = snapshot(s)
        for name in ("accounts", "ledger", "transfers", "fundings", "users"):
            assert after[name] == before[name], name
        assert s.execute(text("SELECT * FROM email_alerts ORDER BY id")).all() == alerts_before
        pin_cols = s.execute(
            text(
                "SELECT pin_hash, pin_set_at, pin_failed_attempts, pin_locked_until FROM users"
                " WHERE id IN (:ua, :ub)"
            ),
            ids,
        ).all()
        assert pin_cols == [(None, None, 0, None)] * 2
        assert s.scalar(text("SELECT count(*) FROM pin_events")) == 0

        # An existing user's session still works; sending money asks for a PIN first.
        token, row = sess.create(s, settings, user_id=ids["ua"])
        csrf = row.csrf_token
    app = build_app(settings)
    with TestClient(app, follow_redirects=False) as client:
        client.cookies.set(sess.COOKIE_NAME, token)
        assert client.get("/home").status_code == 200
        r = client.get("/send")
        assert r.status_code == 303 and r.headers["location"].startswith("/pin/set")
        r = client.post(
            "/pin/set", data={"csrf_token": csrf, "new_pin": "246813", "confirm_pin": "246813"}
        )
        assert r.status_code == 303
        sheet = client.post(
            "/send/review", data={"csrf_token": csrf, "account": "2345678901", "amount": "100"}
        )
        assert sheet.status_code == 200
        key = sheet.text.split('name="idempotency_key" value="', 1)[1].split('"', 1)[0]
        done = client.post(
            "/send/confirm",
            data={
                "csrf_token": csrf,
                "account": "2345678901",
                "amount_kobo": "10000",
                "note": "",
                "idempotency_key": key,
                "pin": "246813",
            },
        )
        assert done.status_code == 303
    with Session() as s:
        balances = dict(s.execute(text("SELECT id, balance_kobo FROM accounts")).all())
        assert balances[ids["a"]] == 60_000 and balances[ids["b"]] == 40_000
        assert s.scalar(text("SELECT pin_hash FROM users WHERE id = :ua"), ids).startswith(
            "scrypt$"
        )


def test_session_migration_keeps_existing_sessions_valid(Session, db, settings):
    """A session signed in before 0005 (no last_seen_at) still works after it."""
    import secrets

    from fastapi.testclient import TestClient

    from bashey import sessions as sess

    from .conftest import build_app

    cfg = alembic_cfg()
    db.close()
    token = secrets.token_urlsafe(32)
    command.downgrade(cfg, "0004")
    try:
        with Session() as s:
            ids = seed_ngn_data(s)
            s.execute(
                text(
                    "INSERT INTO sessions (id, user_id, csrf_token, data, created_at, expires_at)"
                    " VALUES (:id, :ua, 'csrf-old', '{}', now() - interval '1 hour',"
                    " now() + interval '6 days')"
                ),
                {"id": sess._hash(settings, token), "ua": ids["ua"]},
            )
            s.commit()
            before = s.execute(
                text("SELECT id, user_id, csrf_token, data, created_at, expires_at FROM sessions")
            ).all()
    finally:
        command.upgrade(cfg, "head")

    with Session() as s:
        after = s.execute(
            text("SELECT id, user_id, csrf_token, data, created_at, expires_at FROM sessions")
        ).all()
        assert after == before
        assert s.scalar(text("SELECT last_seen_at FROM sessions")) is None
    with TestClient(build_app(settings), follow_redirects=False) as client:
        client.cookies.set(sess.COOKIE_NAME, token)
        home = client.get("/home")
        assert home.status_code == 200 and "Ada" in home.text
    with Session() as s:
        # Its first request started its idle clock; the 12-hour limit counts from created_at.
        seen = s.scalar(text("SELECT last_seen_at FROM sessions"))
        assert seen is not None and (datetime.now(UTC) - seen).total_seconds() < 60
