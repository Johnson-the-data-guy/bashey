"""Pages and form handlers. Server-rendered with Jinja2.

Every state-changing form carries the session's CSRF token. Every query that reads money data
is scoped to the signed-in user's own account.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from . import fx, google_oauth, ledger, paystack, receipts, useragent
from . import pin as pins
from . import sessions as sess
from .config import Settings
from .db import get_sessionmaker, session_scope
from .jobs import Alert, dispatch_alerts
from .ledger import LAGOS, TransferError
from .models import (
    CURRENCIES,
    FOREIGN_CURRENCIES,
    Account,
    Conversion,
    Funding,
    LoginEvent,
    Transfer,
    User,
    WebSession,
)
from .money import (
    CURRENCY_SYMBOLS,
    MAX_AMOUNT_KOBO,
    AmountError,
    format_money,
    format_naira,
    parse_amount,
    parse_naira,
)
from .pdf import render_receipt_pdf
from .support import support_mailto

log = logging.getLogger("bashey.web")
ROOT = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(ROOT / "templates"))
router = APIRouter()


# --------------------------------------------------------------------------- template helpers


def _local(dt: datetime) -> datetime:
    return dt.astimezone(LAGOS)


def fmt_time(dt: datetime) -> str:
    local, now = _local(dt), datetime.now(LAGOS)
    if local.date() == now.date():
        return "Today, " + local.strftime("%H:%M")
    if (now.date() - local.date()).days == 1:
        return "Yesterday, " + local.strftime("%H:%M")
    return local.strftime("%d %b, %H:%M")


def fmt_full_time(dt: datetime) -> str:
    return _local(dt).strftime("%d %b %Y, %H:%M:%S WAT")


def initials(name: str) -> str:
    parts = [p for p in (name or "").split() if p]
    return ("".join(p[0] for p in parts[:2]) or "?").upper()


def first_name(name: str) -> str:
    return (name or "there").split()[0]


def day_label(dt: datetime) -> str:
    local, today = _local(dt).date(), datetime.now(LAGOS).date()
    if local == today:
        return "Today"
    if (today - local).days == 1:
        return "Yesterday"
    return f"{local.day} {local:%b}" + ("" if local.year == today.year else f" {local.year}")


templates.env.filters.update(
    naira=format_naira,
    money=format_money,
    when=fmt_time,
    when_full=fmt_full_time,
    initials=initials,
    first_name=first_name,
    mask=receipts.mask_account,
    clock=lambda dt: f"{_local(dt):%H:%M}",
    lagos=receipts.lagos_time,
)


# --------------------------------------------------------------------------- request context


# Never count as the user doing something, whatever the client sends: the idle dialog's status
# check, and the sign-out it does when time runs out.
PASSIVE_PATHS = ("/session/status", "/session/timeout")


class LoginRequired(Exception):
    """Not signed in. `ended` says why a session just ended (sessions.ENDED_*), if one did."""

    def __init__(self, ended: str | None = None):
        super().__init__(ended)
        self.ended = ended


@dataclass
class Ctx:
    request: Request
    settings: Settings
    db: Session
    session: WebSession | None
    user: User | None
    account: Account | None
    ended: str | None = None  # a session just ended: sessions.ENDED_IDLE / ENDED_LIMIT


def get_db(request: Request):
    yield from session_scope(request.app.state.settings.database_url)


def current(request: Request, db: Session = Depends(get_db)) -> Ctx:
    settings: Settings = request.app.state.settings
    row, ended = sess.load(db, settings, request.cookies.get(sess.COOKIE_NAME))
    if row is not None:
        passive = sess.is_passive(request) or request.url.path in PASSIVE_PATHS
        sess.touch(db, row, passive=passive)
    user = account = None
    if row is not None and row.user_id is not None:
        user = db.get(User, row.user_id)
        account = ledger.account_for_user(db, row.user_id) if user else None
    db.commit()  # end the read transaction; services open their own
    return Ctx(request, settings, db, row, user, account, ended)


def signed_in(ctx: Ctx = Depends(current)) -> Ctx:
    if ctx.user is None or ctx.account is None:
        raise LoginRequired(ctx.ended)
    return ctx


def check_csrf(ctx: Ctx, token: str | None) -> None:
    if not sess.csrf_ok(ctx.session, token):
        raise HTTPException(403, "This form expired. Go back, refresh the page and try again.")


def queue_alerts(settings: Settings, background: BackgroundTasks, alerts: list[Alert]) -> None:
    """With Redis: enqueue now (fast). Without: send inline after the response is sent."""
    kwargs = dict(database_url=settings.database_url, redis_url=settings.redis_url)
    if settings.redis_url:
        dispatch_alerts(alerts, **kwargs)
    else:
        background.add_task(dispatch_alerts, alerts, **kwargs)


def render(ctx: Ctx, name: str, status_code: int = 200, **context) -> Response:
    base = {
        "user": ctx.user,
        "account": ctx.account,
        "csrf_token": ctx.session.csrf_token if ctx.session else "",
        "paystack_enabled": ctx.settings.paystack_enabled,
        "nonce": ctx.request.state.csp_nonce,
        "session_clock": session_clock(ctx) if ctx.user else None,
        "support_href": (
            support_mailto(
                ctx.settings.support_email, ctx.account.account_number if ctx.account else None
            )
            if ctx.settings.support_email
            else None
        ),
    }
    return templates.TemplateResponse(
        ctx.request, name, {**base, **context}, status_code=status_code
    )


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def session_clock(ctx: Ctx) -> dict | None:
    """For the idle warning in app.js, as epoch milliseconds: when the session ends if nothing
    more happens, its hard 12-hour end, and the server's clock (the browser's may be off)."""
    row = ctx.session
    ends = sess.ends_at(ctx.settings, row) if row is not None else None
    if ends is None:
        return None
    return {
        "ends_at": _ms(ends),
        "hard_at": _ms(sess.hard_end(ctx.settings, row)),
        "now": _ms(datetime.now(UTC)),
        "idle_minutes": ctx.settings.session_idle_minutes,
        "max_hours": ctx.settings.session_max_hours,
    }


def render_error(request: Request, status_code: int, message: str) -> Response:
    titles = {404: "Page not found", 403: "Not allowed", 405: "Not allowed"}
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "user": None,
            "account": None,
            "csrf_token": "",
            "nonce": getattr(request.state, "csp_nonce", ""),
            "code": status_code,
            "title": titles.get(status_code, "Something went wrong"),
            "message": message if status_code < 500 else "Something went wrong on our side.",
            "request_id": getattr(request.state, "request_id", ""),
        },
        status_code=status_code,
    )


# --------------------------------------------------------------------------- landing + auth


@router.get("/")
def landing(
    ctx: Ctx = Depends(current),
    error: str | None = None,
    signed_out: str | None = Query(None, max_length=10),
):
    if ctx.user is not None:
        return RedirectResponse("/home", status_code=303)
    messages = {
        "login": "Google sign-in didn't complete. Please try again.",
        "state": "That sign-in link expired. Please try again.",
    }
    response = render(
        ctx,
        "landing.html",
        error=messages.get(error or ""),
        notice=signed_out_message(ctx.settings, signed_out or ctx.ended),
    )
    if ctx.ended:
        sess.clear_cookie(response, ctx.settings)
    return response


def signed_out_message(settings: Settings, ended: str | None) -> str | None:
    if ended == sess.ENDED_IDLE:
        n = settings.session_idle_minutes
        return f"You were signed out after {n} minutes of inactivity"
    if ended == sess.ENDED_LIMIT:
        h = settings.session_max_hours
        hours = f"{h} hour{'' if h == 1 else 's'}"
        return f"For your security, you're signed out {hours} after signing in. Sign in again."
    return None


# Where a flow may send the user back to (after setting a PIN or signing in again): local
# paths under these prefixes only, never another site.
NEXT_PREFIXES = ("/send", "/fx", "/pin")


def safe_next(raw: str | None) -> str | None:
    """`raw` if it is a local path under NEXT_PREFIXES, else None (no open redirects)."""
    if not raw or len(raw) > 300 or "\\" in raw or any(ord(c) < 32 for c in raw):
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc or not raw.startswith("/") or raw.startswith("//"):
        return None
    if not any(parts.path == p or parts.path.startswith(p + "/") for p in NEXT_PREFIXES):
        return None
    return raw


@router.get("/auth/google/login")
def google_login(ctx: Ctx = Depends(current), next: str | None = Query(None, max_length=300)):  # noqa: A002
    url, state, verifier = google_oauth.start(ctx.settings)
    if secrets.randbelow(20) == 0:
        sess.purge_expired(ctx.db, ctx.settings)  # cheap housekeeping, ~5% of logins
    data = {"oauth_state": state, "pkce": verifier}
    if safe_next(next):
        data["next"] = safe_next(next)
    token, _ = sess.create(ctx.db, ctx.settings, user_id=None, data=data)
    response = RedirectResponse(url, status_code=302)
    sess.set_cookie(response, ctx.settings, token, login=False)
    return response


@router.get("/auth/google/callback")
def google_callback(
    background: BackgroundTasks,
    ctx: Ctx = Depends(current),
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    data = ctx.session.data if ctx.session else {}
    expected = data.get("oauth_state")
    if error or not code:
        return RedirectResponse("/?error=login", status_code=303)
    if not (expected and state and hmac.compare_digest(expected, state)):
        return RedirectResponse("/?error=state", status_code=303)
    try:
        info = google_oauth.finish(ctx.settings, code=code, code_verifier=data["pkce"])
    except google_oauth.GoogleLoginError:
        log.warning("google login failed")
        return RedirectResponse("/?error=login", status_code=303)

    user = ledger.get_or_create_user(
        ctx.db,
        google_sub=str(info["sub"]),
        email=info["email"],
        name=(info.get("name") or info["email"].split("@")[0])[:200],
        avatar_url=(info.get("picture") or None),
    )
    # New session id on login (no session fixation); the pre-login session is thrown away.
    sess.destroy(ctx.db, ctx.session)
    token, _ = sess.create(ctx.db, ctx.settings, user_id=user.id)
    event = LoginEvent(
        user_id=user.id, device=useragent.describe(ctx.request.headers.get("user-agent"))
    )
    ctx.db.add(event)
    ctx.db.commit()
    queue_alerts(ctx.settings, background, [("signin", event.id, user.id)])
    response = RedirectResponse(safe_next(data.get("next")) or "/home", status_code=303)
    sess.set_cookie(response, ctx.settings, token, login=True)
    return response


@router.post("/logout")
def logout(ctx: Ctx = Depends(current), csrf_token: str = Form("")):
    check_csrf(ctx, csrf_token)
    sess.destroy(ctx.db, ctx.session)
    response = RedirectResponse("/", status_code=303)
    sess.clear_cookie(response, ctx.settings)
    return response


# --------------------------------------------------------------------------- home + activity


@router.get("/home")
def home(background: BackgroundTasks, ctx: Ctx = Depends(signed_in)):
    money_in, money_out = ledger.month_totals(ctx.db, ctx.account.id)
    progress = ledger.setup_progress(ctx.db, ctx.account.id)
    recent = ledger.activity(ctx.db, ctx.account.id, limit=5)
    ctx.db.commit()
    rates = _fx_rates(ctx, background)
    balances = _balances(ctx)
    biggest = max(money_in, money_out, 1)
    return render(
        ctx,
        "home.html",
        tab="home",
        rates=_rates_card(rates),
        foreign=[(cur, balances[cur]) for cur in FOREIGN_CURRENCIES if balances[cur]],
        recent=recent,
        progress=progress,
        money_in=money_in,
        money_out=money_out,
        in_pct=round(money_in * 100 / biggest),
        out_pct=round(money_out * 100 / biggest),
        month=datetime.now(LAGOS).strftime("%B"),
    )


PAGE_SIZE = 30


@router.get("/activity")
def activity(
    ctx: Ctx = Depends(signed_in), page: int = Query(1, ge=1, le=1000), type: str = Query("all")
):  # noqa: A002 - the query parameter is called "type"
    kind = type if type in ledger.ACTIVITY_FILTERS else "all"
    rows = ledger.activity(
        ctx.db, ctx.account.id, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE, kind=kind
    )
    ctx.db.commit()
    groups: list[tuple[str, list]] = []
    for row in rows[:PAGE_SIZE]:
        label = day_label(row.created_at)
        if not groups or groups[-1][0] != label:
            groups.append((label, []))
        groups[-1][1].append(row)
    return render(
        ctx,
        "activity.html",
        tab="activity",
        groups=groups,
        page=page,
        kind=kind,
        has_more=len(rows) > PAGE_SIZE,
    )


# --------------------------------------------------------------------------- receipts


def _receipt_or_404(ctx: Ctx, reference: str) -> receipts.Receipt:
    receipt = receipts.load(ctx.db, reference, ctx.account.id)
    ctx.db.commit()
    if receipt is None:  # unknown, pending, or someone else's: all look the same
        raise HTTPException(404, "We couldn't find that receipt.")
    return receipt


@router.get("/receipts/{reference}.pdf")
def receipt_pdf(reference: str, ctx: Ctx = Depends(signed_in)):
    receipt = _receipt_or_404(ctx, reference)
    body = render_receipt_pdf(receipt)  # built fresh each time; nothing touches the disk
    return Response(
        body,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="bashey-receipt-{receipt.reference}.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/receipts/{reference}")
def receipt_page(reference: str, ctx: Ctx = Depends(signed_in)):
    return render(ctx, "receipt.html", tab="activity", receipt=_receipt_or_404(ctx, reference))


# --------------------------------------------------------------------------- funding


def _fund_form(ctx: Ctx, error: str | None = None, amount: str = "", status_code: int = 200):
    return render(
        ctx,
        "fund.html",
        tab="home",
        error=error,
        amount=amount,
        status_code=status_code,
        max_naira=format_naira(MAX_AMOUNT_KOBO),
    )


@router.get("/fund")
def fund_page(ctx: Ctx = Depends(signed_in)):
    return _fund_form(ctx)


@router.post("/fund")
def fund_start(ctx: Ctx = Depends(signed_in), csrf_token: str = Form(""), amount: str = Form("")):
    check_csrf(ctx, csrf_token)
    if not ctx.settings.paystack_enabled:
        raise HTTPException(404, "Paystack isn't configured. Use simulate funding instead.")
    try:
        kobo = parse_naira(amount)
    except AmountError as exc:
        return _fund_form(ctx, str(exc), amount, 422)
    funding = ledger.create_funding(
        ctx.db, account_id=ctx.account.id, amount_kobo=kobo, provider="paystack"
    )
    try:
        url = paystack.initialize(
            ctx.settings.paystack_secret_key,
            email=ctx.user.email,
            amount_kobo=kobo,
            reference=funding.reference,
            callback_url=f"{ctx.settings.base_url}/fund/callback",
        )
    except paystack.PaystackError as exc:
        log.warning(
            "paystack initialize failed", extra={"reference": funding.reference, "error": str(exc)}
        )
        return _fund_form(ctx, "Couldn't reach Paystack. Please try again.", amount, 502)
    return RedirectResponse(url, status_code=303)


@router.post("/fund/simulate")
def fund_simulate(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    amount: str = Form(""),
):
    check_csrf(ctx, csrf_token)
    if ctx.settings.paystack_enabled:
        raise HTTPException(404, "Simulated funding is off while Paystack is configured.")
    try:
        kobo = parse_naira(amount)
    except AmountError as exc:
        return _fund_form(ctx, str(exc), amount, 422)
    funding = ledger.create_funding(
        ctx.db, account_id=ctx.account.id, amount_kobo=kobo, provider="simulated"
    )
    if ledger.credit_funding(ctx.db, reference=funding.reference, amount_kobo=kobo) == "credited":
        queue_alerts(ctx.settings, background, [("deposit", funding.id, ctx.user.id)])
    return RedirectResponse(
        "/fund/callback?" + urlencode({"reference": funding.reference}), status_code=303
    )


@router.get("/fund/callback")
def fund_callback(ctx: Ctx = Depends(signed_in), reference: str = Query("", max_length=100)):
    """Where Paystack sends the user back. It never credits (only the signed webhook does), but
    it records a funding as failed once Paystack verify says the payment failed or was abandoned.
    """
    funding = ctx.db.scalar(
        select(Funding).where(Funding.reference == reference, Funding.account_id == ctx.account.id)
    )
    ctx.db.commit()
    if funding is None:
        raise HTTPException(404, "We couldn't find that payment.")
    provider_status = None
    if (
        funding.status == "pending"
        and funding.provider == "paystack"
        and ctx.settings.paystack_enabled
    ):
        provider_status = paystack.verify(ctx.settings.paystack_secret_key, funding.reference)
        if provider_status in ledger.FAILED_PROVIDER_STATUSES:
            if ledger.fail_funding(ctx.db, reference=funding.reference):
                log.info(
                    "funding marked failed",
                    extra={"reference": funding.reference, "event": provider_status},
                )
            ctx.db.refresh(funding)
    return render(
        ctx, "fund_status.html", tab="home", funding=funding, provider_status=provider_status
    )


@router.post("/webhooks/paystack", include_in_schema=False)
async def paystack_webhook(request: Request, background: BackgroundTasks):
    settings: Settings = request.app.state.settings
    if not settings.paystack_secret_key:
        raise HTTPException(404, "not found")
    raw = await request.body()
    if len(raw) > 1_000_000:
        raise HTTPException(413, "too large")
    if not paystack.signature_valid(
        settings.paystack_secret_key, raw, request.headers.get("x-paystack-signature")
    ):
        log.warning("paystack webhook: bad signature")
        raise HTTPException(401, "invalid signature")
    try:
        event = json.loads(raw)
        name = event.get("event")
        data = event.get("data") or {}
    except (ValueError, AttributeError):
        raise HTTPException(400, "bad payload") from None
    if name != "charge.success" or data.get("status") != "success":
        return {"status": "ignored"}
    reference, amount, currency = data.get("reference"), data.get("amount"), data.get("currency")
    if not isinstance(reference, str) or not isinstance(amount, int) or isinstance(amount, bool):
        raise HTTPException(400, "bad payload")

    def _credit() -> tuple[str, list[Alert]]:
        with get_sessionmaker(settings.database_url)() as db:
            result = ledger.credit_funding(
                db, reference=reference, amount_kobo=amount, currency=currency or ""
            )
            alerts: list[Alert] = []
            if result == "credited":
                row = db.execute(
                    select(Funding.id, Account.user_id)
                    .join(Account, Account.id == Funding.account_id)
                    .where(Funding.reference == reference)
                ).one()
                alerts.append(("deposit", row.id, row.user_id))
            db.commit()
            return result, alerts

    result, alerts = await run_in_threadpool(_credit)
    log.info("paystack webhook processed", extra={"reference": reference, "event": result})
    if alerts:
        if settings.redis_url:
            await run_in_threadpool(
                dispatch_alerts,
                alerts,
                database_url=settings.database_url,
                redis_url=settings.redis_url,
            )
        else:
            background.add_task(
                dispatch_alerts, alerts, database_url=settings.database_url, redis_url=None
            )
    return {"status": result}


# --------------------------------------------------------------------------- PIN gate


def _needs_pin_setup(ctx: Ctx, back: str) -> Response | None:
    """Users without a transaction PIN go to /pin/set first, then back to `back`."""
    if pins.has_pin(ctx.user):
        return None
    return RedirectResponse(
        "/pin/set?" + urlencode({"next": safe_next(back) or ""}), status_code=303
    )


def _here(ctx: Ctx) -> str:
    url = ctx.request.url
    return url.path + (f"?{url.query}" if url.query else "")


def _check_pin(ctx: Ctx, pin: str) -> pins.PinCheck:
    """Verify the PIN in its own transaction, before any money row is touched."""
    check = pins.verify(ctx.db, user_id=ctx.user.id, pin=pin, pepper=ctx.settings.pin_pepper)
    if not check.ok:
        ctx.db.refresh(ctx.user)  # attempts / lock as just recorded
        log.info("transaction pin rejected", extra={"event": check.code})
    return check


def _pin_state(ctx: Ctx) -> dict:
    """Template context for the PIN field on a confirm sheet."""
    locked = pins.is_locked(ctx.user)
    return {
        "pin_locked": locked,
        "pin_error": pins.lock_message(ctx.user.pin_locked_until) if locked else None,
    }


def _pin_status(check: pins.PinCheck) -> int:
    return 423 if check.code == "locked" else 422


def _send_back(account: str) -> str:
    number = (account or "").strip()
    return f"/send/amount?account={number}" if ledger.ACCOUNT_NUMBER_RE.match(number) else "/send"


# --------------------------------------------------------------------------- send


def _recipient_or_error(ctx: Ctx, number: str) -> tuple[Account | None, str | None]:
    number = (number or "").strip()
    if not ledger.ACCOUNT_NUMBER_RE.match(number):
        return None, "Account numbers are 10 digits"
    acc = ledger.find_account_by_number(ctx.db, number)
    ctx.db.commit()
    if acc is None:
        return None, "No Bashey account has that number"
    if acc.id == ctx.account.id:
        return None, "That's your own account. Pick someone else."
    return acc, None


@router.get("/send")
def send_start(ctx: Ctx = Depends(signed_in), account: str = Query("", max_length=20)):
    if redirect := _needs_pin_setup(ctx, _here(ctx)):
        return redirect
    return render(ctx, "send_recipient.html", tab="send", number=account, error=None)


@router.get("/send/lookup")
def send_lookup(ctx: Ctx = Depends(signed_in), account: str = Query("", max_length=20)):
    acc, error = _recipient_or_error(ctx, account)
    if acc is None:
        return JSONResponse({"found": False, "error": error})
    return JSONResponse({"found": True, "name": acc.display_name})


@router.get("/send/amount")
def send_amount(ctx: Ctx = Depends(signed_in), account: str = Query("", max_length=20)):
    if redirect := _needs_pin_setup(ctx, _here(ctx)):
        return redirect
    recipient, error = _recipient_or_error(ctx, account)
    if recipient is None:
        return render(
            ctx, "send_recipient.html", tab="send", number=account, error=error, status_code=422
        )
    return render(
        ctx, "send_amount.html", tab="send", recipient=recipient, amount="", note="", error=None
    )


@router.post("/send/review")
def send_review(
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    account: str = Form(""),
    amount: str = Form(""),
    note: str = Form(""),
):
    check_csrf(ctx, csrf_token)
    if redirect := _needs_pin_setup(ctx, _send_back(account)):
        return redirect
    recipient, error = _recipient_or_error(ctx, account)
    if recipient is None:
        return render(
            ctx, "send_recipient.html", tab="send", number=account, error=error, status_code=422
        )
    try:
        kobo = parse_naira(amount)
        clean = ledger.clean_note(note)
        if kobo > ctx.account.balance_kobo:
            raise TransferError("insufficient_funds", "Insufficient balance for this transfer")
    except (AmountError, TransferError) as exc:
        return render(
            ctx,
            "send_amount.html",
            tab="send",
            recipient=recipient,
            amount=amount,
            note=note,
            error=getattr(exc, "message", str(exc)),
            status_code=422,
        )
    return render(
        ctx,
        "send_confirm.html",
        tab="send",
        recipient=recipient,
        amount_kobo=kobo,
        note=clean,
        idempotency_key=uuid.uuid4().hex,
        **_pin_state(ctx),
    )


@router.post("/send/confirm")
def send_confirm(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    account: str = Form(""),
    amount_kobo: str = Form(""),
    note: str = Form(""),
    idempotency_key: str = Form(""),
    pin: str = Form(""),
):
    check_csrf(ctx, csrf_token)
    try:
        kobo = int(amount_kobo)
    except ValueError:
        kobo = 0
    if redirect := _needs_pin_setup(ctx, _send_back(account)):
        return redirect
    # The PIN is checked first, in its own transaction. A wrong or locked PIN re-shows the same
    # sheet with the same idempotency key: no account row is locked and nothing moves.
    check = _check_pin(ctx, pin)
    if not check.ok:
        recipient = ledger.find_account_by_number(ctx.db, account)
        ctx.db.commit()
        if recipient is None:
            return render(
                ctx,
                "send_recipient.html",
                tab="send",
                number=account,
                error="No Bashey account has that number",
                status_code=422,
            )
        return render(
            ctx,
            "send_confirm.html",
            tab="send",
            recipient=recipient,
            amount_kobo=kobo,
            note=note,
            idempotency_key=idempotency_key,
            pin_locked=check.code == "locked",
            pin_error=check.message,
            status_code=_pin_status(check),
        )
    try:
        result = ledger.make_transfer(
            ctx.db,
            sender_account_id=ctx.account.id,
            recipient_account_number=account,
            amount_kobo=kobo,
            note=note,
            idempotency_key=idempotency_key,
        )
    except TransferError as exc:
        recipient = ledger.find_account_by_number(ctx.db, account)
        ctx.db.commit()
        if recipient is None or exc.code in ("unknown_account", "self_transfer"):
            return render(
                ctx,
                "send_recipient.html",
                tab="send",
                number=account,
                error=exc.message,
                status_code=422,
            )
        amount_text = f"{kobo // 100}.{kobo % 100:02d}" if kobo > 0 else ""
        return render(
            ctx,
            "send_amount.html",
            tab="send",
            recipient=recipient,
            amount=amount_text,
            note=note,
            error=exc.message,
            status_code=422,
        )

    if result.created:
        t = result.transfer
        log.info("transfer completed", extra={"reference": t.reference})
        recipient_user = ctx.db.scalar(
            select(Account.user_id).where(Account.id == t.recipient_account_id)
        )
        ctx.db.commit()
        queue_alerts(
            ctx.settings,
            background,
            [("transfer", t.id, ctx.user.id), ("transfer", t.id, recipient_user)],
        )
    return RedirectResponse(f"/send/success/{result.transfer.reference}", status_code=303)


@router.get("/send/success/{reference}")
def send_success(reference: str, ctx: Ctx = Depends(signed_in)):
    transfer = ctx.db.scalar(
        select(Transfer).where(
            Transfer.reference == reference,
            or_(
                Transfer.sender_account_id == ctx.account.id,
                Transfer.recipient_account_id == ctx.account.id,
            ),
        )
    )
    if transfer is None:
        ctx.db.commit()
        raise HTTPException(404, "We couldn't find that transfer.")
    sent = transfer.sender_account_id == ctx.account.id
    other = ctx.db.get(
        Account, transfer.recipient_account_id if sent else transfer.sender_account_id
    )
    ctx.db.commit()
    return render(ctx, "send_success.html", tab="send", transfer=transfer, other=other, sent=sent)


# --------------------------------------------------------------------------- fx


def _fx_rates(ctx: Ctx, background: BackgroundTasks) -> fx.Rates | None:
    """Newest stored rates. Fetched inline only when none exist yet (10 s timeout); when they are
    over 24h old they're refreshed after the response, so pages never wait on the API."""
    rates = fx.latest(ctx.db)
    ctx.db.commit()
    if rates is None:
        rates = fx.refresh_if_due(ctx.db)
    elif rates.age() >= fx.REFRESH_AFTER:
        background.add_task(fx.refresh_in_background, ctx.settings.database_url)
    return rates


