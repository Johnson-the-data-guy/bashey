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
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from . import google_oauth, ledger, paystack
from . import sessions as sess
from .config import Settings
from .db import get_sessionmaker, session_scope
from .jobs import dispatch_after_transfer
from .ledger import LAGOS, TransferError
from .models import Account, Funding, Transfer, User, WebSession
from .money import MAX_AMOUNT_KOBO, AmountError, format_naira, parse_naira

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


templates.env.filters.update(naira=format_naira, when=fmt_time, when_full=fmt_full_time,
                             initials=initials, first_name=first_name)


# --------------------------------------------------------------------------- request context

class LoginRequired(Exception):
    pass


@dataclass
class Ctx:
    request: Request
    settings: Settings
    db: Session
    session: WebSession | None
    user: User | None
    account: Account | None


def get_db(request: Request):
    yield from session_scope(request.app.state.settings.database_url)


def current(request: Request, db: Session = Depends(get_db)) -> Ctx:
    settings: Settings = request.app.state.settings
    row = sess.load(db, settings, request.cookies.get(sess.COOKIE_NAME))
    user = account = None
    if row is not None and row.user_id is not None:
        user = db.get(User, row.user_id)
        account = ledger.account_for_user(db, row.user_id) if user else None
    db.commit()  # end the read transaction; services open their own
    return Ctx(request, settings, db, row, user, account)


def signed_in(ctx: Ctx = Depends(current)) -> Ctx:
    if ctx.user is None or ctx.account is None:
        raise LoginRequired()
    return ctx


def check_csrf(ctx: Ctx, token: str | None) -> None:
    if not sess.csrf_ok(ctx.session, token):
        raise HTTPException(403, "This form expired. Go back, refresh the page and try again.")


def render(ctx: Ctx, name: str, status_code: int = 200, **context) -> Response:
    base = {
        "user": ctx.user,
        "account": ctx.account,
        "csrf_token": ctx.session.csrf_token if ctx.session else "",
        "paystack_enabled": ctx.settings.paystack_enabled,
        "nonce": ctx.request.state.csp_nonce,
    }
    return templates.TemplateResponse(ctx.request, name, {**base, **context},
                                      status_code=status_code)


def render_error(request: Request, status_code: int, message: str) -> Response:
    titles = {404: "Page not found", 403: "Not allowed", 405: "Not allowed"}
    return templates.TemplateResponse(
        request, "error.html",
        {"user": None, "account": None, "csrf_token": "",
         "nonce": getattr(request.state, "csp_nonce", ""),
         "code": status_code, "title": titles.get(status_code, "Something went wrong"),
         "message": message if status_code < 500 else "Something went wrong on our side.",
         "request_id": getattr(request.state, "request_id", "")},
        status_code=status_code,
    )


# --------------------------------------------------------------------------- landing + auth

@router.get("/")
def landing(ctx: Ctx = Depends(current), error: str | None = None):
    if ctx.user is not None:
        return RedirectResponse("/home", status_code=303)
    messages = {"login": "Google sign-in didn't complete. Please try again.",
                "state": "That sign-in link expired. Please try again."}
    return render(ctx, "landing.html", error=messages.get(error or ""))


@router.get("/auth/google/login")
def google_login(ctx: Ctx = Depends(current)):
    url, state, verifier = google_oauth.start(ctx.settings)
    if secrets.randbelow(20) == 0:
        sess.purge_expired(ctx.db)  # cheap housekeeping, ~5% of logins
    token, _ = sess.create(ctx.db, ctx.settings, user_id=None,
                           data={"oauth_state": state, "pkce": verifier})
    response = RedirectResponse(url, status_code=302)
    sess.set_cookie(response, ctx.settings, token, login=False)
    return response


@router.get("/auth/google/callback")
def google_callback(ctx: Ctx = Depends(current), code: str | None = None,
                    state: str | None = None, error: str | None = None):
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
        ctx.db, google_sub=str(info["sub"]), email=info["email"],
        name=(info.get("name") or info["email"].split("@")[0])[:200],
        avatar_url=(info.get("picture") or None),
    )
    # New session id on login (no session fixation); the pre-login session is thrown away.
    sess.destroy(ctx.db, ctx.session)
    token, _ = sess.create(ctx.db, ctx.settings, user_id=user.id)
    response = RedirectResponse("/home", status_code=303)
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
def home(ctx: Ctx = Depends(signed_in)):
    money_in, money_out = ledger.month_totals(ctx.db, ctx.account.id)
    progress = ledger.setup_progress(ctx.db, ctx.account.id)
    recent = ledger.activity(ctx.db, ctx.account.id, limit=5)
    ctx.db.commit()
    biggest = max(money_in, money_out, 1)
    return render(
        ctx, "home.html", tab="home", recent=recent, progress=progress,
        money_in=money_in, money_out=money_out,
        in_pct=round(money_in * 100 / biggest), out_pct=round(money_out * 100 / biggest),
        month=datetime.now(LAGOS).strftime("%B"),
    )


