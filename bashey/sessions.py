"""Server-side sessions in Postgres + CSRF tokens.

The browser holds only a random token. The database stores HMAC-SHA256(SECRET_KEY, token), so a
leaked sessions table can't be replayed as cookies. Any app copy can serve any request:
nothing session-related lives in process memory.

Signed-in sessions end, whichever comes first:
- SESSION_IDLE_MINUTES (default 10) after the last recorded activity (last_seen_at), and
- SESSION_MAX_HOURS (default 12) after sign-in (created_at; expires_at holds it too).
Activity is recorded at most once per ACTIVITY_EVERY, so the row is written at most once a
minute per session. Passive requests (auto-refreshes, the idle dialog's status checks) are
checked like any other but never recorded as activity. The database row is the only source of
truth: an ended session's row is deleted, and the browser's own timer only shows the warning.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Response
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.orm import Session

from .config import Settings
from .models import WebSession

COOKIE_NAME = "bashey_sid"
PRE_LOGIN_TTL = timedelta(minutes=10)  # between "Sign in with Google" and the callback
ACTIVITY_EVERY = timedelta(seconds=60)  # record activity at most this often per session
PASSIVE_HEADER = "X-Bashey-Passive"  # "1": this request isn't the user doing something
PASSIVE_PARAM = "passive"  # same, as a query flag (a <meta> refresh can't send headers)
ENDED_IDLE, ENDED_LIMIT = "idle", "limit"


def idle_limit(settings: Settings) -> timedelta:
    return timedelta(minutes=settings.session_idle_minutes)


def max_age(settings: Settings) -> timedelta:
    return timedelta(hours=settings.session_max_hours)


def _hash(settings: Settings, token: str) -> str:
    return hmac.new(settings.secret_key.encode(), token.encode(), hashlib.sha256).hexdigest()


def create(
    db: Session, settings: Settings, *, user_id: uuid.UUID | None, data: dict | None = None
) -> tuple[str, WebSession]:
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    row = WebSession(
        id=_hash(settings, token),
        user_id=user_id,
        csrf_token=secrets.token_urlsafe(32),
        data=data or {},
        created_at=now,
        expires_at=now + (max_age(settings) if user_id else PRE_LOGIN_TTL),
        last_seen_at=now if user_id else None,
    )
    db.add(row)
    db.commit()
    return token, row


def load(
    db: Session, settings: Settings, token: str | None, now: datetime | None = None
) -> tuple[WebSession | None, str | None]:
    """(session, None) if the token names a live session, else (None, why it ended): ENDED_IDLE,
    ENDED_LIMIT, or None when there was no session to speak of. An ended row is deleted (the
    caller commits). Doesn't record activity: see touch()."""
    if not token or len(token) > 100:
        return None, None
    row = db.scalar(select(WebSession).where(WebSession.id == _hash(settings, token)))
    if row is None:
        return None, None
    ended = _ended(settings, row, now or datetime.now(UTC))
    if ended is None:
        return row, None
    db.execute(delete(WebSession).where(WebSession.id == row.id))
    return None, ended if row.user_id is not None else None


def _ended(settings: Settings, row: WebSession, now: datetime) -> str | None:
    if row.user_id is None:  # pre-login: only its short TTL
        return ENDED_LIMIT if row.expires_at <= now else None
    if now >= hard_end(settings, row):
        return ENDED_LIMIT
    # NULL: a session from before the idle timeout that hasn't been seen since (see touch()).
    if row.last_seen_at is not None and now - row.last_seen_at >= idle_limit(settings):
        return ENDED_IDLE
    return None


def touch(db: Session, row: WebSession, *, passive: bool, now: datetime | None = None) -> None:
    """Record activity on a signed-in session, at most once per ACTIVITY_EVERY. The update is
    conditional, so parallel requests can't write it twice. A passive request records nothing,
    except the very first sighting of a session from before migration 0005 (last_seen_at NULL),
    which starts its idle clock. The caller commits."""
    if row.user_id is None:
        return
    now = now or datetime.now(UTC)
    if row.last_seen_at is not None and (passive or now - row.last_seen_at < ACTIVITY_EVERY):
        return
    stale = or_(WebSession.last_seen_at.is_(None), WebSession.last_seen_at <= now - ACTIVITY_EVERY)
    db.execute(
        update(WebSession)
        .where(WebSession.id == row.id, stale)
        .values(last_seen_at=now)
        .execution_options(synchronize_session=False)
    )
    db.refresh(row, ["last_seen_at"])


def hard_end(settings: Settings, row: WebSession) -> datetime:
    """The absolute end, whatever the activity. expires_at covers new sessions; created_at +
    max_age also caps the 7-day sessions from before the limit existed."""
    return min(row.expires_at, row.created_at + max_age(settings))


def ends_at(settings: Settings, row: WebSession) -> datetime | None:
    """When this signed-in session will end if nothing more happens (for the idle warning)."""
    if row.user_id is None or row.last_seen_at is None:
        return None
    return min(hard_end(settings, row), row.last_seen_at + idle_limit(settings))


def is_passive(request) -> bool:
    return (
        request.headers.get(PASSIVE_HEADER) == "1" or request.query_params.get(PASSIVE_PARAM) == "1"
    )


def destroy(db: Session, row: WebSession | None) -> None:
    if row is not None:
        db.execute(delete(WebSession).where(WebSession.id == row.id))
        db.commit()


def purge_expired(db: Session, settings: Settings) -> None:
    now = datetime.now(UTC)
    db.execute(
        delete(WebSession).where(
            or_(
                WebSession.expires_at <= now,
                and_(
                    WebSession.user_id.is_not(None),
                    or_(
                        WebSession.created_at <= now - max_age(settings),
                        WebSession.last_seen_at <= now - idle_limit(settings),
                    ),
                ),
            )
        )
    )
    db.commit()


def set_cookie(response: Response, settings: Settings, token: str, *, login: bool) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=int((max_age(settings) if login else PRE_LOGIN_TTL).total_seconds()),
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
        path="/",
    )


def clear_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        COOKIE_NAME, path="/", secure=settings.secure_cookies, httponly=True, samesite="lax"
    )


def csrf_ok(row: WebSession | None, submitted: str | None) -> bool:
    return bool(row and submitted and hmac.compare_digest(row.csrf_token, submitted))
