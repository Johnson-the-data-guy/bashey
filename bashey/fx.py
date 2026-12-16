"""FX rates (test mode): fetch, store, check staleness, and quote conversions.

Rates come from https://open.er-api.com/v6/latest/NGN (no key) and are stored one row per fetch
in `fx_rates` as decimal strings: units of each currency per 1 NGN. They are fetched lazily:
- rates older than REFRESH_AFTER (24h) are refetched (10 s timeout); if that fails, the stored
  rates are kept;
- rates older than STALE_AFTER (48h) are still shown, but conversions are refused (fail closed).

All maths is Decimal; converted amounts are rounded DOWN to the minor unit, so a conversion can
never create money.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation

import httpx
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .models import FOREIGN_CURRENCIES, FxRate
from .money import CURRENCY_SYMBOLS, MINOR_PER_MAJOR

log = logging.getLogger("bashey.fx")

API_URL = "https://open.er-api.com/v6/latest/NGN"
CREDIT_URL = "https://www.exchangerate-api.com"
TIMEOUT = httpx.Timeout(10.0)
REFRESH_AFTER = timedelta(hours=24)
STALE_AFTER = timedelta(hours=48)
RATE_PLACES = Decimal("0.000000000001")  # matches conversions.rate NUMERIC(28, 12)
_REFRESH_LOCK = 0x42534846_58524154  # pg advisory lock key: one refresh at a time
_http_get = httpx.get  # the one network call; the test suite replaces it so it never hits the API


class FxError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Rates:
    id: int
    fetched_at: datetime
    provider_updated_at: datetime | None
    per_ngn: dict[str, Decimal]  # units of currency per 1 NGN; NGN itself is 1

    def age(self, now: datetime | None = None) -> timedelta:
        return (now or datetime.now(UTC)) - self.fetched_at

    def is_stale(self, now: datetime | None = None) -> bool:
        return self.age(now) > STALE_AFTER

    def rate(self, from_currency: str, to_currency: str) -> Decimal:
        """Units of to_currency per 1 unit of from_currency, rounded down to 12 places."""
        try:
            raw = self.per_ngn[to_currency] / self.per_ngn[from_currency]
        except KeyError as exc:
            raise FxError("rate_missing", "We don't have a rate for that currency") from exc
        return raw.quantize(RATE_PLACES, rounding=ROUND_DOWN)

    def naira_per(self, currency: str) -> Decimal:
        """₦ for 1 unit of `currency` (display only)."""
        return Decimal(1) / self.per_ngn[currency]


def rate_label(from_currency: str, to_currency: str, rate: Decimal) -> str:
    """Human rate, always '1 foreign unit = X': '$1 = ₦1,250.00', '£1 = €1.2500'.

    Display only: amounts are always computed from the stored `rate`, never from this text.
    """
    sym = CURRENCY_SYMBOLS
    if from_currency == "NGN":  # show ₦ per 1 unit of the target instead of a tiny number
        return f"{sym[to_currency]}1 = ₦{Decimal(1) / rate:,.2f}"
    places = 2 if to_currency == "NGN" else 4
    return f"{sym[from_currency]}1 = {sym[to_currency]}{rate:,.{places}f}"


def _from_row(row: FxRate) -> Rates:
    per_ngn = {"NGN": Decimal(1)}
    per_ngn.update({cur: Decimal(val) for cur, val in row.rates.items()})
    return Rates(row.id, row.fetched_at, row.provider_updated_at, per_ngn)


def latest(db: Session) -> Rates | None:
    row = db.scalar(select(FxRate).order_by(FxRate.fetched_at.desc(), FxRate.id.desc()).limit(1))
    return _from_row(row) if row is not None else None


def by_id(db: Session, rate_id: int) -> Rates | None:
    row = db.get(FxRate, rate_id)
    return _from_row(row) if row is not None else None


# --------------------------------------------------------------------------- fetching


def fetch() -> tuple[dict[str, str], datetime | None]:
    """Call the API. Returns ({currency: rate-per-NGN as a string}, provider update time).

    Raises FxError on any network, HTTP or payload problem. Floats never appear: the JSON is
    parsed with Decimal.
    """
    try:
        resp = _http_get(API_URL, timeout=TIMEOUT)
        body = json.loads(resp.content, parse_float=Decimal, parse_int=Decimal)
    except (httpx.HTTPError, ValueError) as exc:
        raise FxError("fetch_failed", "Rates service unreachable") from exc
    if resp.status_code != 200 or not isinstance(body, dict) or body.get("result") != "success":
        raise FxError("fetch_failed", f"Rates service error ({resp.status_code})")
    if body.get("base_code") != "NGN" or not isinstance(body.get("rates"), dict):
        raise FxError("fetch_failed", "Unexpected rates payload")
    rates: dict[str, str] = {}
    for cur in FOREIGN_CURRENCIES:
        value = body["rates"].get(cur)
        try:
            ok = isinstance(value, Decimal) and value.is_finite() and value > 0
        except InvalidOperation:  # pragma: no cover - defensive
            ok = False
        if not ok:
            raise FxError("fetch_failed", f"Missing or bad rate for {cur}")
        rates[cur] = str(value)
    updated = body.get("time_last_update_unix")
    provider_updated_at = (
        datetime.fromtimestamp(int(updated), UTC) if isinstance(updated, Decimal) else None
    )
    return rates, provider_updated_at


def store(
    db: Session,
    rates: dict[str, str],
    provider_updated_at: datetime | None,
    *,
    fetched_at: datetime | None = None,
) -> Rates:
    row = FxRate(
        base="NGN",
        rates=rates,
        provider_updated_at=provider_updated_at,
        fetched_at=fetched_at or datetime.now(UTC),
    )
    db.add(row)
    db.commit()
    return _from_row(row)


def refresh_if_due(db: Session, *, now: datetime | None = None) -> Rates | None:
    """Fetch new rates if the newest stored ones are over 24h old (or there are none).

    Returns the newest rates afterwards. A failed fetch is logged and the stored rates are kept.
    Only one process refreshes at a time (advisory lock); others keep the stored rates.
    """
    now = now or datetime.now(UTC)
    current = latest(db)
    if current is not None and current.age(now) < REFRESH_AFTER:
        db.commit()
        return current
    try:
        got_lock = db.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _REFRESH_LOCK})
        if not got_lock:
            db.commit()
            return current
        current = latest(db)  # another process may have just refreshed
        if current is not None and current.age(now) < REFRESH_AFTER:
            db.commit()
            return current
        try:
            rates, provider_updated_at = fetch()
        except FxError as exc:
            db.commit()
            log.warning(
                "fx rate fetch failed, keeping stored rates",
                extra={"error": exc.message, "has_rates": current is not None},
            )
            return current
        fresh = store(db, rates, provider_updated_at)  # commits, releasing the lock
        log.info("fx rates refreshed", extra={"rates_id": fresh.id})
        return fresh
    except Exception:
        db.rollback()
        raise


def refresh_in_background(database_url: str) -> None:
    """For BackgroundTasks: runs after the response, never raises."""
    from .db import get_sessionmaker

    try:
        with get_sessionmaker(database_url)() as db:
            refresh_if_due(db)
    except Exception:
        log.exception("fx background refresh failed")


# --------------------------------------------------------------------------- quotes


@dataclass(frozen=True)
class Quote:
    from_currency: str
    to_currency: str
    from_amount: int  # minor units
    to_amount: int  # minor units, rounded down
    rate: Decimal  # to-units per 1 from-unit
    rates_id: int
    rate_fetched_at: datetime


def convert_minor(from_amount: int, from_currency: str, to_currency: str, rate: Decimal) -> int:
    """Minor units of to_currency for `from_amount` minor units, rounded DOWN."""
    major = Decimal(from_amount) / MINOR_PER_MAJOR[from_currency]
    out = (major * rate * MINOR_PER_MAJOR[to_currency]).to_integral_value(rounding=ROUND_FLOOR)
    return int(out)


def quote(
    rates: Rates | None,
    from_currency: str,
    to_currency: str,
    from_amount: int,
    *,
    now: datetime | None = None,
) -> Quote:
    if from_currency not in MINOR_PER_MAJOR or to_currency not in MINOR_PER_MAJOR:
        raise FxError("bad_currency", "Choose NGN, USD, GBP or EUR")
    if from_currency == to_currency:
        raise FxError("same_currency", "Choose two different currencies")
    if from_amount <= 0:
        raise FxError("bad_amount", "Amount must be more than 0")
    if rates is None:
        raise FxError("rate_missing", "Exchange rates aren't available yet. Try again shortly.")
    if rates.is_stale(now):
        raise FxError(
            "rate_stale",
            "Exchange rates are more than 48 hours old, so conversions are paused until they "
            "update.",
        )
    rate = rates.rate(from_currency, to_currency)
    to_amount = convert_minor(from_amount, from_currency, to_currency, rate)
    if to_amount <= 0:
        raise FxError("too_small", "That amount is too small to convert")
    return Quote(
        from_currency, to_currency, from_amount, to_amount, rate, rates.id, rates.fetched_at
    )