PAGE_SIZE = 30


@router.get("/activity")
def activity(ctx: Ctx = Depends(signed_in), page: int = Query(1, ge=1, le=1000)):
    rows = ledger.activity(ctx.db, ctx.account.id, limit=PAGE_SIZE + 1,
                           offset=(page - 1) * PAGE_SIZE)
    ctx.db.commit()
    return render(ctx, "activity.html", tab="activity", rows=rows[:PAGE_SIZE], page=page,
                  has_more=len(rows) > PAGE_SIZE)


# --------------------------------------------------------------------------- funding

def _fund_form(ctx: Ctx, error: str | None = None, amount: str = "", status_code: int = 200):
    return render(ctx, "fund.html", tab="home", error=error, amount=amount,
                  status_code=status_code, max_naira=format_naira(MAX_AMOUNT_KOBO))


@router.get("/fund")
def fund_page(ctx: Ctx = Depends(signed_in)):
    return _fund_form(ctx)


@router.post("/fund")
def fund_start(ctx: Ctx = Depends(signed_in), csrf_token: str = Form(""),
               amount: str = Form("")):
    check_csrf(ctx, csrf_token)
    if not ctx.settings.paystack_enabled:
        raise HTTPException(404, "Paystack isn't configured. Use simulate funding instead.")
    try:
        kobo = parse_naira(amount)
    except AmountError as exc:
        return _fund_form(ctx, str(exc), amount, 422)
    funding = ledger.create_funding(ctx.db, account_id=ctx.account.id, amount_kobo=kobo,
                                    provider="paystack")
    try:
        url = paystack.initialize(
            ctx.settings.paystack_secret_key, email=ctx.user.email, amount_kobo=kobo,
            reference=funding.reference,
            callback_url=f"{ctx.settings.base_url}/fund/callback",
        )
    except paystack.PaystackError as exc:
        log.warning("paystack initialize failed", extra={"reference": funding.reference,
                                                         "error": str(exc)})
        return _fund_form(ctx, "Couldn't reach Paystack. Please try again.", amount, 502)
    return RedirectResponse(url, status_code=303)


@router.post("/fund/simulate")
def fund_simulate(ctx: Ctx = Depends(signed_in), csrf_token: str = Form(""),
                  amount: str = Form("")):
    check_csrf(ctx, csrf_token)
    if ctx.settings.paystack_enabled:
        raise HTTPException(404, "Simulated funding is off while Paystack is configured.")
    try:
        kobo = parse_naira(amount)
    except AmountError as exc:
        return _fund_form(ctx, str(exc), amount, 422)
    funding = ledger.create_funding(ctx.db, account_id=ctx.account.id, amount_kobo=kobo,
                                    provider="simulated")
    ledger.credit_funding(ctx.db, reference=funding.reference, amount_kobo=kobo)
    return RedirectResponse("/fund/callback?" + urlencode({"reference": funding.reference}),
                            status_code=303)


@router.get("/fund/callback")
def fund_callback(ctx: Ctx = Depends(signed_in), reference: str = Query("", max_length=100)):
    """Where Paystack sends the user back. Shows status only; it never credits."""
    funding = ctx.db.scalar(select(Funding).where(Funding.reference == reference,
                                                  Funding.account_id == ctx.account.id))
    ctx.db.commit()
    if funding is None:
        raise HTTPException(404, "We couldn't find that payment.")
    provider_status = None
    if funding.status == "pending" and funding.provider == "paystack" and ctx.settings.paystack_enabled:
        provider_status = paystack.verify(ctx.settings.paystack_secret_key, funding.reference)
    return render(ctx, "fund_status.html", tab="home", funding=funding,
                  provider_status=provider_status)


@router.post("/webhooks/paystack", include_in_schema=False)
async def paystack_webhook(request: Request):
    settings: Settings = request.app.state.settings
    if not settings.paystack_secret_key:
        raise HTTPException(404, "not found")
    raw = await request.body()
    if len(raw) > 1_000_000:
        raise HTTPException(413, "too large")
    if not paystack.signature_valid(settings.paystack_secret_key, raw,
                                    request.headers.get("x-paystack-signature")):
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

    def _credit() -> str:
        with get_sessionmaker(settings.database_url)() as db:
            return ledger.credit_funding(db, reference=reference, amount_kobo=amount,
                                         currency=currency or "")

    result = await run_in_threadpool(_credit)
    log.info("paystack webhook processed", extra={"reference": reference, "event": result})
    return {"status": result}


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
    return render(ctx, "send_recipient.html", tab="send", number=account, error=None)


