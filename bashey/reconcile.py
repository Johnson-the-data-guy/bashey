"""Read-only books check:  python -m bashey.reconcile

Lists:
- every account whose balance_kobo differs from the sum of its own ledger rows;
- every ledger row whose currency differs from its account's currency;
- every conversion that doesn't balance: it must have exactly four rows (user debit of
  from_amount in from_currency from its from_account, FX house credit of the same, FX house
  debit of to_amount in to_currency, user credit of the same to its to_account), each
  currency's rows must net to zero, and both wallets must be the user's, in those currencies;
- every currency whose ledger rows (credits minus debits, over ALL accounts: users, FX houses,
  settlement) or whose account balances don't sum to zero. Every movement is balanced, so both
  totals are zero in healthy books.

It changes nothing. It needs only DATABASE_URL, opens its own connection with
default_transaction_read_only=on, runs every query in one REPEATABLE READ READ ONLY transaction
(one consistent snapshot while the app keeps running) and rolls it back. Postgres itself would
refuse any write.

Exit status: 0 = books balance, 1 = problems found (listed), 2 = couldn't run.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from .config import normalise_db_url
from .models import CURRENCIES
from .money import format_money

SIGNED = "CASE WHEN l.direction = 'credit' THEN l.amount_kobo ELSE -l.amount_kobo END"

ACCOUNT_MISMATCHES = text(
    f"""
    SELECT a.account_number, a.display_name, a.currency, a.is_system, a.balance_kobo,
           COALESCE(SUM({SIGNED}), 0) AS ledger_sum
    FROM accounts a
    LEFT JOIN ledger_entries l ON l.account_id = a.id
    GROUP BY a.id
    HAVING a.balance_kobo <> COALESCE(SUM({SIGNED}), 0)
    ORDER BY a.currency, a.account_number
    """
)

WRONG_CURRENCY_ROWS = text(
    """
    SELECT l.id, a.account_number, a.currency AS account_currency, l.currency AS row_currency,
           l.direction, l.amount_kobo, l.created_at
    FROM ledger_entries l
    JOIN accounts a ON a.id = l.account_id
    WHERE l.currency <> a.currency
    ORDER BY l.created_at
    """
)

CONVERSION_PROBLEMS = text(
    f"""
    SELECT * FROM (
      SELECT c.reference, c.created_at, c.from_currency, c.to_currency,
             c.from_amount, c.to_amount,
             fa.account_number AS from_number,
             (fa.user_id = c.user_id AND fa.currency = c.from_currency) AS from_wallet_ok,
             (ta.user_id = c.user_id AND ta.currency = c.to_currency) AS to_wallet_ok,
             COUNT(l.id) AS row_count,
             COUNT(l.id) FILTER (
               WHERE l.account_id = c.from_account_id AND l.direction = 'debit'
                 AND l.amount_kobo = c.from_amount AND l.currency = c.from_currency
             ) AS user_debits,
             COUNT(l.id) FILTER (
               WHERE l.account_id = c.to_account_id AND l.direction = 'credit'
                 AND l.amount_kobo = c.to_amount AND l.currency = c.to_currency
             ) AS user_credits,
             COUNT(l.id) FILTER (
               WHERE l.account_id <> c.from_account_id AND l.direction = 'credit'
                 AND l.amount_kobo = c.from_amount AND l.currency = c.from_currency
             ) AS house_credits,
             COUNT(l.id) FILTER (
               WHERE l.account_id <> c.to_account_id AND l.direction = 'debit'
                 AND l.amount_kobo = c.to_amount AND l.currency = c.to_currency
             ) AS house_debits,
             COALESCE(SUM({SIGNED}) FILTER (WHERE l.currency = c.from_currency), 0) AS from_net,
             COALESCE(SUM({SIGNED}) FILTER (WHERE l.currency = c.to_currency), 0) AS to_net,
             COUNT(l.id) FILTER (
               WHERE l.currency NOT IN (c.from_currency, c.to_currency)
             ) AS other_rows
      FROM conversions c
      JOIN accounts fa ON fa.id = c.from_account_id
      JOIN accounts ta ON ta.id = c.to_account_id
      LEFT JOIN ledger_entries l ON l.conversion_id = c.id
      GROUP BY c.id, fa.id, ta.id
    ) x
    WHERE NOT (row_count = 4 AND user_debits = 1 AND user_credits = 1 AND house_credits = 1
               AND house_debits = 1 AND from_net = 0 AND to_net = 0 AND other_rows = 0
               AND from_wallet_ok AND to_wallet_ok)
    ORDER BY created_at
    """
)

LEDGER_TOTALS = text(
    f"SELECT l.currency, COALESCE(SUM({SIGNED}), 0) FROM ledger_entries l GROUP BY l.currency"
)
BALANCE_TOTALS = text("SELECT currency, SUM(balance_kobo) FROM accounts GROUP BY currency")
COUNTS = text(
    "SELECT (SELECT COUNT(*) FROM accounts), (SELECT COUNT(*) FROM conversions), "
    "(SELECT COUNT(*) FROM ledger_entries)"
)


@dataclass
class Report:
    accounts_checked: int = 0
    conversions_checked: int = 0
    ledger_rows_checked: int = 0
    account_mismatches: list = field(default_factory=list)
    wrong_currency_rows: list = field(default_factory=list)
    conversion_problems: list = field(default_factory=list)
    currency_totals: dict = field(default_factory=dict)  # cur -> (ledger_total, balance_total)

    @property
    def unbalanced_currencies(self) -> list[str]:
        return [c for c, (led, bal) in self.currency_totals.items() if led != 0 or bal != 0]

    @property
    def ok(self) -> bool:
        return not (
            self.account_mismatches
            or self.wrong_currency_rows
            or self.conversion_problems
            or self.unbalanced_currencies
        )


def check(conn) -> Report:
    """Run every check with SELECTs only, on a Connection or Session the caller owns."""
    r = Report()
    r.accounts_checked, r.conversions_checked, r.ledger_rows_checked = conn.execute(COUNTS).one()
    r.account_mismatches = list(conn.execute(ACCOUNT_MISMATCHES))
    r.wrong_currency_rows = list(conn.execute(WRONG_CURRENCY_ROWS))
    r.conversion_problems = list(conn.execute(CONVERSION_PROBLEMS))
    ledger = dict(conn.execute(LEDGER_TOTALS).all())
    balances = dict(conn.execute(BALANCE_TOTALS).all())
    for cur in sorted(set(CURRENCIES) | set(ledger) | set(balances)):
        r.currency_totals[cur] = (int(ledger.get(cur) or 0), int(balances.get(cur) or 0))
    return r


def _money(minor: int, cur: str, sign: bool = False) -> str:
    """Balances plain, differences and nets signed (+/−); zero never signed."""
    try:
        return format_money(minor, cur, sign=sign and minor != 0)
    except Exception:  # an unknown currency is itself a finding; still print the number
        return f"{minor} {cur} minor units"


def conversion_faults(row) -> list[str]:
    f, t = row.from_currency, row.to_currency
    faults = []
    if row.row_count != 4:
        faults.append(f"{row.row_count} ledger rows, expected 4")
    if row.user_debits != 1:
        faults.append(f"user {f} wallet debited {row.user_debits} time(s) for the full amount")
    if row.user_credits != 1:
        faults.append(f"user {t} wallet credited {row.user_credits} time(s) for the full amount")
    if row.house_credits != 1:
        faults.append(f"FX house {f} credited {row.house_credits} time(s)")
    if row.house_debits != 1:
        faults.append(f"FX house {t} debited {row.house_debits} time(s)")
    if row.from_net:
        faults.append(f"{f} rows net {_money(row.from_net, f, True)} (money created or lost)")
    if row.to_net:
        faults.append(f"{t} rows net {_money(row.to_net, t, True)} (money created or lost)")
    if row.other_rows:
        faults.append(f"{row.other_rows} row(s) in a third currency")
    if not row.from_wallet_ok:
        faults.append(f"from_account is not the user's {f} wallet")
    if not row.to_wallet_ok:
        faults.append(f"to_account is not the user's {t} wallet")
    return faults


def render(r: Report, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    out = [f"Bashey reconciliation, read-only, {now:%Y-%m-%d %H:%M:%S} UTC", ""]

    out.append(
        f"Accounts: {r.accounts_checked} checked, "
        f"{len(r.account_mismatches)} where balance != ledger sum"
    )
    for a in r.account_mismatches:
        kind = "system" if a.is_system else "user"
        diff = a.balance_kobo - a.ledger_sum
        out.append(
            f"  {a.currency} {a.account_number} ({kind}) {a.display_name}: "
            f"balance {_money(a.balance_kobo, a.currency)}, "
            f"ledger {_money(a.ledger_sum, a.currency)}, "
            f"difference {_money(diff, a.currency, True)}"
        )

    out.append("")
    out.append(
        f"Ledger rows: {r.ledger_rows_checked} checked, "
        f"{len(r.wrong_currency_rows)} in a currency other than their account's"
    )
    for row in r.wrong_currency_rows:
        out.append(
            f"  row {row.id} on {row.account_currency} account {row.account_number}: "
            f"{row.direction} {row.amount_kobo} {row.row_currency} minor units, {row.created_at}"
        )

    out.append("")
    out.append(
        f"Conversions: {r.conversions_checked} checked, {len(r.conversion_problems)} not balanced"
    )
    for c in r.conversion_problems:
        out.append(
            f"  {c.reference} {c.created_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC "
            f"{_money(c.from_amount, c.from_currency)} {c.from_currency} -> "
            f"{_money(c.to_amount, c.to_currency)} {c.to_currency}, "
            f"from wallet {c.from_number}"
        )
        for fault in conversion_faults(c):
            out.append(f"      - {fault}")

    out.append("")
    out.append("Per currency, over all accounts (users, FX houses, settlement); both must be 0:")
    for cur, (led, bal) in r.currency_totals.items():
        flag = "" if led == 0 and bal == 0 else "   <-- NOT BALANCED"
        out.append(
            f"  {cur}: ledger rows net {_money(led, cur, True)}, "
            f"balances sum {_money(bal, cur, True)}{flag}"
        )

    out.append("")
    out.append("RESULT: books balance." if r.ok else "RESULT: PROBLEMS FOUND (listed above).")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        print("[bashey] reconcile: DATABASE_URL is not set", file=sys.stderr)
        return 2
    engine = create_engine(
        normalise_db_url(url),
        poolclass=NullPool,
        connect_args={
            "connect_timeout": 10,
            "application_name": "bashey-reconcile",
            "options": "-c default_transaction_read_only=on -c statement_timeout=120000",
        },
    )
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            report = check(conn)
            conn.rollback()
    except Exception as exc:
        print(f"[bashey] reconcile could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    print(render(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
