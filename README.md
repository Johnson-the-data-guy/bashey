# Bashey (test mode)

Bashey is a **fictional** demo wallet built to test infrastructure. It handles **no real money**.
You sign in with Google and get a random 10-digit account number. You can top up through Paystack
in TEST mode (or "simulate" when no keys are set) and send money to other users by account number.
Every movement is written to a double-entry ledger in Postgres. Receipts (page and PDF) are built
on demand, and a background worker emails sign-in, transfer and deposit alerts through Brevo.

Stack: Python 3.12, FastAPI, Jinja2, Tailwind (CDN), PostgreSQL (SQLAlchemy 2 + Alembic),
gunicorn + uvicorn workers, RQ + Redis (optional), ReportLab for PDFs, Brevo for email.

Pages: landing/sign-in, home, fund, send (steps + success), activity (with a transaction summary
sheet), and receipts (`/receipts/<reference>` and `.pdf`). Design references for the email and
receipt layouts are in `docs/design/` (`email-alert.png.jpeg`, `receipt-transfer.png.jpeg`,
`receipt-deposit.png.jpeg`); amounts are always shown in ₦.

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

# 6. Optional: worker (needs REDIS_URL). Without it, alerts are sent inline by the web process.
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
| **web** | `gunicorn -k uvicorn.workers.UvicornWorker -b 0.0.0.0:$PORT -w 2 --graceful-timeout 30 bashey.main:app` | required: `DATABASE_URL SECRET_KEY PORT RELEASE BASE_URL GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET`; optional: `PAYSTACK_SECRET_KEY PAYSTACK_PUBLIC_KEY REDIS_URL BREVO_API_KEY MAIL_FROM LOG_LEVEL ENV TRUSTED_PROXIES` |
| **worker** (optional) | `python -m bashey.worker` (RQ queue `alerts`) | required: `DATABASE_URL REDIS_URL BASE_URL`; optional: `BREVO_API_KEY MAIL_FROM LOG_LEVEL` |
| **migrate** (one-off, per deploy) | `alembic upgrade head` | `DATABASE_URL` |

- Missing required variables: the process exits immediately and names each one.
- The web process is **stateless**. Sessions, OAuth state and idempotency keys all live in
  Postgres, so you can run as many copies as you like behind a load balancer. Every copy needs
  the same `SECRET_KEY`.
- `MAIL_FROM` is required only when `BREVO_API_KEY` is set. The web process also needs the Brevo
  variables if you run without Redis, because it then sends alerts itself.
- **SIGTERM:** gunicorn stops accepting connections, lets in-flight requests finish (up to
  `--graceful-timeout`), and the app disposes its DB pool. The RQ worker stops taking jobs,
  finishes the one it's running, then exits. A second signal forces it to stop.
- **Stateless receipts:** receipt PDFs are generated in memory from the database on every
  request. Nothing is written to disk, so any app copy can serve any receipt.
- **Logs:** one JSON object per line on stdout, with `time level logger msg request_id` and, for
  requests, `method path status duration_ms client_ip`. Query strings, cookies, tokens,
  Authorization headers and email bodies are never logged. Leave gunicorn's access log off (the default), because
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

1. Create a free Brevo account.
2. **Senders, domains & dedicated IPs → Senders → Add a sender.** Verify the address by clicking
   the link Brevo emails you. Better still, authenticate a domain you own (DKIM/DMARC) so alerts
   don't land in spam.
3. **SMTP & API → API keys → Generate a new API key.** Put it in `BREVO_API_KEY`.
4. Set `MAIL_FROM` to the verified sender, e.g. `Bashey <alerts@yourdomain.com>`.

Without a key, alerts aren't sent. The app logs the alert type, a masked address and the subject,
never the body.

**Three alert types, one design** (`templates/emails/alert.html` and `alert.txt`):
- **Sign-in:** on every login, with the time and a rough device such as "Chrome on Windows".
- **Transfer:** to both people.
- **Deposit:** after a confirmed funding.

The design is a 600px white card with inline CSS only and the light logo loaded from
`BASE_URL/static/brand/bashey-logo-light.png`, so that URL must be publicly reachable. Every alert
has a plain-text version. Transfer and deposit alerts attach the receipt PDF. Emails never contain
full account numbers, balances, sign-in links or secrets.

**At most one email per event per person.** Each `(kind, event, recipient)` has one
`email_alerts` row, which is claimed before Brevo is called. Retries (10s, 1m, 5m, 15m) happen only
when Brevo definitely didn't take the email (connection refused, 429, 5xx). A timeout after
sending is marked `unknown` and not retried, so it can never produce a duplicate.

---

## How one email flows

Example: a transfer alert.

```
POST /send/confirm ──▶ Postgres COMMIT ──▶ RPUSH to Redis "alerts" (x2) ──▶ RQ worker ──▶ Brevo API ──▶ inbox
```

1. **Enqueue.** After the transfer commits, the web process enqueues two jobs on the Redis
   queue `alerts`, one per person: `send_alert("transfer", <transfer id>, <user id>)`. Then it
   redirects the browser straight away. RQ will run a job again if it's enqueued twice or
   retried; that's safe because of the claim in step 2.
2. **Claim.** The worker (`python -m bashey.worker`) picks a job up and inserts the
   `email_alerts` row if it's missing. It then *claims* the row
   (`pending|retry → sending`) and commits. A job that can't claim the row stops there.
3. **Build.** The worker rebuilds the receipt from Postgres, renders the HTML and text versions
   (`templates/emails/`), and builds the PDF with ReportLab.
4. **Send.** It POSTs to `https://api.brevo.com/v3/smtp/email` with the PDF attached, then records
   the outcome: `sent`, `retry` (RQ runs it again later), `failed` or `unknown`.

If `REDIS_URL` isn't set, steps 2–4 run in the web process right after the response is sent, with
no retries. If Redis is set but unreachable, the app falls back to the same inline path. The
request itself never fails because of email.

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
6. **Jobs.** The app queues one transfer alert per person (see "How one email flows" above).
7. **Response.** A `303` redirect to `/send/success/<reference>`, followed by one JSON log line
   (`status`, `duration_ms`, `request_id`). nginx relays it to the browser.

## Data model (short)

- `users`
- `accounts` (balance in **integer kobo**, `CHECK >= 0` for user accounts)
- `transfers`, unique `(sender, idempotency_key)`
- `fundings`, unique Paystack `reference`
- `ledger_entries`: every movement writes exactly one debit and one credit
- `login_events`: one row per sign-in, with a coarse device label (the raw User-Agent is never
  stored)
- `email_alerts`, unique `(kind, event_id, user_id)`
- `sessions`, where the id is an HMAC of the cookie token

Receipts aren't stored. They're built from `transfers` / `fundings` on each request.

A system account `0000000000` ("Paystack settlement") takes the debit side of every top-up, so
total credits always equal total debits. The tests assert that, and that each account's balance
equals its ledger sum.
