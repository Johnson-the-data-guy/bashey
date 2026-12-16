"""Receipts, built on demand from the ledger tables (nothing is stored or written to disk).

One `Receipt` feeds the receipt page, the PDF and the alert emails, so they always agree.
Access rule: a transfer receipt is visible to its sender and recipient; a deposit receipt to
the account it credited; a conversion receipt to the user who converted. Anyone else gets None
(the route turns that into a 404).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .fx import rate_label
from .ledger import LAGOS
from .models import Account, Conversion, Funding, Transfer
from .money import CURRENCY_NAMES, format_money, format_naira


def mask_account(number: str | None) -> str:
    return f"****{number[-4:]}" if number else ""


def short_name(name: str) -> str:
    """'Ada Obi' -> 'Ada O.'; single names stay as they are."""
    parts = [p for p in (name or "").split() if p]
    if len(parts) < 2:
        return parts[0] if parts else "a Bashey user"
    return f"{parts[0]} {parts[-1][0].upper()}."


def lagos_time(dt: datetime) -> str:
    return dt.astimezone(LAGOS).strftime("%d %b %Y, %H:%M WAT")


@dataclass
class Receipt:
    kind: str  # "transfer" | "deposit" | "conversion"
    reference: str
    amount_kobo: int
    created_at: datetime
    from_name: str
    from_account: str  # masked, or "" for Paystack
    to_name: str
    to_account: str
    note: str
    status: str = "Completed"
    simulated: bool = False
    currency: str = "NGN"  # of amount_kobo (minor units)
    # Conversions only
    received: str = ""  # formatted target amount, e.g. "$10.00"
    rate: str = ""  # e.g. "$1 = ₦1,250.00"
    rate_time: str = ""  # when that rate was fetched, Lagos time

    @property
    def title(self) -> str:
        return {"transfer": "Transaction receipt", "conversion": "Conversion receipt"}.get(
            self.kind, "Deposit receipt"
        )

    @property
    def type_label(self) -> str:
        return {"transfer": "Transfer", "conversion": "Conversion"}.get(self.kind, "Deposit")

    @property
    def amount(self) -> str:
        return format_money(self.amount_kobo, self.currency)

    @property
    def when(self) -> str:
        return lagos_time(self.created_at)

    def rows(self) -> list[tuple[str, str]]:
        def party(name: str, acct: str) -> str:
            return f"{name} · {acct}" if acct else name

        if self.kind == "conversion":
            return [
                ("Transaction type", self.type_label),
                ("Reference", self.reference),
                ("Date and time", self.when),
                ("From", self.from_name),
                ("To", self.to_name),
                ("You converted", self.amount),
                ("You received", self.received),
                ("Rate", self.rate),
                ("Rate updated", self.rate_time),
                ("Fee", format_money(0, self.currency)),
            ]
        return [
            ("Transaction type", self.type_label),
            ("Reference", self.reference),
            ("Date and time", self.when),
            ("From", party(self.from_name, self.from_account)),
            ("To", party(self.to_name, self.to_account)),
            ("Note", self.note or "—"),
            ("Fee", format_naira(0)),
        ]


def for_transfer(db: Session, transfer: Transfer) -> Receipt:
    sender = db.get(Account, transfer.sender_account_id)
    recipient = db.get(Account, transfer.recipient_account_id)
    return Receipt(
        kind="transfer",
        reference=transfer.reference,
        amount_kobo=transfer.amount_kobo,
        created_at=transfer.created_at,
        from_name=sender.display_name,
        from_account=mask_account(sender.account_number),
        to_name=recipient.display_name,
        to_account=mask_account(recipient.account_number),
        note=transfer.note,
    )


def for_funding(db: Session, funding: Funding) -> Receipt:
    account = db.get(Account, funding.account_id)
    simulated = funding.provider == "simulated"
    return Receipt(
        kind="deposit",
        reference=funding.reference,
        amount_kobo=funding.amount_kobo,
        created_at=funding.credited_at or funding.created_at,
        from_name="Simulated funding" if simulated else "Paystack funding",
        from_account="",
        to_name=account.display_name,
        to_account=mask_account(account.account_number),
        note="",
        simulated=simulated,
    )


def for_conversion(db: Session, conversion: Conversion) -> Receipt:
    return Receipt(
        kind="conversion",
        reference=conversion.reference,
        amount_kobo=conversion.from_amount,
        currency=conversion.from_currency,
        created_at=conversion.created_at,
        from_name=f"{CURRENCY_NAMES[conversion.from_currency]} wallet ({conversion.from_currency})",
        from_account="",
        to_name=f"{CURRENCY_NAMES[conversion.to_currency]} wallet ({conversion.to_currency})",
        to_account="",
        note="",
        received=format_money(conversion.to_amount, conversion.to_currency),
        rate=rate_label(conversion.from_currency, conversion.to_currency, conversion.rate),
        rate_time=lagos_time(conversion.rate_fetched_at),
    )


def load(db: Session, reference: str, account_id: uuid.UUID) -> Receipt | None:
    """The receipt for `reference`, only if `account_id` is a party to it."""
    if not reference or len(reference) > 100:
        return None
    transfer = db.scalar(
        select(Transfer).where(
            Transfer.reference == reference,
            or_(
                Transfer.sender_account_id == account_id,
                Transfer.recipient_account_id == account_id,
            ),
        )
    )
    if transfer is not None:
        return for_transfer(db, transfer)
    funding = db.scalar(
        select(Funding).where(
            Funding.reference == reference,
            Funding.account_id == account_id,
            Funding.status == "success",
        )
    )
    if funding is not None:
        return for_funding(db, funding)
    owner = select(Account.user_id).where(Account.id == account_id).scalar_subquery()
    conversion = db.scalar(
        select(Conversion).where(Conversion.reference == reference, Conversion.user_id == owner)
    )
    if conversion is not None:
        return for_conversion(db, conversion)
    return None
