"""End-to-end page flows through the app (Google/Paystack mocked)."""

import re

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from bashey import google_oauth, paystack
from bashey.models import EmailAlert, LoginEvent, Transfer, User

from .conftest import TEST_PIN, build_app, needs_db

pytestmark = needs_db


def _hidden(html: str, name: str) -> str:
    return re.search(rf'name="{name}" value="([^"]*)"', html).group(1)


def test_landing_and_login_required(app):
    with TestClient(app, follow_redirects=False) as client:
        assert "Sign in with Google" in client.get("/").text
        for path in ("/home", "/send", "/activity", "/fund"):
            r = client.get(path)
            assert r.status_code == 303 and r.headers["location"] == "/"


def test_google_login_creates_user_and_account(app, db, monkeypatch):
    monkeypatch.setattr(
        google_oauth,
        "finish",
        lambda settings, code, code_verifier: {
            "sub": "g-123",
            "email": "tolu@example.com",
            "email_verified": True,
            "name": "Tolu Bello",
        },
    )
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36"}
    with TestClient(app, follow_redirects=False, headers=ua) as client:
        start = client.get("/auth/google/login")
        assert start.status_code == 302 and "accounts.google.com" in start.headers["location"]
        state = re.search(r"state=([^&]+)", start.headers["location"]).group(1)
        assert (
            client.get("/auth/google/callback?code=c&state=WRONG").headers["location"]
            == "/?error=state"
        )
        # state is single-use per session, so log in again for the real callback
        start = client.get("/auth/google/login")
        state = re.search(r"state=([^&]+)", start.headers["location"]).group(1)
        done = client.get(f"/auth/google/callback?code=c&state={state}")
        assert done.status_code == 303 and done.headers["location"] == "/home"
        home = client.get("/home")
    assert "Hi, Tolu" in home.text
    user = db.scalar(select(User).where(User.google_sub == "g-123"))
    assert user is not None
    assert re.search(r">\d{10}<", home.text)  # account number shown
    assert (
        db.scalar(select(LoginEvent.device).where(LoginEvent.user_id == user.id))
        == "Chrome on Windows"
    )


def test_send_flow_and_double_submit(app, db, make_user, login):
    alice, a = make_user("Alice Ade", balance_kobo=100_000)
    _, b = make_user("Bola Eze")
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        assert client.get(f"/send/lookup?account={b.account_number}").json() == {
            "found": True,
            "name": "Bola Eze",
        }
        assert client.get("/send/lookup?account=9999999999").json()["found"] is False
        assert "Bola Eze" in client.get(f"/send/amount?account={b.account_number}").text
        review = client.post(
            "/send/review",
            data={
                "csrf_token": csrf,
                "account": b.account_number,
                "amount": "250.50",
                "note": "suya",
            },
        )
        assert review.status_code == 200 and "₦250.50" in review.text
        form = {
            k: _hidden(review.text, k)
            for k in ("csrf_token", "account", "amount_kobo", "note", "idempotency_key")
        }
        assert form["amount_kobo"] == "25050"
        form["pin"] = TEST_PIN
        first = client.post("/send/confirm", data=form)
        second = client.post("/send/confirm", data=form)  # double click / retry
        assert first.status_code == 303
        assert first.headers["location"] == second.headers["location"]
        success = client.get(first.headers["location"])
        assert (
            success.status_code == 200 and "₦250.50" in success.text and "Bola Eze" in success.text
        )
    db.refresh(a)
    db.refresh(b)
    assert a.balance_kobo == 100_000 - 25_050 and b.balance_kobo == 25_050
    assert db.scalar(select(func.count()).select_from(Transfer)) == 1
    # Inline jobs (no REDIS_URL, no BREVO_API_KEY): one transfer alert per party, logged.
    alerts = db.scalars(select(EmailAlert)).all()
    assert sorted((e.kind, e.user_id, e.status) for e in alerts) == sorted(
        [("transfer", a.user_id, "logged"), ("transfer", b.user_id, "logged")]
    )


def test_send_rejections_through_ui(app, make_user, login):
    alice, a = make_user("Alice Ade", balance_kobo=1_000)
    _, b = make_user("Bola Eze")
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        r = client.post(
            "/send/review", data={"csrf_token": csrf, "account": b.account_number, "amount": "50"}
        )
        assert r.status_code == 422 and "Insufficient balance" in r.text
        r = client.post(
            "/send/review", data={"csrf_token": csrf, "account": a.account_number, "amount": "5"}
        )
        assert r.status_code == 422 and "your own account" in r.text
        r = client.post(
            "/send/review", data={"csrf_token": csrf, "account": b.account_number, "amount": "-5"}
        )
        assert r.status_code == 422
        r = client.post(
            "/send/confirm",
            data={
                "csrf_token": csrf,
                "account": b.account_number,
                "amount_kobo": "500000",
                "note": "",
                "idempotency_key": "k" * 32,
                "pin": TEST_PIN,
            },
        )
        assert r.status_code == 422 and "Insufficient balance" in r.text