@router.get("/send/lookup")
def send_lookup(ctx: Ctx = Depends(signed_in), account: str = Query("", max_length=20)):
    acc, error = _recipient_or_error(ctx, account)
    if acc is None:
        return JSONResponse({"found": False, "error": error})
    return JSONResponse({"found": True, "name": acc.display_name})


@router.get("/send/amount")
def send_amount(ctx: Ctx = Depends(signed_in), account: str = Query("", max_length=20)):
    recipient, error = _recipient_or_error(ctx, account)
    if recipient is None:
        return render(ctx, "send_recipient.html", tab="send", number=account, error=error,
                      status_code=422)
    return render(ctx, "send_amount.html", tab="send", recipient=recipient, amount="", note="",
                  error=None)


@router.post("/send/review")
def send_review(ctx: Ctx = Depends(signed_in), csrf_token: str = Form(""),
                account: str = Form(""), amount: str = Form(""), note: str = Form("")):
    check_csrf(ctx, csrf_token)
    recipient, error = _recipient_or_error(ctx, account)
    if recipient is None:
        return render(ctx, "send_recipient.html", tab="send", number=account, error=error,
                      status_code=422)
    try:
        kobo = parse_naira(amount)
        clean = ledger.clean_note(note)
        if kobo > ctx.account.balance_kobo:
            raise TransferError("insufficient_funds", "Insufficient balance for this transfer")
    except (AmountError, TransferError) as exc:
        return render(ctx, "send_amount.html", tab="send", recipient=recipient, amount=amount,
                      note=note, error=getattr(exc, "message", str(exc)), status_code=422)
    return render(ctx, "send_confirm.html", tab="send", recipient=recipient, amount_kobo=kobo,
                  note=clean, idempotency_key=uuid.uuid4().hex)


@router.post("/send/confirm")
def send_confirm(background: BackgroundTasks, ctx: Ctx = Depends(signed_in),
                 csrf_token: str = Form(""), account: str = Form(""),
                 amount_kobo: str = Form(""), note: str = Form(""),
                 idempotency_key: str = Form("")):
    check_csrf(ctx, csrf_token)
    try:
        kobo = int(amount_kobo)
    except ValueError:
        kobo = 0
    try:
        result = ledger.make_transfer(
            ctx.db, sender_account_id=ctx.account.id, recipient_account_number=account,
            amount_kobo=kobo, note=note, idempotency_key=idempotency_key,
        )
    except TransferError as exc:
        recipient = ledger.find_account_by_number(ctx.db, account)
        ctx.db.commit()
        if recipient is None or exc.code in ("unknown_account", "self_transfer"):
            return render(ctx, "send_recipient.html", tab="send", number=account,
                          error=exc.message, status_code=422)
        amount_text = f"{kobo // 100}.{kobo % 100:02d}" if kobo > 0 else ""
        return render(ctx, "send_amount.html", tab="send", recipient=recipient,
                      amount=amount_text, note=note, error=exc.message, status_code=422)

    if result.created:
        log.info("transfer completed", extra={"reference": result.transfer.reference})
        kwargs = dict(transfer_id=result.transfer.id, database_url=ctx.settings.database_url,
                      redis_url=ctx.settings.redis_url)
        if ctx.settings.redis_url:
            dispatch_after_transfer(**kwargs)  # quick enqueue, before we answer
        else:
            background.add_task(dispatch_after_transfer, **kwargs)  # inline, after the response
    return RedirectResponse(f"/send/success/{result.transfer.reference}", status_code=303)


@router.get("/send/success/{reference}")
def send_success(reference: str, ctx: Ctx = Depends(signed_in)):
    transfer = ctx.db.scalar(select(Transfer).where(
        Transfer.reference == reference,
        or_(Transfer.sender_account_id == ctx.account.id,
            Transfer.recipient_account_id == ctx.account.id),
    ))
    if transfer is None:
        ctx.db.commit()
        raise HTTPException(404, "We couldn't find that transfer.")
    sent = transfer.sender_account_id == ctx.account.id
    other = ctx.db.get(Account, transfer.recipient_account_id if sent else transfer.sender_account_id)
    ctx.db.commit()
    return render(ctx, "send_success.html", tab="send", transfer=transfer, other=other, sent=sent)
