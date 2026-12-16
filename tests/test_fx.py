"""FX rates: fetch parsing, storage, lazy refresh with fallback, staleness, quote maths."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select

from bashey import fx
from bashey.models import FxRate
from bashey.money import AmountError, format_money, parse_amount

from .conftest import needs_db

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
# Per 1 NGN. ₦1,500 per $1, ₦2,000 per £1, ₦1,600 per €1 (exact in decimal).
PER_NGN = {
    "USD": Decimal("0.000666666666666"),
    "GBP": Decimal("0.0005"),
    "EUR": Decimal("0.000625"),
}


def rates(age=timedelta(0), per_ngn=None) -> fx.Rates:
    return fx.Rates(1, NOW - age, None, {"NGN": Decimal(1), **(per_ngn or PER_NGN)})


def api_payload(**overrides) -> bytes:
    body = (
        '{"result": "success", "base_code": "NGN", "time_last_update_unix": 1781568001,'
        ' "rates": {"NGN": 1, "USD": 0.000651234567891, "GBP": 0.0005123, "EUR": 0.000601,'
        ' "JPY": 0.1}}'
    )
    for k, v in overrides.items():
        body = body.replace(k, v)
    return body.encode()


# --------------------------------------------------------------------------- pure maths


def test_money_formatting_and_parsing_per_currency():
    assert format_money(982, "USD") == "$9.82"
    assert format_money(150_050, "NGN") == "₦1,500.50"
    assert format_money(-5, "GBP") == "−£0.05"
    assert format_money(100, "EUR", sign=True) == "+€1.00"
    assert parse_amount("$1,250.5", "USD") == 125_050
    assert parse_amount("20", "GBP") == 2_000
    with pytest.raises(AmountError, match="€100,000,000 limit"):
        parse_amount("100000000.01", "EUR")
    for bad in ("0", "-1", "1.234", "abc"):
        with pytest.raises(AmountError):
            parse_amount(bad, "USD")


def test_conversion_maths_and_rounding_down():
    r = rates()
    # ₦15,000 -> $10.00 at ₦1,500/$ (the rate is truncated to 12 places, so it lands just
    # under 10.00 and rounds DOWN to $9.99: never more than the money given).
    q = fx.quote(r, "NGN", "USD", 1_500_000, now=NOW)
    assert q.rate == Decimal("0.000666666666")
    assert q.to_amount == 999
    # Exact rates convert exactly.
    assert fx.quote(r, "NGN", "GBP", 2_000_000, now=NOW).to_amount == 1_000  # ₦20,000 -> £10
    assert fx.quote(r, "GBP", "NGN", 1_000, now=NOW).to_amount == 2_000_000  # £10 -> ₦20,000
    # Cross rate through NGN: £1 = ₦2,000 = €1.25
    q = fx.quote(r, "GBP", "EUR", 101, now=NOW)  # £1.01 -> €1.2625 -> €1.26 (down)
    assert q.rate == Decimal("1.25") and q.to_amount == 126
    # Rounding is always down, never to nearest.
    assert fx.convert_minor(199, "NGN", "GBP", Decimal("0.0005")) == 0  # 0.0995p -> 0
    assert fx.convert_minor(3_999, "NGN", "GBP", Decimal("0.0005")) == 1  # 1.9995p -> 1


def test_quote_rejections():
    r = rates()
    cases = [
        (("NGN", "NGN", 100), "same_currency"),
        (("NGN", "USD", 0), "bad_amount"),
        (("NGN", "USD", -5), "bad_amount"),
        (("NGN", "JPY", 100), "bad_currency"),
        (("NGN", "USD", 1), "too_small"),  # 1 kobo is 0.00066 cents
    ]
    for args, code in cases:
        with pytest.raises(fx.FxError) as exc:
            fx.quote(r, *args, now=NOW)
        assert exc.value.code == code, args
    with pytest.raises(fx.FxError) as exc:
        fx.quote(None, "NGN", "USD", 100_000, now=NOW)
    assert exc.value.code == "rate_missing"


def test_stale_rates_block_quotes_after_48h():
    assert fx.quote(rates(age=timedelta(hours=47, minutes=59)), "NGN", "USD", 100_000, now=NOW)
    with pytest.raises(fx.FxError) as exc:
        fx.quote(rates(age=timedelta(hours=48, seconds=1)), "NGN", "USD", 100_000, now=NOW)
    assert exc.value.code == "rate_stale" and "48 hours" in exc.value.message


def test_fetch_parses_decimals_not_floats(monkeypatch):
    monkeypatch.setattr(
        fx, "_http_get", lambda url, timeout: httpx.Response(200, content=api_payload())
    )
    got, updated = fx.fetch()
    assert got == {"USD": "0.000651234567891", "GBP": "0.0005123", "EUR": "0.000601"}
    assert updated == datetime.fromtimestamp(1781568001, UTC)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, content=b"oops"),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, content=api_payload(**{'"success"': '"error"'})),
        httpx.Response(200, content=api_payload(**{'"base_code": "NGN"': '"base_code": "USD"'})),
        httpx.Response(200, content=api_payload(**{'"GBP": 0.0005123,': ""})),
        httpx.Response(200, content=api_payload(**{"0.000601": "-1"})),
    ],
)
def test_fetch_rejects_bad_responses(monkeypatch, response):
    monkeypatch.setattr(fx, "_http_get", lambda url, timeout: response)
    with pytest.raises(fx.FxError):
        fx.fetch()


def test_rate_labels():
    assert fx.rate_label("NGN", "USD", Decimal("0.0008")) == "$1 = ₦1,250.00"
    assert fx.rate_label("USD", "NGN", Decimal("1250")) == "$1 = ₦1,250.00"
    assert fx.rate_label("GBP", "EUR", Decimal("1.25")) == "£1 = €1.2500"


def test_fetch_network_error(monkeypatch):
    def boom(url, timeout):
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(fx, "_http_get", boom)
    with pytest.raises(fx.FxError):
        fx.fetch()


# --------------------------------------------------------------------------- storage + refresh


def _count(db) -> int:
    return db.scalar(select(func.count()).select_from(FxRate))


def _api(monkeypatch, response=None, error=None):
    calls = []

    def get(url, timeout):
        calls.append(url)
        assert url == fx.API_URL and timeout.read == 10.0
        if error:
            raise error
        return response or httpx.Response(200, content=api_payload())

    monkeypatch.setattr(fx, "_http_get", get)
    return calls


@needs_db
def test_first_fetch_stores_rates(db, monkeypatch):
    calls = _api(monkeypatch)
    got = fx.refresh_if_due(db)
    assert len(calls) == 1 and _count(db) == 1
    assert got.per_ngn["USD"] == Decimal("0.000651234567891")
    stored = fx.latest(db)
    assert stored.id == got.id and stored.per_ngn == got.per_ngn


@needs_db
def test_fresh_rates_are_not_refetched(db, monkeypatch):
    fx.store(db, {"USD": "0.0006", "GBP": "0.0005", "EUR": "0.00055"}, None)
    calls = _api(monkeypatch)
    assert fx.refresh_if_due(db, now=datetime.now(UTC) + timedelta(hours=23)) is not None
    assert calls == [] and _count(db) == 1


@needs_db
def test_old_rates_are_refetched_after_24h(db, monkeypatch):
    old = fx.store(
        db,
        {"USD": "0.0006", "GBP": "0.0005", "EUR": "0.00055"},
        None,
        fetched_at=datetime.now(UTC) - timedelta(hours=25),
    )
    calls = _api(monkeypatch)
    got = fx.refresh_if_due(db)
    assert len(calls) == 1 and _count(db) == 2
    assert got.id != old.id and fx.latest(db).id == got.id


@needs_db
@pytest.mark.parametrize(
    "failure",
    [
        {"error": httpx.ConnectTimeout("timed out")},
        {"response": httpx.Response(503, content=b"down")},
    ],
)
def test_api_failure_falls_back_to_stored_rates(db, monkeypatch, failure):
    old = fx.store(
        db,
        {"USD": "0.0006", "GBP": "0.0005", "EUR": "0.00055"},
        None,
        fetched_at=datetime.now(UTC) - timedelta(hours=30),
    )
    calls = _api(monkeypatch, **failure)
    got = fx.refresh_if_due(db)
    assert len(calls) == 1
    assert got.id == old.id and _count(db) == 1  # kept, nothing stored
    # 30h old: still usable for conversions
    assert fx.quote(got, "NGN", "USD", 100_000).to_amount == 60


@needs_db
def test_api_failure_with_no_stored_rates(db, monkeypatch):
    _api(monkeypatch, error=httpx.ConnectError("no route"))
    assert fx.refresh_if_due(db) is None and _count(db) == 0


@needs_db
def test_stale_stored_rates_still_shown_but_block_conversion(db, monkeypatch):
    fx.store(
        db,
        {"USD": "0.0006", "GBP": "0.0005", "EUR": "0.00055"},
        None,
        fetched_at=datetime.now(UTC) - timedelta(hours=49),
    )
    _api(monkeypatch, error=httpx.ConnectTimeout("timed out"))
    got = fx.refresh_if_due(db)
    assert got is not None and got.is_stale()
    with pytest.raises(fx.FxError) as exc:
        fx.quote(got, "NGN", "USD", 100_000)
    assert exc.value.code == "rate_stale"