FX_PAUSED = "Conversions are paused."


def _rates_card(rates: fx.Rates | None) -> dict | None:
    """What the rates card shows: ₦ per 1 unit of each foreign currency, and when it updated."""
    if rates is None:
        return None
    return {
        "items": [
            (cur, f"₦ per {CURRENCY_SYMBOLS[cur]}1", f"₦{rates.naira_per(cur):,.2f}")
            for cur in FOREIGN_CURRENCIES
        ],
        "updated": f"{_local(rates.fetched_at):%d %b, %H:%M} Africa/Lagos",
        "stale": rates.is_stale(),
        "credit_url": fx.CREDIT_URL,
    }


def _balances(ctx: Ctx) -> dict[str, int]:
    wallets = ledger.wallets_for_user(ctx.db, ctx.user.id)
    ctx.db.commit()
    return {cur: (wallets[cur].balance_kobo if cur in wallets else 0) for cur in CURRENCIES}


def _minor_text(minor: int) -> str:
    return f"{minor // 100}.{minor % 100:02d}" if minor > 0 else ""


def _fx_form(
    ctx: Ctx,
    background: BackgroundTasks,
    frm: str = "NGN",
    to: str = "USD",
    amount: str = "",
    error: str | None = None,
    status_code: int = 200,
):
    frm = frm if frm in CURRENCIES else "NGN"
    to = to if to in CURRENCIES and to != frm else ("USD" if frm != "USD" else "NGN")
    rates = _fx_rates(ctx, background)
    blocked = None
    if not ctx.settings.fx_enabled:
        blocked = FX_PAUSED
    elif rates is None:
        blocked = "Exchange rates aren't available right now, so conversions are paused."
    elif rates.is_stale():
        blocked = (
            "Exchange rates are more than 48 hours old, so conversions are paused until they "
            "update."
        )
    return render(
        ctx,
        "fx.html",
        tab="home",
        rates=_rates_card(rates),
        blocked=blocked,
        balances=_balances(ctx),
        currencies=CURRENCIES,
        symbols=CURRENCY_SYMBOLS,
        frm=frm,
        to=to,
        amount=amount,
        error=error,
        status_code=status_code,
    )


