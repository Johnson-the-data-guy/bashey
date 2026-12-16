# Bashey (test mode)

Bashey is a **fictional demo bank** built to test infrastructure. It moves **no real money**.
You sign in with Google, get a random 10-digit account number, add funds through Paystack in
TEST mode (or with a "Simulate funding" button), and send money to other users. Every movement
goes to a double-entry ledger in Postgres. A background worker emails alerts through Brevo.

## Requirements

- **Python 3.12.** `requirements.txt` and `requirements-dev.txt` are compiled with pip-compile for
  3.12, and ruff targets `py312`.
- **PostgreSQL 13 or newer.** The first migration calls `gen_random_uuid()`, which is built in from
  13. These steps were checked against PostgreSQL 16. You need a role that can create databases.
- **Redis 6.2 or newer: optional.** This is the minimum for RQ 3.1. Without `REDIS_URL`, the web
  process sends email alerts itself after each response, with no retries, and you don't run the
  worker. These steps were checked against Redis 8.

## Run locally

Run every command from the repo root.

```bash
# 1. Virtualenv
python3.12 -m venv .venv
source .venv/bin/activate

# 2. Dependencies
pip install -r requirements.txt

# 3. Config
cp .env.example .env
```

Edit `.env`. To start the web process you need `DATABASE_URL`, `SECRET_KEY`, `PORT`, `RELEASE`,
`BASE_URL`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `PIN_PEPPER`. Use placeholders like
these and never commit `.env`:

```bash
DATABASE_URL=postgresql://<db-user>:<db-password>@127.0.0.1:5432/bashey
SECRET_KEY=<at least 32 random characters>
BASE_URL=http://localhost:8000
GOOGLE_CLIENT_ID=<your-client-id>.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=<your-client-secret>
PIN_PEPPER=<at least 32 random characters, different from SECRET_KEY>
REDIS_URL=redis://127.0.0.1:6379/0          # optional
```

