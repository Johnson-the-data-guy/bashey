"""Pure tests: no database needed."""

import httpx
import pytest

from bashey import paystack
from bashey.config import ConfigError, load_settings
from bashey.money import AmountError, format_naira, parse_naira


@pytest.mark.parametrize(
    "raw,kobo",
    [
        ("1", 100),
        ("1500", 150_000),
        ("1,500.50", 150_050),
        ("0.01", 1),
        ("₦2,000", 200_000),
        ("10000000", 1_000_000_000),
        ("100000000", 10_000_000_000),  # exactly the ₦100m limit
    ],
)
def test_parse_naira(raw, kobo):
    assert parse_naira(raw) == kobo
    assert isinstance(parse_naira(raw), int)


@pytest.mark.parametrize(
    "raw", ["", "0", "0.00", "-5", "1.234", "abc", "1e3", "100000000.01", "1000000000", "NaN"]
)
def test_parse_naira_rejects(raw):
    with pytest.raises(AmountError):
        parse_naira(raw)


def test_limit_message_names_the_limit():
    with pytest.raises(AmountError, match="₦100,000,000 limit"):
        parse_naira("100000000.01")


def test_paystack_initialize_offers_card_only(monkeypatch):
    sent = {}

    def fake_post(url, *, headers, json, timeout):
        sent.update(url=url, body=json)
        return httpx.Response(
            200, json={"status": True, "data": {"authorization_url": "https://checkout/x"}}
        )

    monkeypatch.setattr(paystack.httpx, "post", fake_post)
    url = paystack.initialize(
        "sk_test_x",
        email="a@example.com",
        amount_kobo=150_000,
        reference="BSH-F-1",
        callback_url="http://testserver/fund/callback",
    )
    assert url == "https://checkout/x"
    assert sent["url"].endswith("/transaction/initialize")
    assert sent["body"]["channels"] == ["card"]
    assert sent["body"]["amount"] == 150_000 and sent["body"]["currency"] == "NGN"


def test_format_naira():
    assert format_naira(150_050) == "₦1,500.50"
    assert format_naira(5) == "₦0.05"
    assert format_naira(-100) == "−₦1.00"


def test_signature_check():
    body = b'{"event":"charge.success"}'
    import hashlib
    import hmac

    good = hmac.new(b"sk_test_x", body, hashlib.sha512).hexdigest()
    assert paystack.signature_valid("sk_test_x", body, good)
    assert not paystack.signature_valid("sk_test_x", body, "0" * 128)
    assert not paystack.signature_valid("sk_test_x", body + b" ", good)
    assert not paystack.signature_valid("sk_test_x", body, None)


def test_missing_config_refuses_to_start(monkeypatch, capsys):
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    monkeypatch.delenv("RELEASE")
    with pytest.raises(ConfigError):
        load_settings()
    assert "GOOGLE_CLIENT_SECRET" in capsys.readouterr().err


def test_missing_pin_pepper_stops_startup(monkeypatch, capsys):
    monkeypatch.delenv("PIN_PEPPER")
    with pytest.raises(ConfigError):
        load_settings()
    assert "PIN_PEPPER" in capsys.readouterr().err
    monkeypatch.setenv("PIN_PEPPER", "   ")
    with pytest.raises(ConfigError):
        load_settings()


def test_pin_pepper_must_be_long_and_not_the_secret_key(monkeypatch, capsys):
    monkeypatch.setenv("PIN_PEPPER", "too-short")
    with pytest.raises(ConfigError):
        load_settings()
    assert "at least 32" in capsys.readouterr().err
    import os

    monkeypatch.setenv("PIN_PEPPER", os.environ["SECRET_KEY"])
    with pytest.raises(ConfigError):
        load_settings()
    assert "different from SECRET_KEY" in capsys.readouterr().err


