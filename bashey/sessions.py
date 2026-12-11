"""Server-side sessions in Postgres + CSRF tokens.

The browser holds only a random token. The database stores HMAC-SHA256(SECRET_KEY, token), so a
leaked sessions table can't be replayed as cookies. Any app copy can serve any request:
nothing session-related lives in process memory.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Response
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .config import Settings
from .models import WebSession

COOKIE_NAME = "bashey_sid"
LOGIN_TTL = timedelta(days=7)
PRE_LOGIN_TTL = timedelta(minutes=10)


def _hash(settings: Settings, token: str) -> str:
    return hmac.new(settings.secret_key.encode(), token.encode(), hashlib.sha256).hexdigest()


def create(db: Session, settings: Settings, *, user_id: uuid.UUID | None,
           data: dict | None = None) -> tuple[str, WebSession]:
    token = secrets.token_urlsafe(32)
    ttl = LOGIN_TTL if user_id else PRE_LOGIN_TTL
    row = WebSession(
        id=_hash(settings, token),
        user_id=user_id,
        csrf_token=secrets.token_urlsafe(32),
        data=data or {},
        expires_at=datetime.now(UTC) + ttl,
    )
    db.add(row)
    db.commit()
    return token, row


def load(db: Session, settings: Settings, token: str | None) -> WebSession | None:
    if not token or len(token) > 100:
        return None
    row = db.scalar(select(WebSession).where(WebSession.id == _hash(settings, token)))
    if row is None or row.expires_at <= datetime.now(UTC):
        return None
    return row


def destroy(db: Session, row: WebSession | None) -> None:
    if row is not None:
        db.execute(delete(WebSession).where(WebSession.id == row.id))
        db.commit()


def purge_expired(db: Session) -> None:
    db.execute(delete(WebSession).where(WebSession.expires_at <= datetime.now(UTC)))
    db.commit()


def set_cookie(response: Response, settings: Settings, token: str, *, login: bool) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=int((LOGIN_TTL if login else PRE_LOGIN_TTL).total_seconds()),
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
        path="/",
    )


def clear_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(COOKIE_NAME, path="/", secure=settings.secure_cookies,
                           httponly=True, samesite="lax")


def csrf_ok(row: WebSession | None, submitted: str | None) -> bool:
    return bool(row and submitted and hmac.compare_digest(row.csrf_token, submitted))