def test_csrf_required(app, make_user, login):
    alice, _ = make_user(balance_kobo=1_000)
    _, b = make_user()
    with TestClient(app, follow_redirects=False) as client:
        login(client, alice)
        r = client.post("/send/review", data={"account": b.account_number, "amount": "5"})
        assert r.status_code == 403
        r = client.post(
            "/send/confirm",
            data={
                "csrf_token": "forged",
                "account": b.account_number,
                "amount_kobo": "100",
                "idempotency_key": "k" * 32,
            },
        )
        assert r.status_code == 403
        assert client.post("/logout", data={}).status_code == 403


def test_users_only_see_their_own_transfers(app, db, make_user, login):
    from bashey import ledger

    alice, a = make_user("Alice", balance_kobo=10_000)
    _, b = make_user("Bola")
    eve, _ = make_user("Eve")
    t = ledger.make_transfer(
        db,
        sender_account_id=a.id,
        recipient_account_number=b.account_number,
        amount_kobo=100,
        note="private",
        idempotency_key="x" * 16,
    ).transfer
    with TestClient(app, follow_redirects=False) as client:
        login(client, eve)
        assert client.get(f"/send/success/{t.reference}").status_code == 404
        assert "private" not in client.get("/activity").text
        login(client, alice)
        assert client.get(f"/send/success/{t.reference}").status_code == 200


def test_pages_render(app, make_user, login):
    alice, _ = make_user("Alice Ade", balance_kobo=5_000)
    with TestClient(app) as client:
        login(client, alice)
        for path in ("/home", "/activity", "/send", "/fund"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert "Test mode · no real money" in r.text
        home = client.get("/home").text
        for text in (
            "Available balance",
            "Finish setting up",
            "This month",
            "Recent transactions",
            "More from Bashey",
            "Virtual cards",
            "Coming soon",
        ):
            assert text in home


def test_paystack_fund_redirects(app, make_user, login, monkeypatch):
    alice, _ = make_user()
    seen = {}

    def fake_init(secret, *, email, amount_kobo, reference, callback_url):
        seen.update(amount=amount_kobo, callback=callback_url)
        return "https://checkout.paystack.com/test123"

    monkeypatch.setattr(paystack, "initialize", fake_init)
    with TestClient(app, follow_redirects=False) as client:
        csrf = login(client, alice)
        r = client.post("/fund", data={"csrf_token": csrf, "amount": "1,000"})
    assert r.status_code == 303 and r.headers["location"] == "https://checkout.paystack.com/test123"
    assert seen == {"amount": 100_000, "callback": "http://testserver/fund/callback"}


def test_simulated_funding_when_paystack_unset(settings, migrated, db, make_user, login):
    app = build_app(settings, paystack_secret_key=None, paystack_public_key=None)
    alice, acc = make_user()
    with TestClient(app) as client:
        csrf = login(client, alice)
        assert "Simulate funding" in client.get("/fund").text
        r = client.post("/fund/simulate", data={"csrf_token": csrf, "amount": "2500"})
        assert r.status_code == 200 and "₦2,500.00 added" in r.text
        assert client.post("/webhooks/paystack", content=b"{}").status_code == 404
    db.refresh(acc)
    assert acc.balance_kobo == 250_000
    kinds = db.scalars(select(EmailAlert.kind).where(EmailAlert.user_id == alice.id)).all()
    assert kinds == ["deposit"]


def test_activity_groups_filters_and_sheet(app, db, make_user, login):
    from bashey import ledger

    alice, a = make_user("Alice Ade", balance_kobo=10_000)  # one deposit
    _, b = make_user("Bola Eze")
    ledger.make_transfer(
        db,
        sender_account_id=a.id,
        recipient_account_number=b.account_number,
        amount_kobo=2_500,
        note="suya",
        idempotency_key="s" * 16,
    )
    with TestClient(app) as client:
        login(client, alice)
        everything = client.get("/activity").text
        transfers = client.get("/activity?type=transfers").text
        deposits = client.get("/activity?type=deposits").text
    assert "Today" in everything and "Bola Eze" in everything and "Wallet funding" in everything
    assert "Bola Eze" in transfers and "Wallet funding" not in transfers
    assert "Wallet funding" in deposits and "Bola Eze" not in deposits
    # Summary sheet content: masked account, Lagos time, fee, both buttons
    assert f"****{b.account_number[-4:]}" in everything and b.account_number not in everything
    for text in ("WAT", "₦0.00", "View receipt", "Download PDF", "Completed"):
        assert text in everything


def test_help_and_support_links(settings, migrated, db, make_user, login):
    from urllib.parse import unquote

    alice, acct = make_user("Alice Ade")
    with TestClient(build_app(settings, support_email="support@bashey.online")) as client:
        login(client, alice)
        for path in ("/home", "/activity"):
            html = client.get(path).text
            hrefs = re.findall(r'href="(mailto:[^"]+)"', html)
            assert hrefs, path
            for href in hrefs:
                assert unquote(href) == (
                    f"mailto:support@bashey.online?subject="
                    f"Bashey support · account ****{acct.account_number[-4:]}"
                )
            assert "Help &amp; support" in html
        assert "Need help?" in client.get("/home").text
    # Without SUPPORT_EMAIL the links are hidden rather than broken.
    with TestClient(build_app(settings, support_email=None)) as client:
        login(client, alice)
        home = client.get("/home").text
        assert "mailto:" not in home and "Need help?" not in home and "Sign out" in home