def test_web_refuses_to_start_without_pin_pepper(monkeypatch):
    """The real entry point: importing the app module with no PIN_PEPPER fails."""
    import importlib
    import sys

    monkeypatch.delenv("PIN_PEPPER")
    monkeypatch.delitem(sys.modules, "bashey.main", raising=False)
    with pytest.raises(ConfigError):
        importlib.import_module("bashey.main")


def test_session_limits_default_to_10_minutes_and_12_hours():
    s = load_settings()
    assert (s.session_idle_minutes, s.session_max_hours) == (10, 12)


def test_session_limits_from_env(monkeypatch, capsys):
    monkeypatch.setenv("SESSION_IDLE_MINUTES", "15")
    monkeypatch.setenv("SESSION_MAX_HOURS", "8")
    s = load_settings()
    assert (s.session_idle_minutes, s.session_max_hours) == (15, 8)
    monkeypatch.setenv("SESSION_IDLE_MINUTES", " ")  # blank means the default
    assert load_settings().session_idle_minutes == 10
    for name, bad in (
        ("SESSION_IDLE_MINUTES", "ten"),
        ("SESSION_IDLE_MINUTES", "1"),
        ("SESSION_IDLE_MINUTES", "-5"),
        ("SESSION_IDLE_MINUTES", "2.5"),
        ("SESSION_MAX_HOURS", "0"),
        ("SESSION_MAX_HOURS", "100000"),
    ):
        monkeypatch.setenv("SESSION_IDLE_MINUTES", "10")
        monkeypatch.setenv("SESSION_MAX_HOURS", "12")
        monkeypatch.setenv(name, bad)
        with pytest.raises(ConfigError):
            load_settings()
        assert f"{name} must be a whole number" in capsys.readouterr().err
    monkeypatch.setenv("SESSION_IDLE_MINUTES", "120")
    monkeypatch.setenv("SESSION_MAX_HOURS", "2")
    with pytest.raises(ConfigError):
        load_settings()
    assert "must be shorter than SESSION_MAX_HOURS" in capsys.readouterr().err


def test_brevo_key_needs_mail_from(monkeypatch):
    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test")
    monkeypatch.delenv("MAIL_FROM", raising=False)
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("MAIL_FROM", "not-an-address")
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("MAIL_FROM", "Bashey <alerts@example.com>")
    with pytest.raises(ConfigError):  # Reply-To needs SUPPORT_EMAIL
        load_settings()
    monkeypatch.setenv("SUPPORT_EMAIL", "Bashey Support <support@example.com>")
    assert load_settings().support_email == "support@example.com"


def test_support_email_optional_but_validated(monkeypatch):
    monkeypatch.delenv("SUPPORT_EMAIL", raising=False)
    assert load_settings().support_email is None
    monkeypatch.setenv("SUPPORT_EMAIL", "support")
    with pytest.raises(ConfigError):
        load_settings()


def test_support_mailto_never_has_full_account_number():
    from urllib.parse import unquote

    from bashey.support import support_mailto

    href = support_mailto("support@bashey.online", "0123456789")
    assert href.startswith("mailto:support@bashey.online?subject=")
    assert unquote(href.split("subject=", 1)[1]) == "Bashey support · account ****6789"
    assert "0123456789" not in unquote(href) and "012345" not in unquote(href)


def test_short_name_and_masking():
    from bashey.receipts import mask_account, short_name

    assert short_name("Ada Obi") == "Ada O."
    assert short_name("Johnson Ade Akin") == "Johnson A."
    assert short_name("Cher") == "Cher"
    assert mask_account("1234567890") == "****7890"


@pytest.mark.parametrize(
    "ua,label",
    [
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
            "Chrome on Windows",
        ),
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
            "Safari on iPhone",
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0",
            "Edge on Windows",
        ),
        (
            "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
            "Firefox on Linux",
        ),
        ("", "Unknown device"),
    ],
)
def test_device_label(ua, label):
    from bashey.useragent import describe

    assert describe(ua) == label