def _render_fx_confirm(
    ctx: Ctx,
    q: fx.Quote,
    idempotency_key: str,
    notice: str | None = None,
    status_code=200,
    check: pins.PinCheck | None = None,
):
    pin_context = (
        {"pin_locked": check.code == "locked", "pin_error": check.message}
        if check is not None
        else _pin_state(ctx)
    )
    return render(
        ctx,
        "fx_confirm.html",
        tab="home",
        quote=q,
        rate=fx.rate_label(q.from_currency, q.to_currency, q.rate),
        rate_time=receipts.lagos_time(q.rate_fetched_at),
        amount_text=_minor_text(q.from_amount),
        idempotency_key=idempotency_key,
        notice=notice,
        status_code=status_code,
        **pin_context,
    )


def _fx_back(frm: str, to: str, amount: str) -> str:
    params = {"from": frm, "to": to, "amount": amount}
    return "/fx?" + urlencode({k: v for k, v in params.items() if v and len(v) <= 20})


@router.get("/fx")
def fx_page(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    frm: str = Query("NGN", alias="from", max_length=3),
    to: str = Query("USD", max_length=3),
    amount: str = Query("", max_length=20),
):
    if redirect := _needs_pin_setup(ctx, _here(ctx)):
        return redirect
    return _fx_form(ctx, background, frm, to, amount)


