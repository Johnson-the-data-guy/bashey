"""/health never touches the DB; /ready does."""

from fastapi.testclient import TestClient

from .conftest import build_app, needs_db


def test_health_without_database(settings):
    app = build_app(settings, database_url="postgresql+psycopg://x:y@127.0.0.1:1/none")
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "release": "test"}


def test_ready_503_when_database_unreachable(settings):
    app = build_app(settings, database_url="postgresql+psycopg://x:y@127.0.0.1:1/none")
    with TestClient(app) as client:
        r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["checks"]["database"] == "unreachable"


def test_ready_503_when_redis_unreachable(settings):
    app = build_app(settings, database_url="postgresql+psycopg://x:y@127.0.0.1:1/none",
                    redis_url="redis://127.0.0.1:1/0")
    with TestClient(app) as client:
        r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["checks"]["redis"] == "unreachable"


@needs_db
def test_ready_ok_with_database(app):
    with TestClient(app) as client:
        r = client.get("/ready")
    assert r.status_code == 200
    assert r.json()["checks"] == {"database": "ok"}


def test_security_headers_and_request_id(settings):
    app = build_app(settings)
    with TestClient(app) as client:
        r = client.get("/health", headers={"X-Request-ID": "abc12345-test"})
    assert r.headers["x-request-id"] == "abc12345-test"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_forwarded_headers_only_from_trusted_proxy(settings):
    from fastapi import Request

    for trusted, expect in (("testclient", "203.0.113.9"), ("10.9.9.9", "testclient")):
        app = build_app(settings, trusted_proxies=trusted)

        @app.get("/_whoami")
        def whoami(request: Request):
            return {"ip": request.client.host, "scheme": request.url.scheme}

        with TestClient(app) as client:
            r = client.get("/_whoami", headers={"X-Forwarded-For": "203.0.113.9",
                                                "X-Forwarded-Proto": "https"})
        assert r.json()["ip"] == expect
