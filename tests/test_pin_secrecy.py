"""The PIN is never stored or logged in plain text, whichever path it goes through."""

import logging
import re
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import text, update

from bashey.logging_setup import JsonFormatter
from bashey.models import WebSession

from .conftest import needs_db
from .test_fx_web import confirm_data, review, store_rates

pytestmark = needs_db
FIRST, SECOND, THIRD, WRONG = "804126", "593017", "268451", "917350"
PINS = (FIRST, SECOND, THIRD, WRONG)
# Timestamps carry 6-digit microseconds, which could match a PIN by chance: drop them first.
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ][0-9:.]+")


class Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.fmt = JsonFormatter()

    def emit(self, record):
        self.lines.append(self.fmt.format(record))
        self.lines.append(record.getMessage() + repr(record.args))


def every_row_as_text(db) -> str:
    tables = db.scalars(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    ).all()
    assert "users" in tables and "pin_events" in tables and "sessions" in tables
    rows = []
    for t in tables:
        rows += db.scalars(text(f'SELECT row_to_json(t)::text FROM "{t}" t')).all()
    return "\n".join(rows)


def test_pin_never_in_logs_or_database(app, db, make_user, login, monkeypatch):
    collect = Collect()
    root = logging.getLogger()
    # Alembic's fileConfig (run by the migrations fixture) disables existing loggers: undo
    # that for this test so every bashey log line is seen.
    loggers = [logging.getLogger(n) for n in list(root.manager.loggerDict)] + [root]
    saved = [(lg, lg.disabled, lg.level) for lg in loggers]
    for lg in loggers:
        lg.disabled = False
    root.addHandler(collect)
    root.setLevel(logging.DEBUG)
    try:
        alice, _ = make_user("Alice", balance_kobo=10_000_000, pin=None)
        _, b = make_user("Bola")
        store_rates(db)
        with TestClient(app, follow_redirects=False) as client:
            csrf = login(client, alice)
            post = client.post
            assert (
                post(
                    "/pin/set",
                    data={"csrf_token": csrf, "new_pin": FIRST, "confirm_pin": FIRST},
                ).status_code
                == 303
            )
            # wrong, then right, on a transfer
            sheet = post(
                "/send/review",
                data={"csrf_token": csrf, "account": b.account_number, "amount": "10"},
            ).text
            form = {
                k: re.search(rf'name="{k}" value="([^"]*)"', sheet).group(1)
                for k in ("csrf_token", "account", "amount_kobo", "note", "idempotency_key")
            }
            assert post("/send/confirm", data={**form, "pin": WRONG}).status_code == 422
            assert post("/send/confirm", data={**form, "pin": FIRST}).status_code == 303
            # a conversion
            data = {**confirm_data(csrf, review(client, csrf).text), "pin": FIRST}
            assert post("/fx/confirm", data=data).status_code == 303
            # change, then forgot (with a fresh Google sign-in)
            r = post(
                "/pin/change",
                data={
                    "csrf_token": csrf,
                    "current_pin": FIRST,
                    "new_pin": SECOND,
                    "confirm_pin": SECOND,
                },
            )
            assert r.status_code == 303
            db.execute(
                update(WebSession)
                .where(WebSession.user_id == alice.id)
                .values(created_at=datetime.now(UTC))
            )
            db.commit()
            r = post(
                "/pin/forgot", data={"csrf_token": csrf, "new_pin": THIRD, "confirm_pin": THIRD}
            )
            assert r.status_code == 303
    finally:
        root.removeHandler(collect)
        for lg, disabled, level in saved:
            lg.disabled, lg.level = disabled, level

    logs = TIMESTAMP.sub("", "\n".join(collect.lines))
    assert "transaction pin" in logs  # the log lines were captured…
    db.expire_all()
    stored = TIMESTAMP.sub("", every_row_as_text(db))
    assert "scrypt$" in stored  # …and so were the rows
    for pin in PINS:
        assert pin not in logs, f"PIN {pin} logged"
        assert pin not in stored, f"PIN {pin} stored in plain text"
