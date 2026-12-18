"""The PIN on the money steps: /send/confirm and /fx/confirm. A wrong or locked PIN moves no money
and leaves the idempotency key unused; users without a PIN are sent to /pin/set and back."""

import html
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from bashey.models import Conversion, Transfer, User

from .conftest import TEST_PIN, needs_db
from .test_fx_web import confirm_data, review, store_rates, usd_balance

pytestmark = needs_db
WRONG = "000111"


def hidden(page: str, name: str) -> str:
    return re.search(rf'name="{name}" value="([^"]*)"', page).group(1)


def text(r) -> str:
    return html.unescape(r.text)


def send_sheet(client, csrf, to_account, amount="100"):
    r = client.post(
        "/send/review", data={"csrf_token": csrf, "account": to_account, "amount": amount}
    )
    assert r.status_code == 200, r.text
    return r


def send_form(page: str, pin: str) -> dict:
    form = {
        k: hidden(page, k)
        for k in ("csrf_token", "account", "amount_kobo", "note", "idempotency_key")
    }
    return {**form, "pin": pin}


def transfers(db) -> int:
    return db.scalar(select(func.count()).select_from(Transfer))


def balances(db, *accounts) -> list[int]:
    db.expire_all()
    return [db.get(type(a), a.id).balance_kobo for a in accounts]


def lock(db, user, minutes=30):
    db.execute(
        update(User)
        .where(User.id == user.id)
        .values(pin_locked_until=datetime.now(UTC) + timedelta(minutes=minutes))
    )
    db.commit()


def test_confirm_sheet_has_a_masked_numeric_pin_field(app, make_user, login):
    alice, _ = make_user(balance_kobo=100_000)
    _, b = make_user()
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = send_sheet(client, csrf, b.account_number)
    field = re.search(r'<input id="pin" name="pin"[^>]*>', sheet.text).group(0)
    for attr in ('type="password"', 'inputmode="numeric"', 'autocomplete="off"', "required"):
        assert attr in field
    assert 'name="csrf_token"' in sheet.text and 'href="/pin/forgot"' in sheet.text


def test_wrong_pin_moves_no_money_and_keeps_the_key(app, db, make_user, login):
    alice, a = make_user("Alice", balance_kobo=100_000)
    _, b = make_user("Bola")
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = send_sheet(client, csrf, b.account_number, "250")
        key = hidden(sheet.text, "idempotency_key")

        r = client.post("/send/confirm", data=send_form(sheet.text, WRONG))
        assert r.status_code == 422
        assert "Wrong PIN. 4 attempts left." in text(r)
        assert hidden(r.text, "idempotency_key") == key  # same sheet, same key
        assert hidden(r.text, "amount_kobo") == "25000"
        assert transfers(db) == 0 and balances(db, a, b) == [100_000, 0]

        # A missing or badly formed PIN isn't counted as an attempt.
        r = client.post("/send/confirm", data=send_form(sheet.text, ""))
        assert r.status_code == 422 and "Enter your 6-digit PIN" in text(r)
        assert db.get(User, alice.id).pin_failed_attempts == 1

        # The unused key still works with the right PIN, once.
        done = client.post("/send/confirm", data=send_form(r.text, TEST_PIN))
        assert done.status_code == 303 and done.headers["location"].startswith("/send/success/")
        again = client.post("/send/confirm", data=send_form(r.text, TEST_PIN))
        assert again.headers["location"] == done.headers["location"]
    assert transfers(db) == 1 and balances(db, a, b) == [75_000, 25_000]
    db.expire_all()
    assert db.get(User, alice.id).pin_failed_attempts == 0  # reset on success


def test_five_wrong_pins_on_confirm_lock_transfers(app, db, make_user, login):
    alice, a = make_user(balance_kobo=100_000)
    _, b = make_user()
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = send_sheet(client, csrf, b.account_number)
        for left in (4, 3, 2, 1):
            r = client.post("/send/confirm", data=send_form(sheet.text, WRONG))
            assert r.status_code == 422 and f"Wrong PIN. {left} attempt" in text(r)
        r = client.post("/send/confirm", data=send_form(sheet.text, WRONG))
        assert r.status_code == 423
        assert "Too many wrong PINs. You can try again in 30 minutes." in text(r)
        assert 'id="pin"' not in r.text and "disabled" in r.text

        # Locked: even the right PIN is refused, and a fresh sheet says so up front.
        r = client.post("/send/confirm", data=send_form(sheet.text, TEST_PIN))
        assert r.status_code == 423 and "Too many wrong PINs" in text(r)
        fresh = send_sheet(client, csrf, b.account_number)
        assert "Too many wrong PINs" in text(fresh) and 'id="pin"' not in fresh.text
    assert transfers(db) == 0 and balances(db, a, b) == [100_000, 0]


