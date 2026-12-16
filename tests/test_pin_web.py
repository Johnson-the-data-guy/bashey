"""PIN pages: set, change (needs the current PIN), forgot (needs a recent Google sign-in)."""

import html
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from bashey import google_oauth
from bashey import pin as pins
from bashey.models import PinEvent, User, WebSession
from bashey.web import safe_next

from .conftest import needs_db

PEPPER = "test-pin-pepper-test-pin-pepper-0123456789"  # matches conftest PIN_PEPPER
PIN, NEW = "731942", "482915"


@pytest.mark.parametrize(
    "raw,ok",
    [
        ("/send/amount?account=1234567890", True),
        ("/fx?from=NGN&to=USD", True),
        ("/pin/forgot", True),
        ("/send", True),
        ("/sendx", False),
        ("/home", False),
        ("https://evil.example/send", False),
        ("//evil.example/send", False),
        ("/\\evil.example", False),
        ("javascript:alert(1)", False),
        ("/send\r\nSet-Cookie: x=y", False),
        ("", False),
        (None, False),
    ],
)
def test_safe_next(raw, ok):
    assert safe_next(raw) == (raw if ok else None)


def _user(db, user_id) -> User:
    db.expire_all()
    return db.get(User, user_id)


def _set(db, user, pin=PIN):
    pins.set_pin(db, user_id=user.id, pin=pin, pepper=PEPPER, kind="set")


@needs_db
def test_set_pin_page(app, db, make_user, login):
    alice, _ = make_user(pin=None)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        page = client.get("/pin/set")
        assert page.status_code == 200
        for attr in ('type="password"', 'inputmode="numeric"', 'pattern="[0-9]{6}"'):
            assert attr in page.text
        assert 'href="/pin/set"' in page.text  # profile menu link

        def post(new, confirm, **extra):
            return client.post(
                "/pin/set",
                data={"csrf_token": csrf, "new_pin": new, "confirm_pin": confirm, **extra},
            )

        assert post(PIN, NEW).status_code == 422
        assert "don't match" in html.unescape(post(PIN, NEW).text)
        assert "too easy" in post("123456", "123456").text
        assert client.post("/pin/set", data={"new_pin": PIN, "confirm_pin": PIN}).status_code == 403
        assert _user(db, alice.id).pin_hash is None

        done = post(PIN, PIN, next="https://evil.example/send")  # bad next is ignored
        assert done.status_code == 303 and done.headers["location"] == "/pin/done?k=set"
        assert "PIN set" in client.get("/pin/done?k=set").text
        # With a PIN, /pin/set sends you to /pin/change instead of overwriting it.
        assert client.get("/pin/set").headers["location"] == "/pin/change"
        assert post(NEW, NEW).headers["location"] == "/pin/change"
        assert 'href="/pin/change"' in client.get("/home").text
    assert pins.verify(db, user_id=alice.id, pin=PIN, pepper=PEPPER).ok
    assert [e.kind for e in db.scalars(select(PinEvent).where(PinEvent.user_id == alice.id))] == [
        "set"
    ]


@needs_db
def test_set_pin_returns_to_next(app, make_user, login):
    alice, _ = make_user(pin=None)
    target = "/send/amount?account=1234567890"
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        page = client.get("/pin/set", params={"next": target})
        assert f'name="next" value="{target}"' in page.text
        done = client.post(
            "/pin/set",
            data={"csrf_token": csrf, "new_pin": PIN, "confirm_pin": PIN, "next": target},
        )
    assert done.status_code == 303 and done.headers["location"] == target


