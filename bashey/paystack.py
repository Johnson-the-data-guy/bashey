"""Paystack TEST mode client: initialize -> redirect -> verify, and webhook signatures.

Verify is used only to show status to the user after redirect. The balance is credited ONLY
by the signed webhook (see web.py and ledger.credit_funding).
"""

from __future__ import annotations

import hashlib
import hmac

import httpx

API = "https://api.paystack.co"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class PaystackError(RuntimeError):
    pass


def _headers(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}


def initialize(
    secret: str, *, email: str, amount_kobo: int, reference: str, callback_url: str
) -> str:
    """Start a transaction; returns the checkout URL to redirect the user to."""
    try:
        resp = httpx.post(
            f"{API}/transaction/initialize",
            headers=_headers(secret),
            json={
                "email": email,
                "amount": amount_kobo,
                "reference": reference,
                "currency": "NGN",
                "callback_url": callback_url,
                "channels": ["card"],  # checkout offers card payment only
            },
            timeout=TIMEOUT,
        )
        body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise PaystackError("Paystack is unreachable") from exc
    if resp.status_code != 200 or not body.get("status"):
        raise PaystackError(f"Paystack initialize failed ({resp.status_code})")
    return body["data"]["authorization_url"]


def verify(secret: str, reference: str) -> str | None:
    """Returns Paystack's status for the reference ('success', 'abandoned', ...) or None."""
    try:
        resp = httpx.get(
            f"{API}/transaction/verify/{reference}", headers=_headers(secret), timeout=TIMEOUT
        )
        body = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    if resp.status_code != 200 or not body.get("status"):
        return None
    return (body.get("data") or {}).get("status")


def signature_valid(secret: str, raw_body: bytes, header: str | None) -> bool:
    """x-paystack-signature = hex HMAC-SHA512(secret key, raw request body)."""
    if not header:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, header.strip().lower())