def test_lock_expires_after_30_minutes(app, db, make_user, login):
    alice, a = make_user(balance_kobo=100_000)
    _, b = make_user()
    lock(db, alice, minutes=-1)  # a lock that ran out a minute ago
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = send_sheet(client, csrf, b.account_number)
        done = client.post("/send/confirm", data=send_form(sheet.text, TEST_PIN))
        assert done.status_code == 303
    assert transfers(db) == 1


def test_wrong_or_locked_pin_blocks_conversions(app, db, make_user, login):
    alice, ngn = make_user(balance_kobo=10_000_000)
    store_rates(db)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = review(client, csrf)
        data = {**confirm_data(csrf, sheet.text), "pin": WRONG}
        r = client.post("/fx/confirm", data=data)
        assert r.status_code == 422 and "Wrong PIN. 4 attempts left." in text(r)
        assert hidden(r.text, "idempotency_key") == data["idempotency_key"]
        assert db.scalar(select(func.count()).select_from(Conversion)) == 0

        lock(db, alice)
        r = client.post("/fx/confirm", data={**data, "pin": TEST_PIN})
        assert r.status_code == 423 and "Too many wrong PINs" in text(r)
        assert "Too many wrong PINs" in text(review(client, csrf))
        assert db.scalar(select(func.count()).select_from(Conversion)) == 0
        db.refresh(ngn)
        assert ngn.balance_kobo == 10_000_000 and usd_balance(db, alice) == 0

        db.execute(update(User).where(User.id == alice.id).values(pin_locked_until=None))
        db.commit()
        done = client.post("/fx/confirm", data={**data, "pin": TEST_PIN})  # same key, unused
        assert done.status_code == 303
    assert usd_balance(db, alice) == 1_000


def test_user_without_a_pin_is_sent_to_set_one_and_back(app, db, make_user, login):
    alice, a = make_user(balance_kobo=100_000, pin=None)  # e.g. signed up before PINs
    _, b = make_user()
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)

        def next_of(r) -> str:
            assert r.status_code == 303
            parts = urlsplit(r.headers["location"])
            assert parts.path == "/pin/set"
            return parse_qs(parts.query)["next"][0]

        assert next_of(client.get("/send")) == "/send"
        assert next_of(client.get("/fx?from=NGN&to=USD")) == "/fx?from=NGN&to=USD"
        back = f"/send/amount?account={b.account_number}"
        assert next_of(client.get(back)) == back
        # The POST steps refuse too, in case a sheet was opened before PINs existed.
        r = client.post(
            "/send/review", data={"csrf_token": csrf, "account": b.account_number, "amount": "5"}
        )
        assert next_of(r) == back
        r = client.post(
            "/send/confirm",
            data={
                "csrf_token": csrf,
                "account": b.account_number,
                "amount_kobo": "500",
                "note": "",
                "idempotency_key": "k" * 32,
                "pin": "",
            },
        )
        assert next_of(r) == back
        assert transfers(db) == 0

        page = client.get("/pin/set", params={"next": back})
        assert f'name="next" value="{back}"' in page.text
        r = client.post(
            "/pin/set",
            data={"csrf_token": csrf, "new_pin": "246813", "confirm_pin": "246813", "next": back},
        )
        assert r.status_code == 303 and r.headers["location"] == back
        assert client.get(back).status_code == 200

        sheet = send_sheet(client, csrf, b.account_number, "5")
        done = client.post("/send/confirm", data=send_form(sheet.text, "246813"))
        assert done.status_code == 303
    assert transfers(db) == 1 and balances(db, a, b) == [99_500, 500]


def test_pin_check_runs_before_the_ledger(app, db, make_user, login, monkeypatch):
    """A rejected PIN never reaches make_transfer or convert, so no row is locked."""
    from bashey import ledger

    calls = []
    monkeypatch.setattr(ledger, "make_transfer", lambda *a, **k: calls.append("transfer"))
    monkeypatch.setattr(ledger, "convert", lambda *a, **k: calls.append("convert"))
    alice, _ = make_user(balance_kobo=10_000_000)
    _, b = make_user()
    store_rates(db)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = send_sheet(client, csrf, b.account_number)
        assert client.post("/send/confirm", data=send_form(sheet.text, WRONG)).status_code == 422
        fx_sheet = review(client, csrf)
        r = client.post("/fx/confirm", data={**confirm_data(csrf, fx_sheet.text), "pin": WRONG})
        assert r.status_code == 422
    assert calls == []
