"""Transaction PIN: hashing, validation, verify, lockout (bashey/pin.py)."""

import threading
from datetime import UTC, datetime, timedelta

import pytest

from bashey import pin as pins
from bashey.models import PinEvent, User

from .conftest import needs_db

PEPPER = "test-pin-pepper-test-pin-pepper-0123456789"  # matches conftest PIN_PEPPER
PIN = "731942"


# --------------------------------------------------------------------------- pure


def test_hash_format_salt_and_pepper():
    a, b = pins.hash_pin(PEPPER, PIN), pins.hash_pin(PEPPER, PIN)
    assert a != b  # a fresh random salt every time
    assert a.startswith("scrypt$16384$8$1$") and PIN not in a
    assert pins.matches(PEPPER, PIN, a) and pins.matches(PEPPER, PIN, b)
    assert not pins.matches(PEPPER, "731943", a)
    assert not pins.matches("another-pepper-another-pepper-0123456789", PIN, a)  # pepper counts
    for stored in (None, "", "garbage", "bcrypt$1$2$3$x$y", "scrypt$x$8$1$AA==$AA=="):
        assert not pins.matches(PEPPER, PIN, stored)
    with pytest.raises(pins.PinError):
        pins.hash_pin(PEPPER, "12345")


@pytest.mark.parametrize(
    "new,confirm,code",
    [
        ("12345", "12345", "bad_format"),
        ("1234567", "1234567", "bad_format"),
        ("12a456", "12a456", "bad_format"),
        ("", "", "bad_format"),
        ("731942", "731943", "mismatch"),
        ("000000", "000000", "weak"),
        ("123456", "123456", "weak"),
        ("654321", "654321", "weak"),
    ],
)
def test_new_pin_rules(new, confirm, code):
    with pytest.raises(pins.PinError) as exc:
        pins.validate_new_pin(new, confirm)
    assert exc.value.code == code


def test_valid_new_pin_and_lock_message():
    assert pins.validate_new_pin(" 731942 ", "731942") == PIN
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    assert pins.lock_message(now + timedelta(minutes=30), now).endswith("in 30 minutes.")
    assert pins.lock_message(now + timedelta(seconds=61), now).endswith("in 2 minutes.")
    assert pins.lock_message(now + timedelta(seconds=5), now).endswith("in 1 minute.")


# --------------------------------------------------------------------------- database


def _user(db, user_id) -> User:
    db.expire_all()
    return db.get(User, user_id)


def _verify(db, user, pin=PIN, now=None):
    return pins.verify(db, user_id=user.id, pin=pin, pepper=PEPPER, now=now)


@needs_db
def test_set_and_verify_pin(db, make_user):
    user, _ = make_user(pin=None)
    assert _verify(db, user).code == "not_set"
    event = pins.set_pin(db, user_id=user.id, pin=PIN, pepper=PEPPER, kind="set")
    assert isinstance(event, PinEvent) and event.kind == "set"
    row = _user(db, user.id)
    assert row.pin_hash.startswith("scrypt$") and PIN not in row.pin_hash
    assert row.pin_set_at is not None and row.pin_failed_attempts == 0
    assert _verify(db, user).ok
    check = _verify(db, user, "000001")
    assert (check.ok, check.code, check.attempts_left) == (False, "wrong", 4)
    assert check.message == "Wrong PIN. 4 attempts left."
    assert _verify(db, user, "12").code == "bad_format"  # not counted
    assert _user(db, user.id).pin_failed_attempts == 1


@needs_db
def test_five_failures_lock_for_30_minutes_and_success_resets(db, make_user):
    user, _ = make_user(pin=None)
    pins.set_pin(db, user_id=user.id, pin=PIN, pepper=PEPPER, kind="set")
    now = datetime.now(UTC)

    # A success resets the counter: 4 wrong, 1 right, then 4 more wrong are still allowed.
    for _ in range(4):
        assert _verify(db, user, "000001", now).code == "wrong"
    assert _verify(db, user, PIN, now).ok
    assert _user(db, user.id).pin_failed_attempts == 0
    for i in range(4):
        assert _verify(db, user, "000001", now).attempts_left == 4 - i

    # The 5th wrong PIN in a row locks for 30 minutes.
    locked = _verify(db, user, "000001", now)
    assert locked.code == "locked" and "30 minutes" in locked.message
    row = _user(db, user.id)
    assert row.pin_locked_until == now + timedelta(minutes=30)
    assert row.pin_failed_attempts == 0

    # While locked, even the right PIN is refused, and the remaining time is shown.
    later = now + timedelta(minutes=12)
    check = _verify(db, user, PIN, later)
    assert check.code == "locked" and check.message.endswith("in 18 minutes.")

    # After 30 minutes the right PIN works again and clears the lock.
    assert _verify(db, user, PIN, now + timedelta(minutes=30, seconds=1)).ok
    row = _user(db, user.id)
    assert row.pin_locked_until is None and row.pin_failed_attempts == 0


@needs_db
def test_setting_a_new_pin_clears_the_lock(db, make_user):
    user, _ = make_user(pin=None)
    pins.set_pin(db, user_id=user.id, pin=PIN, pepper=PEPPER, kind="set")
    for _ in range(5):
        _verify(db, user, "000001")
    assert pins.is_locked(_user(db, user.id))
    pins.set_pin(db, user_id=user.id, pin="482915", pepper=PEPPER, kind="reset")
    assert not pins.is_locked(_user(db, user.id))
    assert _verify(db, user, "482915").ok and not _verify(db, user, PIN).ok


@needs_db
def test_parallel_guesses_cannot_exceed_the_limit(Session, db, make_user):
    user, _ = make_user(pin=None)
    pins.set_pin(db, user_id=user.id, pin=PIN, pepper=PEPPER, kind="set")
    results, barrier = [], threading.Barrier(12)

    def guess(i):
        with Session() as s:
            barrier.wait()
            results.append(pins.verify(s, user_id=user.id, pin=f"{100000 + i}", pepper=PEPPER))

    threads = [threading.Thread(target=guess, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    codes = sorted(r.code for r in results)
    # Rows are locked per check: exactly 4 counted wrong, the 5th locks, the rest are refused.
    assert codes.count("wrong") == 4 and codes.count("locked") == 8
    assert pins.is_locked(_user(db, user.id))