@router.get("/fx/quote")
def fx_quote(
    ctx: Ctx = Depends(signed_in),
    frm: str = Query("", alias="from", max_length=3),
    to: str = Query("", max_length=3),
    amount: str = Query("", max_length=20),
):
    """Live preview for the /fx form, from the stored rate (the same maths the ledger uses)."""
    if not ctx.settings.fx_enabled:
        return JSONResponse({"ok": False, "error": FX_PAUSED})
    rates = fx.latest(ctx.db)
    balances = _balances(ctx)
    try:
        if frm not in CURRENCIES or to not in CURRENCIES:
            raise fx.FxError("bad_currency", "Choose NGN, USD, GBP or EUR")
        q = fx.quote(rates, frm, to, parse_amount(amount, frm))
    except (AmountError, fx.FxError) as exc:
        return JSONResponse({"ok": False, "error": getattr(exc, "message", str(exc))})
    return JSONResponse(
        {
            "ok": True,
            "receive": format_money(q.to_amount, to),
            "rate": fx.rate_label(frm, to, q.rate),
            "warning": (
                "Insufficient balance for this conversion"
                if q.from_amount > balances[frm]
                else None
            ),
        }
    )


@router.post("/fx/review")
def fx_review(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    frm: str = Form("", alias="from"),
    to: str = Form(""),
    amount: str = Form(""),
):
    check_csrf(ctx, csrf_token)
    if not ctx.settings.fx_enabled:
        return _fx_form(ctx, background, frm, to, amount, status_code=503)
    if redirect := _needs_pin_setup(ctx, _fx_back(frm, to, amount)):
        return redirect
    try:
        if frm not in CURRENCIES or to not in CURRENCIES:
            raise fx.FxError("bad_currency", "Choose NGN, USD, GBP or EUR")
        minor = parse_amount(amount, frm)
        q = fx.quote(fx.latest(ctx.db), frm, to, minor)
        if minor > _balances(ctx)[frm]:
            raise fx.FxError("insufficient_funds", "Insufficient balance for this conversion")
    except (AmountError, fx.FxError) as exc:
        ctx.db.commit()
        msg = getattr(exc, "message", str(exc))
        return _fx_form(ctx, background, frm, to, amount, error=msg, status_code=422)
    ctx.db.commit()
    return _render_fx_confirm(ctx, q, uuid.uuid4().hex)


