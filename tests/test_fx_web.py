"""FX pages: form, live quote, confirm sheet, success, receipts, stale and changed rates."""

import re
from datetime import UTC, datetime, timedelta

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from bashey import fx
from bashey.models import Account, Conversion, FxRate

from .conftest import needs_db

pytestmark = needs_db
RATES = {"USD": "0.0008", "GBP": "0.0005", "EUR": "0.000625"}  # ₦1,250/$, ₦2,000/£, ₦1,600/€


def store_rates(db, age=timedelta(0), rates=RATES):
    return fx.store(db, dict(rates), None, fetched_at=datetime.now(UTC) - age)


def hidden(html: str, name: str) -> str:
    return re.search(rf'name="{name}" value="([^"]*)"', html).group(1)


def usd_balance(db, user) -> int:
    db.expire_all()
    acc = db.scalar(select(Account).where(Account.user_id == user.id, Account.currency == "USD"))
    return acc.balance_kobo if acc else 0


def review(client, csrf, frm="NGN", to="USD", amount="12,500"):
    return client.post(
        "/fx/review", data={"csrf_token": csrf, "from": frm, "to": to, "amount": amount}
    )


def confirm_data(csrf, page: str) -> dict:
    return {
        "csrf_token": csrf,
        **{
            k: hidden(page, k)
            for k in ("from", "to", "amount_minor", "fx_rate_id", "idempotency_key")
        },
    }


def test_full_conversion_flow(app, db, make_user, login):
    alice, ngn = make_user("Alice Ade", balance_kobo=10_000_000)  # ₦100,000
    store_rates(db)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)

        page = client.get("/fx")
        assert page.status_code == 200
        assert "Rates by ExchangeRate-API" in page.text and "₦1,250.00" in page.text
        assert "Africa/Lagos" in page.text

        q = client.get("/fx/quote", params={"from": "NGN", "to": "USD", "amount": "12,500"})
        assert q.json() == {
            "ok": True,
            "receive": "$10.00",
            "rate": "$1 = ₦1,250.00",
            "warning": None,
        }

        sheet = review(client, csrf)
        assert sheet.status_code == 200
        for text in ("You're converting", "₦12,500.00", "$10.00", "$1 = ₦1,250.00"):
            assert text in sheet.text
        data = confirm_data(csrf, sheet.text)

        done = client.post("/fx/confirm", data=data)
        assert done.status_code == 303
        ref = done.headers["location"].rsplit("/", 1)[1]
        assert ref.startswith("BSH-X-")
        # Double submit of the same sheet converts once.
        again = client.post("/fx/confirm", data=data)
        assert again.headers["location"] == done.headers["location"]

        success = client.get(f"/fx/success/{ref}")
        assert success.status_code == 200
        assert "Conversion successful" in success.text and "$10.00" in success.text
        assert ref in success.text

        receipt = client.get(f"/receipts/{ref}")
        assert receipt.status_code == 200
        for text in ("Conversion receipt", "₦12,500.00", "$10.00", "$1 = ₦1,250.00"):
            assert text in receipt.text
        pdf = client.get(f"/receipts/{ref}.pdf")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")

    db.refresh(ngn)
    assert ngn.balance_kobo == 8_750_000 and usd_balance(db, alice) == 1_000
    assert db.scalar(select(func.count()).select_from(Conversion)) == 1


def test_quote_errors_and_warnings(app, db, make_user, login):
    alice, _ = make_user(balance_kobo=100_000)
    store_rates(db)
    with TestClient(app) as client:
        login(client, alice)

        def quote(**params):
            return client.get("/fx/quote", params=params).json()

        assert quote(**{"from": "NGN", "to": "NGN", "amount": "10"})["ok"] is False
        assert quote(**{"from": "NGN", "to": "JPY", "amount": "10"})["ok"] is False
        assert quote(**{"from": "NGN", "to": "USD", "amount": "abc"})["ok"] is False
        too_small = quote(**{"from": "NGN", "to": "USD", "amount": "0.01"})
        assert too_small == {"ok": False, "error": "That amount is too small to convert"}
        over = quote(**{"from": "NGN", "to": "USD", "amount": "5000"})
        assert over["ok"] and over["warning"] == "Insufficient balance for this conversion"


