"""Google sign-in (OAuth 2.0 authorization code + PKCE) via Authlib.

State and the PKCE verifier live in a short-lived pre-login server-side session, so any app
copy behind the load balancer can finish the login.
"""

from __future__ import annotations

from authlib.common.security import generate_token
from authlib.integrations.httpx_client import OAuth2Client

from .config import Settings

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


class GoogleLoginError(RuntimeError):
    pass


def redirect_uri(settings: Settings) -> str:
    return f"{settings.base_url}/auth/google/callback"


def _client(settings: Settings) -> OAuth2Client:
    return OAuth2Client(
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        scope="openid email profile",
        redirect_uri=redirect_uri(settings),
        code_challenge_method="S256",
        timeout=10,
    )


def start(settings: Settings) -> tuple[str, str, str]:
    """Returns (authorization_url, state, code_verifier)."""
    verifier = generate_token(64)
    with _client(settings) as client:
        url, state = client.create_authorization_url(
            AUTHORIZE_URL, code_verifier=verifier, prompt="select_account"
        )
    return url, state, verifier


def finish(settings: Settings, *, code: str, code_verifier: str) -> dict:
    """Exchange the code and return Google's userinfo (sub, email, name, picture)."""
    try:
        with _client(settings) as client:
            client.fetch_token(TOKEN_URL, code=code, code_verifier=code_verifier)
            info = client.get(USERINFO_URL).json()
    except Exception as exc:
        raise GoogleLoginError("Google sign-in failed") from exc
    if not info.get("sub") or not info.get("email") or not info.get("email_verified"):
        raise GoogleLoginError("Google account has no verified email")
    return info
