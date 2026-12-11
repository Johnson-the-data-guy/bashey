"""The "Help & support" mailto link, shared by the web pages and the sign-in alert.

The subject names the account by its last four digits only, never the full number:
"Bashey support · account ****1234".
"""

from __future__ import annotations

from email.utils import parseaddr
from urllib.parse import quote


def support_address(raw: str | None) -> str | None:
    """SUPPORT_EMAIL may be "support@example.com" or "Bashey Support <support@example.com>".
    Returns the bare address, or None if unset. Raises ValueError if set but not an address."""
    raw = (raw or "").strip()
    if not raw:
        return None
    _, addr = parseaddr(raw)
    if "@" not in addr or any(c in addr for c in "?&# "):
        raise ValueError("SUPPORT_EMAIL must be an email address")
    return addr


def support_subject(account_number: str | None) -> str:
    if not account_number:
        return "Bashey support"
    return f"Bashey support · account ****{account_number[-4:]}"


def support_mailto(address: str, account_number: str | None) -> str:
    return f"mailto:{address}?subject={quote(support_subject(account_number), safe='')}"