def test_review_rejects_bad_requests(app, db, make_user, login):
    alice, _ = make_user(balance_kobo=100_000)
    store_rates(db)
    with TestClient(app) as client:
        csrf = login(client, alice)
        r = review(client, csrf, amount="5000")
        assert r.status_code == 422 and "Insufficient balance" in r.text
        r = review(client, csrf, to="NGN")
        assert r.status_code == 422 and "different currencies" in r.text
        r = review(client, csrf, amount="0")
        assert r.status_code == 422
        assert (
            client.post("/fx/review", data={"from": "NGN", "to": "USD", "amount": "1"}).status_code
            == 403
        )
        assert client.post("/fx/confirm", data={"from": "NGN", "to": "USD"}).status_code == 403
    assert db.scalar(select(func.count()).select_from(Conversion)) == 0


def test_stale_rates_shown_but_conversion_blocked(app, db, make_user, login):
    alice, ngn = make_user(balance_kobo=100_000)
    store_rates(db, age=timedelta(hours=49))
    with TestClient(app) as client:
        csrf = login(client, alice)
        page = client.get("/fx")
        assert "₦1,250.00" in page.text  # still shown
        assert "more than 48 hours old" in page.text and "data-fx-blocked" in page.text
        r = review(client, csrf, amount="100")
        assert r.status_code == 422 and "more than 48 hours old" in r.text
    db.refresh(ngn)
    assert ngn.balance_kobo == 100_000


def test_rate_change_between_review_and_confirm_shows_new_amount(app, db, make_user, login):
    alice, ngn = make_user(balance_kobo=10_000_000)
    store_rates(db, age=timedelta(minutes=5))
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = review(client, csrf)
        data = confirm_data(csrf, sheet.text)
        store_rates(db, rates={"USD": "0.0007", "GBP": "0.0005", "EUR": "0.000625"})  # ₦1,428.57/$
        r = client.post("/fx/confirm", data=data)
        assert r.status_code == 409
        assert "exchange rate has just updated" in r.text and "$8.75" in r.text
        db.refresh(ngn)
        assert ngn.balance_kobo == 10_000_000  # nothing moved
        done = client.post("/fx/confirm", data=confirm_data(csrf, r.text))
        assert done.status_code == 303
    assert usd_balance(db, alice) == 875


def test_conversion_pages_are_private(app, db, make_user, login):
    alice, _ = make_user(balance_kobo=10_000_000)
    bob, _ = make_user()
    store_rates(db)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = review(client, csrf)
        ref = (
            client.post("/fx/confirm", data=confirm_data(csrf, sheet.text))
            .headers["location"]
            .rsplit("/", 1)[1]
        )
    with TestClient(app) as client:
        login(client, bob)
        assert client.get(f"/receipts/{ref}").status_code == 404
        assert client.get(f"/receipts/{ref}.pdf").status_code == 404
        assert client.get(f"/fx/success/{ref}").status_code == 404


def test_no_rates_and_api_down_page_still_works(app, make_user, login):
    alice, _ = make_user(balance_kobo=100_000)
    with TestClient(app) as client:  # conftest makes the API unreachable
        login(client, alice)
        page = client.get("/fx")
        assert page.status_code == 200
        assert "aren't available right now" in page.text and "data-fx-blocked" in page.text
        assert client.get("/home").status_code == 200


def test_old_rates_refreshed_after_the_response(app, db, make_user, login, monkeypatch):
    alice, _ = make_user()
    old = store_rates(db, age=timedelta(hours=25))
    body = (
        b'{"result": "success", "base_code": "NGN", "time_last_update_unix": 1781568001,'
        b' "rates": {"USD": 0.00065, "GBP": 0.00055, "EUR": 0.0006}}'
    )
    calls = []

    def get(url, timeout):
        calls.append(url)
        return httpx.Response(200, content=body)

    monkeypatch.setattr(fx, "_http_get", get)
    with TestClient(app) as client:
        login(client, alice)
        page = client.get("/fx")
        assert "₦1,250.00" in page.text  # this response used the stored rates…
    assert calls == [fx.API_URL]  # …and the refresh ran after it
    assert db.scalar(select(func.count()).select_from(FxRate)) == 2
    assert fx.latest(db).id != old.id
