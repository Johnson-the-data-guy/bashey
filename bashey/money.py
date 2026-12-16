"""Money parsing and formatting. Amounts are always int minor units (kobo, cents, pence);
Decimal is used only for parsing input and FX maths, never floats."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

MAX_AMOUNT_KOBO = 100_000_000 * 100  # ₦100m per operation; far from BIGINT limits

# Symbol, and minor units per major unit (all four use 2 decimal places).
CURRENCY_SYMBOLS = {"NGN": "₦", "USD": "$", "GBP": "£", "EUR": "€"}
MINOR_PER_MAJOR = {"NGN": 100, "USD": 100, "GBP": 100, "EUR": 100}
CURRENCY_NAMES = {"NGN": "Naira", "USD": "US dollar", "GBP": "British pound", "EUR": "Euro"}

_AMOUNT_RE = re.compile(r"^\d{1,9}(\.\d{1,2})?$")


class AmountError(ValueError):
    pass


def parse_naira(raw: str | None) -> int:
    """'1,500.50' -> 150050 kobo. Rejects negatives, zero, >2 decimals and silly sizes."""
    text = (raw or "").strip().replace(",", "").replace("₦", "").replace(" ", "")
    if not _AMOUNT_RE.match(text):
        raise AmountError("Enter an amount like 1500 or 1500.50")
    try:
        kobo = int((Decimal(text) * 100).to_integral_exact())
    except InvalidOperation as exc:  # pragma: no cover - regex already guards this
        raise AmountError("Enter a valid amount") from exc
    return validate_kobo(kobo)


def validate_kobo(kobo: int) -> int:
    if not isinstance(kobo, int) or isinstance(kobo, bool):
        raise AmountError("Amount must be a whole number of kobo")
    if kobo <= 0:
        raise AmountError("Amount must be more than ₦0")
    if kobo > MAX_AMOUNT_KOBO:
        raise AmountError(f"Amount is above the ₦{MAX_AMOUNT_KOBO // 100:,} limit")
    return kobo


def format_naira(kobo: int, *, sign: bool = False) -> str:
    """150050 -> '₦1,500.50'. With sign=True, positives get a leading '+'."""
    negative = kobo < 0
    whole, frac = divmod(abs(int(kobo)), 100)
    body = f"₦{whole:,}.{frac:02d}"
    if negative:
        return "−" + body
    return ("+" + body) if sign else body


def parse_amount(raw: str | None, currency: str) -> int:
    """'1,500.50' -> 150050 minor units of `currency`. Same rules as parse_naira."""
    if currency == "NGN":
        return parse_naira(raw)
    symbol = CURRENCY_SYMBOLS[currency]
    text = (raw or "").strip().replace(",", "").replace(symbol, "").replace(" ", "")
    if not _AMOUNT_RE.match(text):
        raise AmountError("Enter an amount like 150 or 150.50")
    minor = int((Decimal(text) * MINOR_PER_MAJOR[currency]).to_integral_exact())
    return validate_minor(minor, currency)


def validate_minor(minor: int, currency: str) -> int:
    """Like validate_kobo, for any currency. The per-operation cap is 100,000,000 major units."""
    if currency == "NGN":
        return validate_kobo(minor)
    if currency not in CURRENCY_SYMBOLS:
        raise AmountError("Unsupported currency")
    if not isinstance(minor, int) or isinstance(minor, bool):
        raise AmountError("Amount must be a whole number of minor units")
    symbol, per = CURRENCY_SYMBOLS[currency], MINOR_PER_MAJOR[currency]
    if minor <= 0:
        raise AmountError(f"Amount must be more than {symbol}0")
    if minor > MAX_AMOUNT_KOBO // 100 * per:
        raise AmountError(f"Amount is above the {symbol}{MAX_AMOUNT_KOBO // 100:,} limit")
    return minor


def format_money(minor: int, currency: str, *, sign: bool = False) -> str:
    """(982, 'USD') -> '$9.82'. Same shape as format_naira, for any supported currency."""
    per = MINOR_PER_MAJOR[currency]
    negative = minor < 0
    whole, frac = divmod(abs(int(minor)), per)
    body = f"{CURRENCY_SYMBOLS[currency]}{whole:,}.{frac:0{len(str(per)) - 1}d}"
    if negative:
        return "−" + body
    return ("+" + body) if sign else body
