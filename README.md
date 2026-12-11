# Bashey (test mode)

Bashey is a **fictional** demo wallet built to test infrastructure. It handles **no real money**.
You sign in with Google and get a random 10-digit account number. You can top up through Paystack
in TEST mode, or with a "simulate" button when no keys are set, and send money to other Bashey
users by account number. Every movement is written to a double-entry ledger in Postgres. After
each transfer a background worker writes a receipt and emails both people through Brevo.

Stack: Python 3.12, FastAPI, Jinja2, Tailwind (CDN), PostgreSQL (SQLAlchemy 2 + Alembic),
gunicorn + uvicorn workers, optional RQ + Redis.

---

## Run locally

You need Python 3.12 and a Postgres 14+ you can create databases in. Redis is optional.

```bash
# 1. Python env + dependencies
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

# 2. Databases (one for the app, one throwaway for tests)
createdb bashey && createdb bashey_test

# 3. Config
cp .env.example .env          # then fill in SECRET_KEY and the Google client (see below)
set -a && source .env && set +a

# 4. Migrations: a separate step, never run at app start
alembic upgrade head

# 5. Web (auto-reload for local work only)
uvicorn bashey.main:app --reload --port "$PORT"
#    open http://localhost:8000

# 6. Optional: worker (needs REDIS_URL)
python -m bashey.worker

# 7. Tests (TEST_DATABASE_URL must point at a THROWAWAY database: tables are dropped)
pytest
```

Without `PAYSTACK_*` keys, the Fund page shows **Simulate funding**. That's the quickest way to
get money in and try transfers. To test with two users, sign in with a second Google account in a
private window.

Updating dependencies: edit `requirements.in`, then run `pip-compile --strip-extras requirements.in`
(and the same for `requirements-dev.in`).

---

## Processes and the environment each reads

| Process | Command | Reads |
|---|---|---|
| **web** | `gunicorn -k uvicorn.workers.UvicornWorker -b 0.0.0.0:$PORT -w 2 --graceful-timeout 30 bashey.main:app` | required: `DATABASE_URL SECRET_KEY PORT RELEASE BASE_URL GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET`; optional: `PAYSTACK_SECRET_KEY PAYSTACK_PUBLIC_KEY REDIS_URL BREVO_API_KEY BREVO_SENDER_EMAIL LOG_LEVEL ENV TRUSTED_PROXIES` |
| **worker** (optional) | `python -m bashey.worker` | required: `DATABASE_URL REDIS_URL`; optional: `BREVO_API_KEY BREVO_SENDER_EMAIL LOG_LEVEL` |
| **migrate** (one-off, per deploy) | `alembic upgrade head` | `DATABASE_URL` |

- Missing required variables: the process exits immediately and names each one.
- The web process is **stateless**. Sessions, OAuth state and idempotency keys all live in
  Postgres, so you can run as many copies as you like behind a load balancer. Every copy needs
  the same `SECRET_KEY`.
- **SIGTERM:** gunicorn stops accepting connections, lets in-flight requests finish (up to
  `--graceful-timeout`), and the app disposes its DB pool. The RQ worker finishes its current job,
  then exits.
- **Logs:** one JSON object per line on stdout, with `time level logger msg request_id` and, for
  requests, `method path status duration_ms client_ip`. Query strings, cookies, tokens and
  Authorization headers are never logged. Leave gunicorn's access log off (the default), because
  the app writes its own.
- **Health checks:** `GET /health` is liveness only. It returns `{"status":"ok","release":...}`
  and never touches the DB. `GET /ready` checks Postgres (and Redis, if configured) and returns
  503 if either is unreachable. Point the load balancer's health check at `/ready`, and process
  supervisors at `/health`.

---

## Google OAuth client

1. Google Cloud console → **APIs & Services → OAuth consent screen**. Choose *External*, fill in
   the app name and support email, and add your Google accounts as **test users** while the app
   is in "Testing".
2. **Credentials → Create credentials → OAuth client ID → Web application.**
3. **Authorized redirect URIs.** The format is exactly `BASE_URL` + `/auth/google/callback`:
   - local: `http://localhost:8000/auth/google/callback`
   - server: `https://bashey.example.com/auth/google/callback`

   The scheme, host, port and path must match `BASE_URL` character for character, with no
   trailing slash. Google only accepts `http://` for `localhost`; anything else needs `https://`.
