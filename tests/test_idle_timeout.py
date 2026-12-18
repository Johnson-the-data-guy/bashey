"""Idle timeout (10 minutes) and absolute limit (12 hours after sign-in) on server sessions."""

import dataclasses
import re
from datetime import UTC, datetime, timedelta

from fastapi import Response
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from bashey import ledger
from bashey import sessions as sess
from bashey.models import Funding, Transfer, WebSession

from .conftest import TEST_PIN, build_app, needs_db

pytestmark = needs_db
IDLE_MESSAGE = "You were signed out after 10 minutes of inactivity"


def age(db, user, **values):
    """Move a user's session timestamps: age(db, u, last_seen=timedelta(minutes=9))."""
    now = datetime.now(UTC)
    cols = {}
    for name, ago in values.items():
        cols[{"last_seen": "last_seen_at", "created": "created_at"}[name]] = (
            None if ago is None else now - ago
        )
    db.execute(update(WebSession).where(WebSession.user_id == user.id).values(**cols))
    db.commit()


def row(db, user) -> WebSession | None:
    db.expire_all()
    return db.scalar(select(WebSession).where(WebSession.user_id == user.id))


def seconds_ago(dt: datetime) -> float:
    return (datetime.now(UTC) - dt).total_seconds()


def test_new_session_lasts_12_hours_and_records_sign_in_as_activity(app, db, make_user):
    alice, _ = make_user()
    token, r = sess.create(db, app.state.settings, user_id=alice.id)
    assert r.expires_at - r.created_at == timedelta(hours=12)
    assert r.last_seen_at == r.created_at
    response = Response()
    sess.set_cookie(response, app.state.settings, token, login=True)
    assert "Max-Age=43200" in response.headers["set-cookie"]


def test_activity_within_10_minutes_keeps_the_session(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, last_seen=timedelta(minutes=9, seconds=50))
        assert client.get("/home").status_code == 200
        assert seconds_ago(row(db, alice).last_seen_at) < 5  # recorded: the clock restarts
        age(db, alice, last_seen=timedelta(minutes=9, seconds=50))
        assert client.get("/activity").status_code == 200


def test_10_minutes_idle_signs_out(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, last_seen=timedelta(minutes=10))
        r = client.get("/home")
        assert r.status_code == 303 and r.headers["location"] == "/?signed_out=idle"
        assert sess.COOKIE_NAME in r.headers.get("set-cookie", "")  # cleared
        assert row(db, alice) is None  # the server row is gone, not just the cookie
        landing = client.get(r.headers["location"])
        assert IDLE_MESSAGE in landing.text and "Sign in with Google" in landing.text
        # Coming back with the old cookie later still doesn't get in.
        assert client.get("/home").headers["location"] == "/"


def test_12_hour_limit_applies_even_with_constant_activity(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, created=timedelta(hours=11, minutes=59), last_seen=timedelta(seconds=5))
        assert client.get("/home").status_code == 200
        age(db, alice, created=timedelta(hours=12), last_seen=timedelta(seconds=5))
        r = client.get("/home")
        assert r.status_code == 303 and r.headers["location"] == "/?signed_out=limit"
        assert "12 hours after signing in" in client.get(r.headers["location"]).text
    assert row(db, alice) is None


def test_old_seven_day_sessions_are_capped_at_12_hours(app, db, make_user, login):
    """Sessions made before this change have expires_at 7 days out; created_at still rules."""
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        db.execute(
            update(WebSession)
            .where(WebSession.user_id == alice.id)
            .values(
                created_at=datetime.now(UTC) - timedelta(hours=13),
                expires_at=datetime.now(UTC) + timedelta(days=6),
                last_seen_at=None,
            )
        )
        db.commit()
        assert client.get("/home").headers["location"] == "/?signed_out=limit"


def test_session_from_before_the_idle_timeout_starts_its_clock(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, created=timedelta(hours=2), last_seen=None)
        assert client.get("/home").status_code == 200
        assert seconds_ago(row(db, alice).last_seen_at) < 5


