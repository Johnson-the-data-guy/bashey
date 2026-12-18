"""Configuration from environment variables only.

The web process needs every REQUIRED variable; the worker needs DATABASE_URL, REDIS_URL and
BASE_URL (see bashey/worker.py). Missing values stop the process with a clear message.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from email.utils import parseaddr

from .support import support_address

REQUIRED = (
    "DATABASE_URL",
    "SECRET_KEY",
    "PORT",
    "RELEASE",
    "BASE_URL",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "PIN_PEPPER",
)


class ConfigError(RuntimeError):
    pass


def normalise_db_url(url: str) -> str:
    """Accept plain postgres:// URLs and point SQLAlchemy at the psycopg 3 driver."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


@dataclass(frozen=True)
class Settings:
    database_url: str
    secret_key: str
    port: int
    release: str
    base_url: str
    google_client_id: str
    google_client_secret: str
    pin_pepper: str  # HMAC key applied to transaction PINs before hashing (bashey/pin.py)
    paystack_secret_key: str | None
    paystack_public_key: str | None
    redis_url: str | None
    log_level: str
    env: str
    trusted_proxies: str
    brevo_api_key: str | None
    support_email: str | None = None
    fx_enabled: bool = True  # FX_ENABLED: kill switch for currency conversions
    session_idle_minutes: int = 10  # signed out after this long with no activity
    session_max_hours: int = 12  # and this long after signing in, whatever the activity

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def paystack_enabled(self) -> bool:
        return bool(self.paystack_secret_key and self.paystack_public_key)

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")


def require_env(names: tuple[str, ...] | list[str], process: str) -> None:
    """Exit with a readable message if any of `names` is unset or empty."""
    missing = [n for n in names if not os.environ.get(n, "").strip()]
    if missing:
        msg = (
            f"[bashey] {process} cannot start: missing required environment variable(s): "
            f"{', '.join(missing)}. See .env.example."
        )
        print(msg, file=sys.stderr, flush=True)
        raise ConfigError(msg)


def _fail(process: str, problem: str) -> None:
    msg = f"[bashey] {process} cannot start: {problem}"
    print(msg, file=sys.stderr, flush=True)
    raise ConfigError(msg)


def check_support_env(process: str) -> str | None:
    """SUPPORT_EMAIL is optional (the Help & support links are hidden without it), but if set it
    must be an address. Returns the bare address."""
    try:
        return support_address(os.environ.get("SUPPORT_EMAIL"))
    except ValueError as exc:
        _fail(process, str(exc))


def check_brevo_env(process: str) -> None:
    """BREVO_API_KEY is optional, but if set Brevo needs MAIL_FROM (the sender of every alert,
    verified in Brevo: "alerts@example.com" or "Bashey <alerts@example.com>") and SUPPORT_EMAIL
    (used as Reply-To, so replies to an alert reach people who can answer them)."""
    check_support_env(process)
    if os.environ.get("BREVO_API_KEY", "").strip():
        require_env(("MAIL_FROM", "SUPPORT_EMAIL"), process)
        _, addr = parseaddr(os.environ["MAIL_FROM"])
        if "@" not in addr:
            _fail(process, "MAIL_FROM must contain an email address")


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def env_flag(name: str, default: bool, process: str = "web") -> bool:
    """An on/off variable. Unset or empty means `default`; anything not clearly on or off stops
    the process, so a typo in a kill switch can't silently leave the feature running."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    _fail(process, f"{name} must be true or false (got {raw!r})")


def _whole_number(process: str, name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdigit() or not low <= int(raw) <= high:
        _fail(process, f"{name} must be a whole number from {low} to {high}")
    return int(raw)


def session_limits(process: str) -> tuple[int, int]:
    """(SESSION_IDLE_MINUTES, SESSION_MAX_HOURS), both optional. Defaults 10 minutes, 12 hours."""
    idle = _whole_number(process, "SESSION_IDLE_MINUTES", 10, 2, 1440)
    max_hours = _whole_number(process, "SESSION_MAX_HOURS", 12, 1, 720)
    if idle >= max_hours * 60:
        _fail(process, "SESSION_IDLE_MINUTES must be shorter than SESSION_MAX_HOURS")
    return idle, max_hours


def load_settings() -> Settings:
    require_env(REQUIRED, "web")
    check_brevo_env("web")
    env = os.environ
    try:
        port = int(env["PORT"])
    except ValueError as exc:
        print("[bashey] web cannot start: PORT must be an integer", file=sys.stderr, flush=True)
        raise ConfigError("PORT must be an integer") from exc
    if len(env["SECRET_KEY"]) < 32:
        print(
            "[bashey] web cannot start: SECRET_KEY must be at least 32 characters",
            file=sys.stderr,
            flush=True,
        )
        raise ConfigError("SECRET_KEY too short")
    if len(env["PIN_PEPPER"]) < 32:
        _fail("web", "PIN_PEPPER must be at least 32 characters")
    if env["PIN_PEPPER"] == env["SECRET_KEY"]:
        _fail("web", "PIN_PEPPER must be different from SECRET_KEY")
    idle_minutes, max_hours = session_limits("web")
    return Settings(
        database_url=normalise_db_url(env["DATABASE_URL"].strip()),
        secret_key=env["SECRET_KEY"],
        port=port,
        release=env["RELEASE"].strip(),
        base_url=env["BASE_URL"].strip().rstrip("/"),
        google_client_id=env["GOOGLE_CLIENT_ID"].strip(),
        google_client_secret=env["GOOGLE_CLIENT_SECRET"].strip(),
        pin_pepper=env["PIN_PEPPER"],
        paystack_secret_key=env.get("PAYSTACK_SECRET_KEY", "").strip() or None,
        paystack_public_key=env.get("PAYSTACK_PUBLIC_KEY", "").strip() or None,
        redis_url=env.get("REDIS_URL", "").strip() or None,
        log_level=env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        env=env.get("ENV", "prod").strip().lower() or "prod",
        trusted_proxies=env.get("TRUSTED_PROXIES", "127.0.0.1").strip() or "127.0.0.1",
        brevo_api_key=env.get("BREVO_API_KEY", "").strip() or None,
        support_email=check_support_env("web"),
        fx_enabled=env_flag("FX_ENABLED", True),
        session_idle_minutes=idle_minutes,
        session_max_hours=max_hours,
    )