4. Copy the client ID and secret into `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.

Scopes requested: `openid email profile`. The app uses PKCE and a single-use `state` that is
stored server-side.

## Paystack (TEST mode)

1. Create a Paystack account. You don't need to activate it to use test mode.
2. **Settings → API Keys & Webhooks.** Copy the **Test Secret Key** (`sk_test_…`) and **Test
   Public Key** (`pk_test_…`) into `PAYSTACK_SECRET_KEY` / `PAYSTACK_PUBLIC_KEY`.
3. **Test Webhook URL** = `BASE_URL/webhooks/paystack`, e.g.
   `https://bashey.example.com/webhooks/paystack`. Paystack must be able to reach it from the
   internet, so use a tunnel for local testing. Paystack also publishes the IPs its webhooks come
   from; you can allow-list those at nginx or the firewall.
4. Pay with one of Paystack's documented test cards.

How money moves: `POST /fund` creates a *pending* funding row and asks Paystack for a checkout URL
(**initialize**). The user is **redirected** to Paystack and back to `/fund/callback`, which calls
**verify** only to show status. **The balance is credited only by the webhook.** The webhook
checks `x-paystack-signature` = HMAC-SHA512(secret key, raw body), then credits a pending funding
exactly once. Replays return `"duplicate"`, and the amount and currency must match what was
initialised.

## Brevo (email alerts)

Create an API key (**SMTP & API → API keys**) and verify a sender address (**Senders**). Set
`BREVO_API_KEY` and `BREVO_SENDER_EMAIL` for the worker (and for web too, if you run without
Redis). Without a key, alerts are logged with a masked address instead of being sent.

Each transfer gets at most one email per person. Each `(transfer, sender|recipient)` pair gets an
`email_alerts` row, which is claimed before Brevo is called. Retries (10s, 1m, 5m, 15m) happen
only when Brevo definitely didn't take the email (connection refused, 429, 5xx). A timeout after
sending is marked `unknown` and is not retried, so it can never produce a duplicate email.

---

## How one request flows

Example: *"Confirm and send"* (`POST /send/confirm`).

```
browser ──HTTPS──▶ nginx (TLS, LB) ──HTTP──▶ gunicorn ─▶ uvicorn worker ─▶ FastAPI app ─▶ Postgres
                                                                                   └──▶ Redis ─▶ RQ worker ─▶ Brevo
```

1. **Browser → nginx.** TLS ends at nginx. It picks a healthy app server (by `/ready`) and forwards
   the request with `X-Forwarded-For` (client IP), `X-Forwarded-Proto: https` and, optionally,
   `X-Request-ID`.
2. **nginx → gunicorn.** The gunicorn master hands the connection to one of its uvicorn workers.
3. **Middleware.** The app trusts the `X-Forwarded-*` headers only if the TCP peer is in
   `TRUSTED_PROXIES`, so the real client IP and `https` scheme are recovered. It then assigns a
   request id and sets security headers (CSP with a per-request nonce, `nosniff`, `DENY` framing,
   HSTS over https).
4. **Session.** The `bashey_sid` cookie (HttpOnly, SameSite=Lax, Secure over https) is HMAC'd and
   looked up in `sessions`. The form's CSRF token must match the one stored in that session.
5. **Transfer (one Postgres transaction).**
   - Look up the idempotency key. If it was seen before, return the first result.
   - `SELECT … FOR UPDATE` both account rows, in id order.
   - Re-check the balance.
   - Insert the transfer, one debit and one credit ledger row, and update both balances.
   - `COMMIT`.
6. **Jobs.** With Redis, the app enqueues a receipt job and two email jobs on queue `receipts`, and
   the worker runs them later. Without Redis, they run inline after the response is sent.
7. **Response.** A `303` redirect to `/send/success/<reference>`, followed by one JSON log line
   (`status`, `duration_ms`, `request_id`). nginx relays it to the browser.

## Data model (short)

- `users`
- `accounts` (balance in **integer kobo**, `CHECK >= 0` for user accounts)
- `transfers`, unique `(sender, idempotency_key)`
- `fundings`, unique Paystack `reference`
- `ledger_entries`: every movement writes exactly one debit and one credit
- `receipts`, unique `transfer_id`
- `email_alerts`, unique `(transfer_id, role)`
- `sessions`, where the id is an HMAC of the cookie token

A system account `0000000000` ("Paystack settlement") takes the debit side of every top-up, so
total credits always equal total debits. The tests assert that, and that each account's balance
equals its ledger sum.