@router.post("/fx/confirm")
def fx_confirm(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    frm: str = Form("", alias="from"),
    to: str = Form(""),
    amount_minor: str = Form(""),
    fx_rate_id: str = Form(""),
    idempotency_key: str = Form(""),
    pin: str = Form(""),
):
    check_csrf(ctx, csrf_token)
    try:
        minor, rate_id = int(amount_minor), int(fx_rate_id)
    except ValueError:
        minor, rate_id = 0, 0
    if not ctx.settings.fx_enabled:  # kill switch: nothing reaches the ledger
        log.warning("conversion refused: FX_ENABLED is false")
        return _fx_form(ctx, background, frm, to, _minor_text(minor), status_code=503)
    if redirect := _needs_pin_setup(ctx, _fx_back(frm, to, _minor_text(minor))):
        return redirect
    # As for transfers: PIN first, in its own transaction; on failure nothing is locked or moved
    # and the sheet comes back with the same idempotency key.
    check = _check_pin(ctx, pin)
    if not check.ok:
        try:
            q = fx.quote(fx.latest(ctx.db), frm, to, minor)
            ctx.db.commit()
        except fx.FxError as exc:
            ctx.db.commit()
            return _fx_form(
                ctx, background, frm, to, _minor_text(minor), error=exc.message, status_code=422
            )
        notice = (
            "The exchange rate has just updated. Check the new amount."
            if q.rates_id != rate_id
            else None
        )
        return _render_fx_confirm(
            ctx, q, idempotency_key, notice, status_code=_pin_status(check), check=check
        )
    try:
        result = ledger.convert(
            ctx.db,
            user_id=ctx.user.id,
            from_currency=frm,
            to_currency=to,
            amount_minor=minor,
            fx_rate_id=rate_id,
            idempotency_key=idempotency_key,
        )
    except fx.FxError as exc:
        if exc.code == "rate_changed":  # show the new amount; nothing moved, the key is unused
            try:
                q = fx.quote(fx.latest(ctx.db), frm, to, minor)
                ctx.db.commit()
                return _render_fx_confirm(ctx, q, idempotency_key, exc.message, 409)
            except fx.FxError as again:
                exc = again
        ctx.db.commit()
        return _fx_form(
            ctx, background, frm, to, _minor_text(minor), error=exc.message, status_code=422
        )
    if result.created:
        log.info("conversion completed", extra={"reference": result.conversion.reference})
    return RedirectResponse(f"/fx/success/{result.conversion.reference}", status_code=303)