def test_activity_recorded_at_most_once_a_minute(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, last_seen=timedelta(seconds=30))
        before = row(db, alice).last_seen_at
        for path in ("/home", "/activity", "/send", "/fund", "/home"):
            assert client.get(path).status_code == 200
        assert row(db, alice).last_seen_at == before  # 30 s ago: not written again
        age(db, alice, last_seen=timedelta(seconds=61))
        assert client.get("/home").status_code == 200
        first = row(db, alice).last_seen_at
        assert seconds_ago(first) < 5
        for _ in range(5):
            client.get("/home")
        assert row(db, alice).last_seen_at == first  # one write, then quiet for a minute


def test_auto_refresh_does_not_extend_the_session(app, db, make_user, login):
    alice, acc = make_user()
    f = ledger.create_funding(db, account_id=acc.id, amount_kobo=50_000, provider="simulated")
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        page = client.get(f"/fund/callback?reference={f.reference}")
        assert page.status_code == 200
        refresh = re.search(r'http-equiv="refresh" content="3; url=([^"]+)"', page.text).group(1)
        refresh = refresh.replace("&amp;", "&")
        assert refresh == f"/fund/callback?reference={f.reference}&passive=1"

        age(db, alice, last_seen=timedelta(minutes=5))
        before = row(db, alice).last_seen_at
        for _ in range(3):  # what the browser does every 3 seconds
            assert client.get(refresh).status_code == 200
        assert client.get("/home", headers={sess.PASSIVE_HEADER: "1"}).status_code == 200
        assert row(db, alice).last_seen_at == before

        # Passive requests are still checked: an idle session ends on the next refresh.
        age(db, alice, last_seen=timedelta(minutes=10))
        r = client.get(refresh)
        assert r.headers["location"] == "/?signed_out=idle"
    assert db.get(Funding, f.id).status == "pending"  # money state untouched


def test_expired_session_on_send_confirm_moves_no_money(app, db, make_user, login):
    alice, a = make_user("Alice", balance_kobo=100_000)
    _, b = make_user("Bola")
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = client.post(
            "/send/review", data={"csrf_token": csrf, "account": b.account_number, "amount": "100"}
        ).text
        form = {
            k: re.search(rf'name="{k}" value="([^"]*)"', sheet).group(1)
            for k in ("csrf_token", "account", "amount_kobo", "note", "idempotency_key")
        }
        form["pin"] = TEST_PIN
        age(db, alice, last_seen=timedelta(minutes=11))
        r = client.post("/send/confirm", data=form)
        assert r.status_code == 303 and r.headers["location"] == "/?signed_out=idle"
        assert db.scalar(select(func.count()).select_from(Transfer)) == 0
        db.refresh(a)
        assert a.balance_kobo == 100_000

        # After signing in again, the same sheet's key was never used: it still works, once.
        form["csrf_token"] = login(client, alice)
        assert client.post("/send/confirm", data=form).status_code == 303
        assert client.post("/send/confirm", data=form).status_code == 303
    assert db.scalar(select(func.count()).select_from(Transfer)) == 1


def test_background_lookups_get_401_when_signed_out(app, db, make_user, login):
    alice, _ = make_user()
    _, b = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, last_seen=timedelta(minutes=10))
        r = client.get(
            f"/send/lookup?account={b.account_number}", headers={"Accept": "application/json"}
        )
        assert r.status_code == 401
        assert r.json() == {"error": "signed_out", "redirect": "/?signed_out=idle"}


def test_health_and_ready_never_touch_sessions(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, last_seen=timedelta(minutes=5))
        before = row(db, alice).last_seen_at
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        assert row(db, alice).last_seen_at == before  # not extended
        age(db, alice, last_seen=timedelta(minutes=30))
        assert client.get("/health").status_code == 200
        assert row(db, alice) is not None  # and not ended either: they never load it


def test_env_overrides(settings, db, make_user):
    app = build_app(dataclasses.replace(settings, session_idle_minutes=3, session_max_hours=1))
    alice, _ = make_user()

    def login(client, user):  # sessions made with this app's settings, as google_callback does
        token, _ = sess.create(db, app.state.settings, user_id=user.id)
        client.cookies.set(sess.COOKIE_NAME, token)

    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        token_row = row(db, alice)
        assert token_row.expires_at - token_row.created_at == timedelta(hours=1)
        age(db, alice, last_seen=timedelta(minutes=2, seconds=50))
        assert client.get("/home").status_code == 200
        age(db, alice, last_seen=timedelta(minutes=3))
        r = client.get("/home")
        assert r.headers["location"] == "/?signed_out=idle"
        assert "signed out after 3 minutes of inactivity" in client.get("/?signed_out=idle").text

        login(client, alice)
        age(db, alice, created=timedelta(hours=1), last_seen=timedelta(seconds=1))
        r = client.get("/home")
        assert r.headers["location"] == "/?signed_out=limit"
        assert "signed out 1 hour after signing in" in client.get(r.headers["location"]).text


