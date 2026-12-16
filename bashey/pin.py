"""Transaction PINs: 6 digits, required to confirm every transfer and FX conversion.

Storage: never the PIN. users.pin_hash holds
    scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>
where hash = scrypt(HMAC-SHA256(PIN_PEPPER, pin), salt=16 random bytes per PIN). The pepper is a
server-side secret (env var, not in the database): a 6-digit PIN has only a million values, so
without it a leaked database could be brute-forced offline. Comparison is constant-time.

Lockout: each check locks the user row (SELECT ... FOR UPDATE), so parallel guesses can't get
past the limit. The 5th wrong PIN in a row locks PIN use for 30 minutes and resets the counter;
a correct PIN resets the counter. Every check commits its own transaction, before any money
row is touched.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import PinEvent, User

PIN_RE = re.compile(r"^[0-9]{6}$")
MAX_ATTEMPTS = 5
LOCK_FOR = timedelta(minutes=30)
SCRYPT_N, SCRYPT_R, SCRYPT_P, DKLEN = 2**14, 8, 1, 32  # ~16 MB, ~50 ms per check
WEAK_PINS = frozenset({d * 6 for d in "0123456789"} | {"123456", "654321"})


class PinError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PinCheck:
    ok: bool
    code: str  # ok | wrong | locked | not_set | bad_format
    message: str = ""
    attempts_left: int | None = None
    locked_until: datetime | None = None


# --------------------------------------------------------------------------- hashing


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _derive(pepper: str, pin: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    peppered = hmac.new(pepper.encode(), pin.encode(), hashlib.sha256).digest()
    return hashlib.scrypt(peppered, salt=salt, n=n, r=r, p=p, dklen=DKLEN)


def hash_pin(pepper: str, pin: str) -> str:
    if not PIN_RE.match(pin or ""):
        raise PinError("bad_format", "Your PIN must be exactly 6 digits")
    salt = secrets.token_bytes(16)
    digest = _derive(pepper, pin, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def matches(pepper: str, pin: str, stored: str | None) -> bool:
    """True if `pin` is the PIN behind `stored`. Constant-time on the derived key."""
    if not stored or not PIN_RE.match(pin or ""):
        return False
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt, digest = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
        candidate = _derive(pepper, pin, salt, int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, digest)


def validate_new_pin(pin: str, confirm: str) -> str:
    """The new PIN, or PinError with a message for the form."""
    pin, confirm = (pin or "").strip(), (confirm or "").strip()
    if not PIN_RE.match(pin):
        raise PinError("bad_format", "Your PIN must be exactly 6 digits")
    if not hmac.compare_digest(pin, confirm):
        raise PinError("mismatch", "The two PINs don't match")
    if pin in WEAK_PINS:
        raise PinError("weak", "That PIN is too easy to guess. Pick a less obvious one.")
    return pin


# --------------------------------------------------------------------------- state


def has_pin(user: User) -> bool:
    return bool(user.pin_hash)


def is_locked(user: User, now: datetime | None = None) -> bool:
    return bool(user.pin_locked_until and user.pin_locked_until > (now or datetime.now(UTC)))


def lock_message(locked_until: datetime, now: datetime | None = None) -> str:
    seconds = (locked_until - (now or datetime.now(UTC))).total_seconds()
    minutes = max(1, math.ceil(seconds / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return f"Too many wrong PINs. You can try again in {minutes} {unit}."


def _locked_user(db: Session, user_id: uuid.UUID) -> User:
    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise PinError("no_user", "We couldn't find your account")
    return user


def set_pin(db: Session, *, user_id: uuid.UUID, pin: str, pepper: str, kind: str) -> PinEvent:
    """Store a new PIN (kind: set | changed | reset) and clear any lockout. Commits.

    Callers check the rules first: `set` only when no PIN exists, `changed` after verifying
    the current PIN, `reset` after a recent Google sign-in.
    """
    hashed = hash_pin(pepper, pin)
    try:
        user = _locked_user(db, user_id)
        user.pin_hash = hashed
        user.pin_set_at = datetime.now(UTC)
        user.pin_failed_attempts = 0
        user.pin_locked_until = None
        event = PinEvent(user_id=user.id, kind=kind)
        db.add(event)
        db.commit()
        return event
    except Exception:
        db.rollback()
        raise


def verify(
    db: Session, *, user_id: uuid.UUID, pin: str, pepper: str, now: datetime | None = None
) -> PinCheck:
    """Check a PIN and record the result. Commits its own transaction; never raises for a
    wrong PIN. A badly formed entry (not 6 digits) isn't counted as an attempt."""
    now = now or datetime.now(UTC)
    try:
        user = _locked_user(db, user_id)
        if not has_pin(user):
            db.commit()
            return PinCheck(False, "not_set", "Set a transaction PIN first")
        if is_locked(user, now):
            until = user.pin_locked_until
            db.commit()
            return PinCheck(False, "locked", lock_message(until, now), locked_until=until)
        if not PIN_RE.match(pin or ""):
            db.commit()
            return PinCheck(False, "bad_format", "Enter your 6-digit PIN")
        if matches(pepper, pin, user.pin_hash):
            if user.pin_failed_attempts or user.pin_locked_until:
                user.pin_failed_attempts = 0
                user.pin_locked_until = None
            db.commit()
            return PinCheck(True, "ok")
        failures = (user.pin_failed_attempts or 0) + 1
        if failures >= MAX_ATTEMPTS:
            user.pin_failed_attempts = 0
            user.pin_locked_until = now + LOCK_FOR
            db.commit()
            until = user.pin_locked_until
            return PinCheck(False, "locked", lock_message(until, now), 0, until)
        user.pin_failed_attempts = failures
        db.commit()
        left = MAX_ATTEMPTS - failures
        return PinCheck(
            False,
            "wrong",
            f"Wrong PIN. {left} {'attempt' if left == 1 else 'attempts'} left.",
            attempts_left=left,
        )
    except Exception:
        db.rollback()
        raise