@router.get("/fx/success/{reference}")
def fx_success(reference: str, ctx: Ctx = Depends(signed_in)):
    conversion = ctx.db.scalar(
        select(Conversion).where(
            Conversion.reference == reference, Conversion.user_id == ctx.user.id
        )
    )
    ctx.db.commit()
    if conversion is None:
        raise HTTPException(404, "We couldn't find that conversion.")
    return render(
        ctx,
        "fx_success.html",
        tab="home",
        c=conversion,
        rate=fx.rate_label(conversion.from_currency, conversion.to_currency, conversion.rate),
    )


# --------------------------------------------------------------------------- transaction PIN

FORGOT_PIN_WINDOW = timedelta(minutes=5)  # how recent the Google sign-in must be


def _signed_in_recently(ctx: Ctx) -> bool:
    """True if this session came from a Google sign-in in the last 5 minutes. A session is
    created fresh at every sign-in (google_callback), so its created_at is the sign-in time."""
    created = ctx.session.created_at if ctx.session else None
    return bool(created and datetime.now(UTC) - created <= FORGOT_PIN_WINDOW)


def _pin_page(ctx: Ctx, name: str, status_code: int = 200, **context) -> Response:
    locked = pins.is_locked(ctx.user)
    return render(
        ctx,
        name,
        tab="home",
        locked=pins.lock_message(ctx.user.pin_locked_until) if locked else None,
        status_code=status_code,
        **context,
    )


