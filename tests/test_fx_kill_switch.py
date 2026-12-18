"""FX_ENABLED=false: /fx says conversions are paused and no conversion can be made."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from bashey.config import ConfigError, load_settings
from bashey.models import Conversion

from .conftest import build_app, needs_db
from .test_fx_money_integrity import wallet_balance
from .test_fx_web import confirm_data, review, store_rates


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, True),
        ("", True),
        ("true", True),
        ("1", True),
        ("ON", True),
        ("false", False),
        ("0", False),
        ("No", False),
        (" off ", False),
    ],
)
def test_fx_enabled_setting(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("FX_ENABLED", raising=False)
    else:
        monkeypatch.setenv("FX_ENABLED", raw)
    assert load_settings().fx_enabled is expected


def test_fx_enabled_typo_stops_startup(monkeypatch):
    monkeypatch.setenv("FX_ENABLED", "flase")
    with pytest.raises(ConfigError):
        load_settings()


@needs_db
def test_paused_fx_moves_nothing(settings, migrated, db, make_user, login):
    alice, _ = make_user("Alice Ade", balance_kobo=10_000_000)
    store_rates(db)
    live, paused = build_app(settings), build_app(settings, fx_enabled=False)

    # A confirm sheet fetched while conversions were on...
    with TestClient(live, follow_redirects=False) as client:
        csrf = login(client, alice)
        sheet = review(client, csrf, frm="NGN", to="GBP", amount="50,000")
        assert sheet.status_code == 200
        data = confirm_data(csrf, sheet.text)

    # ...is refused once they're paused, as is every other way in.
    with TestClient(paused, follow_redirects=False) as client:
        csrf = login(client, alice)
        page = client.get("/fx")
        assert page.status_code == 200 and "Conversions are paused." in page.text
        assert re.search(r'<button type="submit"[^>]*\sdisabled>Review', page.text)
        q = client.get("/fx/quote", params={"from": "NGN", "to": "GBP", "amount": "100"})
        assert q.json() == {"ok": False, "error": "Conversions are paused."}
        r = review(client, csrf, frm="NGN", to="GBP", amount="100")
        assert r.status_code == 503 and "Conversions are paused." in r.text
        done = client.post("/fx/confirm", data={**data, "csrf_token": csrf})
        assert done.status_code == 503 and "Conversions are paused." in done.text
        # Balances and history stay visible.
        assert client.get("/home").status_code == 200

    assert db.scalar(select(func.count()).select_from(Conversion)) == 0
    assert wallet_balance(db, alice, "NGN") == 10_000_000
    assert wallet_balance(db, alice, "GBP") == 0