@needs_db
def test_change_pin_requires_the_current_pin(app, db, make_user, login):
    alice, _ = make_user(pin=None)
    _set(db, alice)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)

        def post(current, new=NEW, confirm=NEW):
            return client.post(
                "/pin/change",
                data={
                    "csrf_token": csrf,
                    "current_pin": current,
                    "new_pin": new,
                    "confirm_pin": confirm,
                },
            )

        wrong = post("000001")
        assert wrong.status_code == 422 and "Wrong PIN. 4 attempts left." in wrong.text
        # A bad new PIN is caught first and doesn't cost an attempt.
        assert "don't match" in html.unescape(post("000001", NEW, PIN).text)
        assert _user(db, alice.id).pin_failed_attempts == 1
        assert pins.verify(db, user_id=alice.id, pin=PIN, pepper=PEPPER).ok  # unchanged

        ok = post(PIN)
        assert ok.status_code == 303 and ok.headers["location"] == "/pin/done?k=changed"
    assert pins.verify(db, user_id=alice.id, pin=NEW, pepper=PEPPER).ok
    assert not pins.verify(db, user_id=alice.id, pin=PIN, pepper=PEPPER).ok
    kinds = [e.kind for e in db.scalars(select(PinEvent).where(PinEvent.user_id == alice.id))]
    assert sorted(kinds) == ["changed", "set"]


@needs_db
def test_change_pin_counts_toward_the_lock(app, db, make_user, login):
    alice, _ = make_user(pin=None)
    _set(db, alice)
    with TestClient(app) as client:
        csrf = login(client, alice)
        for _ in range(5):
            r = client.post(
                "/pin/change",
                data={
                    "csrf_token": csrf,
                    "current_pin": "000001",
                    "new_pin": NEW,
                    "confirm_pin": NEW,
                },
            )
        assert "Too many wrong PINs" in r.text and "30 minutes" in r.text
        page = client.get("/pin/change").text
        assert "Too many wrong PINs" in page and "disabled" in page
        r = client.post(
            "/pin/change",
            data={"csrf_token": csrf, "current_pin": PIN, "new_pin": NEW, "confirm_pin": NEW},
        )
        assert "Too many wrong PINs" in r.text  # even the right PIN, while locked
    assert pins.verify(db, user_id=alice.id, pin=NEW, pepper=PEPPER).code == "locked"


def _age_session(db, minutes):
    db.execute(update(WebSession).values(created_at=datetime.now(UTC) - timedelta(minutes=minutes)))
    db.commit()


@needs_db
def test_forgot_pin_needs_a_recent_google_sign_in(app, db, make_user, login):
    alice, _ = make_user(pin=None)
    _set(db, alice)
    for _ in range(5):  # locked out too: a reset must clear that
        pins.verify(db, user_id=alice.id, pin="000001", pepper=PEPPER)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        form = {"csrf_token": csrf, "new_pin": NEW, "confirm_pin": NEW}

        _age_session(db, 6)  # signed in 6 minutes ago: too old
        page = client.get("/pin/forgot")
        assert "Sign in with Google again" in page.text
        assert 'href="/auth/google/login?next=/pin/forgot"' in page.text
        refused = client.post("/pin/forgot", data=form)
        assert refused.status_code == 403 and "sign in with Google again" in refused.text
        assert pins.matches(PEPPER, PIN, _user(db, alice.id).pin_hash)  # unchanged

        _age_session(db, 4)  # within 5 minutes
        assert "choose a new PIN" in client.get("/pin/forgot").text
        assert client.post("/pin/forgot", data={**form, "confirm_pin": PIN}).status_code == 422
        done = client.post("/pin/forgot", data=form)
        assert done.status_code == 303 and done.headers["location"] == "/pin/done?k=reset"
    row = _user(db, alice.id)
    assert row.pin_locked_until is None and pins.matches(PEPPER, NEW, row.pin_hash)


@needs_db
def test_google_sign_in_returns_to_next(app, db, monkeypatch):
    monkeypatch.setattr(
        google_oauth,
        "finish",
        lambda settings, code, code_verifier: {
            "sub": "g-pin-1",
            "email": "pin@example.com",
            "email_verified": True,
            "name": "Pin User",
        },
    )

    def sign_in(client, next_url):
        start = client.get("/auth/google/login", params={"next": next_url})
        state = re.search(r"state=([^&]+)", start.headers["location"]).group(1)
        return client.get(f"/auth/google/callback?code=c&state={state}").headers["location"]

    with TestClient(app, follow_redirects=False) as client:
        assert sign_in(client, "/pin/forgot") == "/pin/forgot"
        assert sign_in(client, "https://evil.example/pin") == "/home"
        assert sign_in(client, "//evil.example") == "/home"