def _pin_done(ctx: Ctx, kind: str, next_url: str | None) -> Response:
    if next_url:
        return RedirectResponse(next_url, status_code=303)
    return RedirectResponse(f"/pin/done?k={kind}", status_code=303)


@router.get("/pin/set")
def pin_set_page(ctx: Ctx = Depends(signed_in), next: str | None = Query(None, max_length=300)):  # noqa: A002
    if pins.has_pin(ctx.user):
        return RedirectResponse("/pin/change", status_code=303)
    return _pin_page(ctx, "pin_set.html", next=safe_next(next) or "", error=None)


@router.post("/pin/set")
def pin_set(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    new_pin: str = Form(""),
    confirm_pin: str = Form(""),
    next: str = Form(""),  # noqa: A002
):
    check_csrf(ctx, csrf_token)
    if pins.has_pin(ctx.user):  # changing an existing PIN needs the current one
        return RedirectResponse("/pin/change", status_code=303)
    try:
        new = pins.validate_new_pin(new_pin, confirm_pin)
    except pins.PinError as exc:
        return _pin_page(ctx, "pin_set.html", 422, next=safe_next(next) or "", error=exc.message)
    event = pins.set_pin(
        ctx.db, user_id=ctx.user.id, pin=new, pepper=ctx.settings.pin_pepper, kind="set"
    )
    queue_alerts(ctx.settings, background, [("pin", event.id, ctx.user.id)])
    log.info("transaction pin set")
    return _pin_done(ctx, "set", safe_next(next))