def test_purge_removes_idle_and_over_limit_sessions(settings, db, make_user):
    live, idle, old = make_user(), make_user(), make_user()
    for user, _ in (live, idle, old):
        sess.create(db, settings, user_id=user.id)
    age(db, idle[0], last_seen=timedelta(minutes=10))
    age(db, old[0], created=timedelta(hours=12), last_seen=timedelta(seconds=1))
    sess.purge_expired(db, settings)
    assert row(db, live[0]) is not None
    assert row(db, idle[0]) is None and row(db, old[0]) is None


def clock_attrs(page: str) -> dict[str, int]:
    tag = re.search(r'<dialog id="idle-dialog"[^>]*>', page).group(0)
    return {k: int(v) for k, v in re.findall(r'data-(ends|hard|now)="(\d+)"', tag)}


def test_signed_in_pages_carry_the_warning_dialog(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app) as client:
        assert "idle-dialog" not in client.get("/").text  # signed out: no dialog
        login(client, alice)
        page = client.get("/home").text
    assert "You'll be signed out in <span data-idle-seconds>60</span> seconds" in html_text(page)
    assert "Stay signed in" in page and 'action="/session/timeout"' in page
    clock = clock_attrs(page)
    r = row(db, alice)
    ms = lambda dt: int(dt.timestamp() * 1000)  # noqa: E731
    assert clock["ends"] == ms(r.last_seen_at + timedelta(minutes=10))
    assert clock["hard"] == ms(r.created_at + timedelta(hours=12))
    assert abs(clock["now"] - ms(datetime.now(UTC))) < 5_000


def html_text(page: str) -> str:
    return page.replace("&#39;", "'")


def test_session_status_is_passive(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        age(db, alice, last_seen=timedelta(minutes=9))
        before = row(db, alice).last_seen_at
        # No passive header on purpose: the path itself never counts as activity.
        d = client.get("/session/status").json()
        assert row(db, alice).last_seen_at == before
        assert d["ends_at"] == int((before + timedelta(minutes=10)).timestamp() * 1000)
        assert set(d) == {"ends_at", "hard_at", "now", "idle_minutes", "max_hours"}
        age(db, alice, last_seen=timedelta(minutes=10))
        r = client.get("/session/status", headers={"Accept": "application/json"})
        assert r.status_code == 401 and r.json()["redirect"] == "/?signed_out=idle"


def test_stay_signed_in_sends_one_activity_request(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        age(db, alice, last_seen=timedelta(minutes=9))
        assert client.post("/session/ping", data={"csrf_token": "forged"}).status_code == 403
        age(db, alice, last_seen=timedelta(minutes=9))
        d = client.post("/session/ping", data={"csrf_token": csrf}).json()
        seen = row(db, alice).last_seen_at
        assert seconds_ago(seen) < 5
        assert d["ends_at"] == int((seen + timedelta(minutes=10)).timestamp() * 1000)
        assert client.get("/home").status_code == 200  # still signed in


def test_timeout_signs_out_and_says_why(app, db, make_user, login):
    alice, _ = make_user()
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        assert client.post("/session/timeout", data={"csrf_token": "forged"}).status_code == 403
        assert row(db, alice) is not None
        r = client.post("/session/timeout", data={"csrf_token": csrf})
        assert r.status_code == 303 and r.headers["location"] == "/?signed_out=idle"
        assert row(db, alice) is None
        assert IDLE_MESSAGE in client.get("/?signed_out=idle").text
        # Already gone (e.g. the server ended it first): same landing, no error.
        r = client.post("/session/timeout", data={"csrf_token": csrf})
        assert r.headers["location"] == "/?signed_out=idle"

        csrf = login(client, alice)
        age(db, alice, created=timedelta(hours=11, minutes=59, seconds=30))
        r = client.post("/session/timeout", data={"csrf_token": csrf})
        assert r.headers["location"] == "/?signed_out=limit"