Generate `SECRET_KEY` and `PIN_PEPPER` (two different values) with
`python -c "import secrets; print(secrets.token_urlsafe(48))"`. `PIN_PEPPER` is mixed into every
transaction PIN before hashing; changing it invalidates every PIN (users reset theirs with
"Forgot PIN").
`PORT=8000` and `RELEASE=local` are already set in the example file. The Paystack and Brevo
variables are optional (see [Third-party setup](#third-party-setup)).

Load `.env` into each terminal you use. The app reads only real environment variables; it does
not read `.env` by itself.

```bash
set -a; source .env; set +a
```

Because the file is sourced by bash, quote any value that contains spaces or `<` `>`, for example
`MAIL_FROM="Bashey <alerts@yourdomain.com>"`.

```bash
# 4. Databases: one for the app, one throwaway for tests
createdb -h 127.0.0.1 -U <db-user> bashey
createdb -h 127.0.0.1 -U <db-user> bashey_test

# 5. Migrations: a separate step, never run at app start
alembic upgrade head

# 6. Web process, auto-reload. Open http://localhost:8000
uvicorn bashey.main:app --reload --port "$PORT"

# 7. Worker, in a second terminal (activate .venv and source .env there too). Needs REDIS_URL.
python -m bashey.worker
```

If a required variable is missing, the web process and worker exit at once and name it. The
worker needs `DATABASE_URL`, `REDIS_URL` and `BASE_URL`.

`GET /health` returns `{"status":"ok",...}`. `GET /ready` also checks Postgres, and Redis if it is
set. Without Paystack keys, the Fund page shows **Simulate funding**: this is the quickest way to
get a balance and try transfers.

## Run the tests

```bash
pip install -r requirements-dev.txt
set -a; source .env; set +a
pytest
```

`TEST_DATABASE_URL` must point at a **throwaway** Postgres database, such as `bashey_test` above
(`postgresql://<db-user>:<db-password>@127.0.0.1:5432/bashey_test`). The test suite downgrades it
to an empty schema, migrates it to head and truncates tables between tests, so never point it at
`bashey` or any database you want to keep. If `TEST_DATABASE_URL` is unset, the database tests
are skipped, not failed. Google, Paystack and Brevo are mocked: the tests never call them.

## Third-party setup

### Google OAuth client (required to sign in)

1. In the [Google Cloud console](https://console.cloud.google.com/), open **APIs & Services →
   OAuth consent screen** (shown as **Google Auth Platform** in newer consoles). Choose
   **External** and fill in the app name and support email.
2. Leave the publishing status on **Testing**. Under **Test users** (the **Audience** page in
   newer consoles), add every Google account that will sign in. In Testing mode, only those
   accounts can sign in.
3. Go to **Credentials → Create credentials → OAuth client ID → Web application** (or
   **Clients → Create client**).
4. Under **Authorized redirect URIs**, add exactly `BASE_URL` + `/auth/google/callback`:
   - local: `http://localhost:8000/auth/google/callback`
   - server: `https://<your-domain>/auth/google/callback`

   The scheme, host, port and path must match `BASE_URL` exactly, with no trailing slash. Google
   allows plain `http://` only for `localhost`.
5. Copy the client ID and secret into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`.

The app requests the `openid email profile` scopes and uses PKCE. A Google account without a
verified email is refused.

### Paystack (optional, TEST keys only)

1. In the Paystack dashboard, go to **Settings → API Keys & Webhooks** and make sure you are in
   **Test** mode.
2. Copy the **Test Secret Key** (`sk_test_…`) into `PAYSTACK_SECRET_KEY` and the **Test Public
   Key** (`pk_test_…`) into `PAYSTACK_PUBLIC_KEY`. Never use live keys. If either variable is
   empty, the Fund page shows "Simulate funding" and `/webhooks/paystack` returns 404.
3. Set the **Test Webhook URL** to `BASE_URL` + `/webhooks/paystack`, for example
   `https://<your-domain>/webhooks/paystack`. Paystack must be able to reach it from the
   internet, so `localhost` will not work: use a tunnel to your machine and register the tunnel's
   URL.

The balance is credited **only by the webhook**, never by the redirect back to `/fund/callback`.
The webhook is verified with the `x-paystack-signature` header (HMAC-SHA512 of the raw body,
keyed with the secret key), so unsigned or wrongly signed calls get a 401.

### Brevo (optional, email alerts)

1. **Use an API key, not an SMTP key.** In Brevo, open **SMTP & API → API Keys** and generate a
   key. It starts with `xkeysib-`. The SMTP tab's keys start with `xsmtpsib-` and will **not**
   work: Bashey calls Brevo's HTTP API (`api.brevo.com/v3/smtp/email`), which rejects them. Put
   the key in `BREVO_API_KEY`.
2. **Verify the sender domain.** Under **Senders, Domains & Dedicated IPs → Domains**,
   authenticate the domain you send from (add the DNS records Brevo gives you). If the sender is
   unverified, Brevo rejects the email.
3. Set `MAIL_FROM` to an address on that domain, for example
   `MAIL_FROM="Bashey <alerts@yourdomain.com>"`. Set `SUPPORT_EMAIL` to the address that should
   receive replies. Both are required whenever `BREVO_API_KEY` is set.

Set these on the worker and on the web process. Without Redis, the web process sends the emails
itself. Without `BREVO_API_KEY`, no email is sent: the app logs only the alert type, a masked
address and the subject.

## Operations
## Operations

### Processes
| Process | Runs on | Start command | Listens on | Env vars |
|---|---|---|---|---|
| web | api1, api2 | `gunicorn -k uvicorn.workers.UvicornWorker -b 0.0.0.0:$PORT bashey.main:app` | 8000 | DATABASE_URL, SECRET_KEY and PIN_PEPPER (each the same on all servers), PORT, RELEASE, BASE_URL, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET; optional REDIS_URL, PAYSTACK_*, BREVO_API_KEY, MAIL_FROM, SUPPORT_EMAIL, SESSION_IDLE_MINUTES (default 10), SESSION_MAX_HOURS (default 12) |
| worker | api1, api2 | `python -m bashey.worker` | ✎ nothing | DATABASE_URL, REDIS_URL, BASE_URL; BREVO_API_KEY, MAIL_FROM, SUPPORT_EMAIL |
| Postgres | db1 | systemd | ✎ 5432 | — |
| Redis | db1 | systemd | ✎ 6379 | — |
| nginx | nginx VM | systemd | 443, 80 | — |

### Who connects to whom (✎ arrows point from caller to the door)
| From | To | Port | Path |
|---|---|---|---|
| Internet (users, Paystack webhook) | nginx | 443 | IGW |
| nginx | web | 8000 | inside VCN |
| web, worker | Postgres | 5432 | inside VCN |
| web, worker | Redis | 6379 | inside VCN |
| web | Google, Paystack | 443 | NAT |
| worker | Brevo | 443 | NAT |
| api1, api2, db1 | OS updates | 443/80 | NAT |

### Health
- `/health`: is the process alive? Used to check a deploy (RELEASE matches on both servers). ✎
- `/ready`: can it reach Postgres (and Redis)? Answers "should it get traffic?"

### Migrations
Back up first ✎, then run `alembic upgrade head` **once**, from one server, before the new code starts. New columns must be nullable or have a default (expand–contract).

### Logs
JSON to stdout → journal: ✎ `journalctl -u bashey-web` and `journalctl -u bashey-worker`

### One request traced
Ada sends ₦5,000 → nginx:443 → web:8000 (`web.py` 471) → Postgres: lock + debit/credit in one transaction (`ledger.py` 153) → 2 jobs to Redis → 303 to success page → worker → Brevo via NAT.