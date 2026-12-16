"""App factory: middleware, health/ready, error pages.

Production:  gunicorn -k uvicorn.workers.UvicornWorker -b 0.0.0.0:$PORT bashey.main:app
Local:       uvicorn bashey.main:app --reload --port $PORT
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from . import db as dbmod
from . import sessions as sess
from .config import Settings, load_settings
from .logging_setup import configure_logging, request_id_var
from .web import ROOT, LoginRequired, render_error, router, templates

log = logging.getLogger("bashey")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def _csp(nonce: str) -> str:
    return "; ".join(
        [
            "default-src 'self'",
            f"script-src 'self' 'nonce-{nonce}' https://cdn.tailwindcss.com https://unpkg.com",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",  # Tailwind CDN injects <style>
            "font-src https://fonts.gstatic.com",
            "img-src 'self' data:",
            "connect-src 'self'",
            "form-action 'self' https://checkout.paystack.com",  # POST /fund redirects to Paystack
            "frame-ancestors 'none'",
            "base-uri 'none'",
            "object-src 'none'",
        ]
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("bashey web starting", extra={"release": settings.release})
        yield
        # SIGTERM: gunicorn/uvicorn stop accepting, finish in-flight requests, then run this.
        log.info("bashey web shutting down", extra={"release": settings.release})
        dbmod.get_engine(settings.database_url).dispose()

    app = FastAPI(
        title="Bashey (test mode)",
        debug=settings.is_dev,
        docs_url="/docs" if settings.is_dev else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.is_dev else None,
        lifespan=lifespan,
    )
    app.state.settings = settings

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if _REQUEST_ID_RE.match(incoming) else secrets.token_hex(8)
        token = request_id_var.set(rid)
        request.state.request_id = rid
        request.state.csp_nonce = secrets.token_urlsafe(16)
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            h = response.headers
            h["X-Request-ID"] = rid
            h["X-Content-Type-Options"] = "nosniff"
            h["X-Frame-Options"] = "DENY"
            h["Referrer-Policy"] = "strict-origin-when-cross-origin"
            h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            h["Cross-Origin-Opener-Policy"] = "same-origin"
            h.setdefault("Content-Security-Policy", _csp(request.state.csp_nonce))
            if request.url.scheme == "https":
                h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            if "text/html" in h.get("content-type", ""):
                h.setdefault("Cache-Control", "no-store")
            return response
        finally:
            # Path only: query strings can carry OAuth codes and payment references.
            log.info(
                "request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": status,
                    "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                    "client_ip": request.client.host if request.client else None,
                },
            )
            request_id_var.reset(token)

    @app.get("/health", include_in_schema=False)
    def health():
        """Liveness only. Never touches the database."""
        return {"status": "ok", "release": settings.release}

    @app.get("/ready", include_in_schema=False)
    async def ready():
        checks: dict[str, str] = {}
        ok = True
        try:
            await run_in_threadpool(dbmod.ping, settings.database_url)
            checks["database"] = "ok"
        except Exception as exc:
            ok, checks["database"] = False, "unreachable"
            log.warning("ready: database unreachable", extra={"error": type(exc).__name__})
        if settings.redis_url:
            from .jobs import redis_ping

            try:
                await run_in_threadpool(redis_ping, settings.redis_url)
                checks["redis"] = "ok"
            except Exception as exc:
                ok, checks["redis"] = False, "unreachable"
                log.warning("ready: redis unreachable", extra={"error": type(exc).__name__})
        body = {
            "status": "ok" if ok else "unavailable",
            "release": settings.release,
            "checks": checks,
        }
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        to = f"/?signed_out={exc.ended}" if exc.ended else "/"
        if request.headers.get("accept", "").startswith("application/json"):
            # Background lookups (/send/lookup, /fx/quote): the page's script follows this.
            response = JSONResponse({"error": "signed_out", "redirect": to}, status_code=401)
        else:
            response = RedirectResponse(to, status_code=303)
        if exc.ended:
            sess.clear_cookie(response, settings)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith(
            ("/webhooks/", "/send/lookup", "/session/status", "/session/ping")
        ):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        return render_error(request, exc.status_code, str(exc.detail))

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception):
        log.exception("unhandled error", extra={"path": request.url.path})
        return render_error(request, 500, "Something went wrong on our side.")

    app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")
    app.include_router(router)
    templates.env.globals["release"] = settings.release

    # Outermost: rewrite client IP and scheme from X-Forwarded-* only when the TCP peer is a
    # trusted proxy (nginx). TRUSTED_PROXIES takes IPs or CIDRs, comma-separated.
    trusted = [p.strip() for p in settings.trusted_proxies.split(",") if p.strip()]
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=trusted)
    return app


app = create_app()  # reads the environment; exits with a clear message if config is missing