@router.get("/pin/change")
def pin_change_page(ctx: Ctx = Depends(signed_in)):
    if not pins.has_pin(ctx.user):
        return RedirectResponse("/pin/set", status_code=303)
    return _pin_page(ctx, "pin_change.html", error=None)


@router.post("/pin/change")
def pin_change(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    current_pin: str = Form(""),
    new_pin: str = Form(""),
    confirm_pin: str = Form(""),
):
    check_csrf(ctx, csrf_token)
    if not pins.has_pin(ctx.user):
        return RedirectResponse("/pin/set", status_code=303)
    try:  # check the new PIN first, so a typo there doesn't cost an attempt
        new = pins.validate_new_pin(new_pin, confirm_pin)
    except pins.PinError as exc:
        return _pin_page(ctx, "pin_change.html", 422, error=exc.message)
    check = pins.verify(
        ctx.db, user_id=ctx.user.id, pin=current_pin, pepper=ctx.settings.pin_pepper
    )
    if not check.ok:
        ctx.db.refresh(ctx.user)
        return _pin_page(ctx, "pin_change.html", 422, error=check.message)
    event = pins.set_pin(
        ctx.db, user_id=ctx.user.id, pin=new, pepper=ctx.settings.pin_pepper, kind="changed"
    )
    queue_alerts(ctx.settings, background, [("pin", event.id, ctx.user.id)])
    log.info("transaction pin changed")
    return _pin_done(ctx, "changed", None)


@router.get("/pin/forgot")
def pin_forgot_page(ctx: Ctx = Depends(signed_in)):
    if not pins.has_pin(ctx.user):
        return RedirectResponse("/pin/set", status_code=303)
    return _pin_page(ctx, "pin_forgot.html", recent=_signed_in_recently(ctx), error=None)


@router.post("/pin/forgot")
def pin_forgot(
    background: BackgroundTasks,
    ctx: Ctx = Depends(signed_in),
    csrf_token: str = Form(""),
    new_pin: str = Form(""),
    confirm_pin: str = Form(""),
):
    check_csrf(ctx, csrf_token)
    if not pins.has_pin(ctx.user):
        return RedirectResponse("/pin/set", status_code=303)
    if not _signed_in_recently(ctx):  # checked again at submit time
        return _pin_page(
            ctx,
            "pin_forgot.html",
            403,
            recent=False,
            error="For your security, sign in with Google again before resetting your PIN.",
        )
    try:
        new = pins.validate_new_pin(new_pin, confirm_pin)
    except pins.PinError as exc:
        return _pin_page(ctx, "pin_forgot.html", 422, recent=True, error=exc.message)
    event = pins.set_pin(
        ctx.db, user_id=ctx.user.id, pin=new, pepper=ctx.settings.pin_pepper, kind="reset"
    )
    queue_alerts(ctx.settings, background, [("pin", event.id, ctx.user.id)])
    log.info("transaction pin reset")
    return _pin_done(ctx, "reset", None)


@router.get("/pin/done")
def pin_done(ctx: Ctx = Depends(signed_in), k: str = Query("set", max_length=10)):
    titles = {"set": "PIN set", "changed": "PIN changed", "reset": "New PIN set"}
    return render(ctx, "pin_done.html", tab="home", title=titles.get(k, "PIN saved"))


# --------------------------------------------------------------------------- session timeout
# The warning dialog in app.js. The server row decides when a session ends; these only let the
# page ask when that is, extend it on "Stay signed in", and sign out when the time is up.


@router.get("/session/status")
def session_status(ctx: Ctx = Depends(signed_in)):
    """Passive (PASSIVE_PATHS): checking doesn't extend the session."""
    return JSONResponse(session_clock(ctx))


@router.post("/session/ping")
def session_ping(ctx: Ctx = Depends(signed_in), csrf_token: str = Form("")):
    """The dialog's "Stay signed in". Not passive, so current() has just recorded activity."""
    check_csrf(ctx, csrf_token)
    return JSONResponse(session_clock(ctx))


@router.post("/session/timeout")
def session_timeout(ctx: Ctx = Depends(current), csrf_token: str = Form("")):
    """The dialog's time ran out with no answer: sign out now and say why."""
    if ctx.session is None or ctx.user is None:
        return RedirectResponse(f"/?signed_out={ctx.ended or sess.ENDED_IDLE}", status_code=303)
    check_csrf(ctx, csrf_token)
    hard = sess.hard_end(ctx.settings, ctx.session)
    near_hard = hard - datetime.now(UTC) <= timedelta(seconds=90)
    reason = sess.ENDED_LIMIT if near_hard else sess.ENDED_IDLE
    sess.destroy(ctx.db, ctx.session)
    log.info("session timed out", extra={"event": reason})
    response = RedirectResponse(f"/?signed_out={reason}", status_code=303)
    sess.clear_cookie(response, ctx.settings)
    return response
