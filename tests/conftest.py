"""Test setup. Needs a real, throwaway Postgres in TEST_DATABASE_URL (row locks and
concurrency can't be tested on SQLite). Tests that need it are skipped if it's unset.
Google, Paystack, Brevo and the FX rates API are never called: they're mocked.
"""

from __future__ import annotations

import dataclasses
import os

import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")

# The app reads config from the environment at import time; set it before importing.
os.environ.update(
    {
        "DATABASE_URL": TEST_DB or "postgresql://invalid:invalid@127.0.0.1:1/none",
        "SECRET_KEY": "test-secret-key-test-secret-key-0123456789",
        "PORT": "8000",
        "RELEASE": "test",
        "BASE_URL": "http://testserver",
        "GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com",
        "GOOGLE_CLIENT_SECRET": "test-google-secret",
        "PIN_PEPPER": "test-pin-pepper-test-pin-pepper-0123456789",
        "PAYSTACK_SECRET_KEY": "sk_test_dummy",
        "PAYSTACK_PUBLIC_KEY": "pk_test_dummy",
        "LOG_LEVEL": "WARNING",
        "ENV": "test",
    }
)
for var in (
    "REDIS_URL",
    "BREVO_API_KEY",
    "MAIL_FROM",
    "SUPPORT_EMAIL",
    "FX_ENABLED",
    "SESSION_IDLE_MINUTES",
    "SESSION_MAX_HOURS",
):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from bashey import ledger  # noqa: E402
from bashey import sessions as sess  # noqa: E402
from bashey.config import load_settings  # noqa: E402
from bashey.db import get_sessionmaker  # noqa: E402

needs_db = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")


@pytest.fixture(autouse=True)
def no_fx_network(monkeypatch):
    """The rates API is never called: pages that would fetch rates see it as unreachable.
    Tests that need a response patch bashey.fx._http_get themselves."""
    import httpx

    from bashey import fx

    def unreachable(url, timeout):
        raise httpx.ConnectError("network disabled in tests")

    monkeypatch.setattr(fx, "_http_get", unreachable)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "books_may_be_broken: the test corrupts the books on purpose; skip the after-test check",
    )


@pytest.fixture(autouse=True)
def books_balance_after_test(request):
    """The invariant, after every database test (so after every transfer, funding and
    conversion any test makes): the read-only reconciliation finds nothing. Every account's
    balance equals the sum of its ledger rows, and per currency the ledger rows and the
    balances of ALL accounts (users, FX houses, settlement) sum to zero, so no conversion or
    transfer created or destroyed money."""
    maker = request.getfixturevalue("Session") if "Session" in request.fixturenames else None
    yield
    if maker is None or request.node.get_closest_marker("books_may_be_broken"):
        return
    from bashey import reconcile

    with maker() as s:
        report = reconcile.check(s)
        s.rollback()
    assert report.ok, reconcile.render(report)


@pytest.fixture(scope="session")
def settings():
    return load_settings()


@pytest.fixture(scope="session")
def migrated(settings):
    """Run the real migrations once: downgrade to nothing, then upgrade to head."""
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set")
    from alembic import command
    from alembic.config import Config

    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.set_main_option(
        "script_location", os.path.join(os.path.dirname(__file__), "..", "migrations")
    )
    cfg.attributes["database_url"] = TEST_DB
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    return True


@pytest.fixture
def Session(settings, migrated):
    maker = get_sessionmaker(settings.database_url)
    with maker() as db:
        db.execute(
            text(
                "TRUNCATE sessions, email_alerts, login_events, ledger_entries, fundings, transfers,"
                " conversions, fx_rates"
            )
        )
        db.execute(text("DELETE FROM accounts WHERE NOT is_system"))
        db.execute(text("UPDATE accounts SET balance_kobo = 0"))
        db.execute(text("DELETE FROM users"))
        db.commit()
    return maker


@pytest.fixture
def db(Session):
    with Session() as s:
        yield s


_counter = iter(range(1, 10_000))
TEST_PIN = "135790"


@pytest.fixture
def make_user(db, settings):
    """Makes a user with an NGN account, and by default a transaction PIN (TEST_PIN).
    pin=None makes a user who hasn't set one, like users from before PINs existed."""

    def _make(name: str = "Ada Obi", balance_kobo: int = 0, pin: str | None = TEST_PIN):
        n = next(_counter)
        user = ledger.get_or_create_user(
            db, google_sub=f"sub-{n}", email=f"user{n}@example.com", name=name, avatar_url=None
        )
        account = ledger.account_for_user(db, user.id)
        if balance_kobo:
            f = ledger.create_funding(
                db, account_id=account.id, amount_kobo=balance_kobo, provider="simulated"
            )
            assert (
                ledger.credit_funding(db, reference=f.reference, amount_kobo=balance_kobo)
                == "credited"
            )
            db.refresh(account)
        db.commit()
        if pin is not None:
            from bashey import pin as pins

            pins.set_pin(db, user_id=user.id, pin=pin, pepper=settings.pin_pepper, kind="set")
            db.refresh(user)
        return user, account

    return _make


def build_app(settings, **overrides):
    from bashey.main import create_app

    return create_app(dataclasses.replace(settings, **overrides))


@pytest.fixture
def app(settings, migrated):
    return build_app(settings)


@pytest.fixture
def login(db, settings):
    """Returns a function that signs a user in on a TestClient; gives back the CSRF token."""

    def _login(client: TestClient, user) -> str:
        token, row = sess.create(db, settings, user_id=user.id)
        client.cookies.set(sess.COOKIE_NAME, token)
        return row.csrf_token

    return _login
