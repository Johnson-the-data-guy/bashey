"""Naira <-> kobo conversion. Kobo is always an int; Decimal is used only for parsing input."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

MAX_AMOUNT_KOBO = 10_000_000 * 100  # ₦10m per operation: plenty for a demo, far from BIGINT limits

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
        raise AmountError("Amount is above the ₦10,000,000 limit")
    return kobo


def format_naira(kobo: int, *, sign: bool = False) -> str:
    """150050 -> '₦1,500.50'. With sign=True, positives get a leading '+'."""
    negative = kobo < 0
    whole, frac = divmod(abs(int(kobo)), 100)
    body = f"₦{whole:,}.{frac:02d}"
    if negative:
        return "−" + body
    return ("+" + body) if sign else body
