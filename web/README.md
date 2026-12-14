# Web frontend (optional, separate from the Claude Code workflow)

A small Flask app + single HTML page for evaluating job fit and drafting
cover letters/CV bullets outside Claude Code. Two modes:

- **`local`** — single user, no login, no credit limits. Run on your own machine.
- **`hosted`** (default) — email/password accounts, two tiers: **Free**
  (credits refill once a month) and **Pro** (a Dodo Payments subscription
  with a bigger monthly allowance). Needed if you put this on a public URL
  for more than yourself.

## Local mode

```bash
cd web
pip install -r requirements.txt
export APP_MODE=local
export ANTHROPIC_API_KEY=sk-ant-...
python app.py
```

Open http://127.0.0.1:5050. No signup — paste your profile, add applications,
evaluate/tailor. Local mode skips the landing page and goes straight to the
dashboard (`web/static/index.html`); it's a single-user tool, so there's
nothing to market.

A dark/light toggle lives in the dashboard's sidebar; it follows the OS
preference by default and remembers your choice in the browser
(`localStorage`, so it won't follow you across devices).

## Hosted mode

In hosted mode, `/` serves a marketing landing page
(`web/static/landing.html`) and the dashboard moves to `/app`. Both honor the
same dark/light toggle and preference.

```bash
cp .env.example .env   # fill in ANTHROPIC_API_KEY, SECRET_KEY at minimum
export $(grep -v '^#' .env | xargs)
python app.py
```

Without `DODO_PAYMENTS_API_KEY`/`DODO_PAYMENTS_WEBHOOK_KEY`/`DODO_PRO_PRODUCT_ID`
set, billing is simply disabled — signup still grants `FREE_CREDITS` (refilled
monthly) and the app runs free-tier-only.

To enable the Pro subscription:
1. Create a [Dodo Payments](https://dodopayments.com) account. In **Developer
   → API Keys**, create a key (use test mode first - keys are prefixed
   `dodo_test_` / `dodo_live_`, and test/live products, keys and webhooks are
   fully separate).
2. In **Products**, create the Pro subscription product; copy its id
   (`pdt_...`) into `DODO_PRO_PRODUCT_ID`.
3. In **Developer → Webhooks**, add an endpoint at
   `<your-domain>/api/billing/webhook`. Copy its signing secret (`whsec_...`)
   into `DODO_PAYMENTS_WEBHOOK_KEY`.
4. Set `DODO_PAYMENTS_API_KEY`, `DODO_ENVIRONMENT` (`test_mode` while testing,
   `live_mode` to go live), `PRO_MONTHLY_CREDITS` and `DODO_PRO_PRICE_LABEL`
   (display text only) in `.env`.
5. For local webhook testing, the Dodo CLI's `dodo wh listen` forwards
   test-mode events to your local server.

Free-tier credits refill once per calendar month (see
`db.refill_free_credits`); Pro credits reset to `PRO_MONTHLY_CREDITS` on each
subscription renewal, via the webhook.

In production run behind `gunicorn` and a reverse proxy with TLS. Set
`TRUSTED_PROXY_HOPS=1` (or however many proxies sit in front of the app) so
rate limiting and the per-IP signup cap see the real client IP from
`X-Forwarded-For` instead of the proxy's own address:

```bash
TRUSTED_PROXY_HOPS=1 gunicorn -w 1 -b 127.0.0.1:5050 app:app
```

Keep `-w 1` (one worker): the rate limiter and signup cap use in-process
memory, so running multiple workers lets each one track its own counters
instead of sharing them, weakening both limits. For more than one worker,
point `Limiter(..., storage_uri=...)` in `app.py` at Redis first.

`DATABASE_PATH` is a SQLite file, used when `DATABASE_URL` is unset — fine
for one small deployment on a host with persistent disk. Set `DATABASE_URL`
to a Postgres connection string to use Postgres instead (required on
serverless hosts with no persistent disk, Vercel included - see below).

### Deploying on Vercel

Vercel's functions have no persistent filesystem, so `DATABASE_URL` (a
Postgres connection string - e.g. Vercel Postgres/Neon via the Storage tab,
or Supabase) is required; the app refuses to start on Vercel without it
rather than silently losing data to an ephemeral `/tmp` SQLite file.

```bash
cd web
vercel link                 # one-time
vercel env add DATABASE_URL production        # paste your Postgres URL
vercel env add ANTHROPIC_API_KEY production
vercel env add SECRET_KEY production           # python -c "import secrets;print(secrets.token_hex(32))"
vercel env add PUBLIC_URL production           # your vercel.app URL (or custom domain)
vercel env add TRUSTED_PROXY_HOPS production    # value: 1
vercel env add RATELIMIT_STORAGE_URI production # redis://... (e.g. Upstash free tier)
vercel deploy --prod
```

`web/vercel.json` + `web/api/index.py` wire the Flask app up as a single
serverless function serving every route (see those files' comments). Add the
Dodo Payments env vars above the same way once you're ready to enable billing.

## What it does and doesn't do

- Calls `ANTHROPIC_API_KEY` server-side (your key — hosted users spend your
  balance, which is what credits meter).
- Does **not** run `/apply`, `/rank`, etc. from the main Claude Code workflow.
  It's a simpler, two-action subset (evaluate fit, tailor CV+letter) meant for
  a browser instead of Claude Code.
- Stores applications and profile text in SQLite, not in `documents/` or
  `job_search_tracker.csv` — the two aren't currently linked.
