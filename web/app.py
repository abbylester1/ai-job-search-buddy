"""AI Job Search Buddy - web app.

Hosted mode (default): accounts, two tiers - Free (monthly credit refill)
and Pro (Dodo Payments subscription, bigger monthly allowance).
Local mode (APP_MODE=local): single user, no login, no credit limits.

Run:  pip install -r web/requirements.txt && python web/app.py
"""
from __future__ import annotations

import os
import secrets
from datetime import date
from functools import wraps
from pathlib import Path

from flask import Flask, g, jsonify, request, send_from_directory, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import ai
import billing
import db as dbmod

BASE = Path(__file__).parent
MODE = os.environ.get("APP_MODE", "hosted").lower()
FREE_CREDITS = int(os.environ.get("FREE_CREDITS", "10"))
# Cap how many free-signup bonuses one IP can collect per day - signing up
# repeatedly for free AI credits is the main abuse case for an unverified
# account. Past this limit the account is created but starts at 0 credits.
MAX_FREE_SIGNUPS_PER_IP_PER_DAY = int(os.environ.get("MAX_FREE_SIGNUPS_PER_IP_PER_DAY", "3"))
COSTS = {"evaluate": 1, "apply": 3}
STATUSES = ["drafted", "applied", "interview", "offer", "rejected", "withdrawn"]

app = Flask(__name__, static_folder=None)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1" if MODE == "hosted" else "0") == "1",
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)

# If deployed behind a reverse proxy/load balancer (recommended - see
# web/README.md), set TRUSTED_PROXY_HOPS to how many proxies sit in front of
# this process, so request.remote_addr (and therefore the rate limiter and
# the per-IP signup cap below) reads the real client IP from X-Forwarded-For
# instead of the proxy's own address. Leave at 0 if this process is reached
# directly (e.g. local mode, or a platform that already strips/rewrites
# X-Forwarded-For before this process sees it).
_proxy_hops = int(os.environ.get("TRUSTED_PROXY_HOPS", "0"))
if _proxy_hops > 0:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxy_hops, x_proto=1, x_host=1)

_ratelimit_storage = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
if os.environ.get("VERCEL") and _ratelimit_storage == "memory://":
    # Each serverless invocation can be a fresh process - in-memory counters
    # aren't shared, so the signup/login rate limits (and the per-IP signup
    # cap, which doesn't depend on this but is the same class of abuse
    # control) would silently do nothing. Require a real shared backend
    # (e.g. Upstash Redis) rather than deploy a rate limiter that never
    # limits anything.
    raise RuntimeError(
        "Running on Vercel with no RATELIMIT_STORAGE_URI set - in-memory rate "
        "limiting doesn't work across serverless invocations. Set it to a "
        "shared backend, e.g. redis://... (Upstash offers a free tier)."
    )
# In-memory storage is otherwise fine for a single-worker, single-process
# deployment (see README - run with `gunicorn -w 1`).
limiter = Limiter(get_remote_address, app=app, storage_uri=_ratelimit_storage, default_limits=[])


def db():
    if "db" not in g:
        g.db = dbmod.connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    dbmod.init_db(local_mode=(MODE == "local"))


def err(msg, code=400):
    return jsonify({"error": msg}), code


def current_user():
    uid = 1 if MODE == "local" else session.get("uid")
    if not uid:
        return None
    conn = db()
    if MODE != "local":
        # Free tier gets a monthly credit refill instead of one-time-only
        # signup credits. No-op for Pro users or users already refilled
        # this calendar month (see db.refill_free_credits).
        dbmod.refill_free_credits(conn, uid, FREE_CREDITS)
    return conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        user = current_user()
        if user is None:
            return err("Not signed in", 401)
        g.user = user
        return fn(*a, **kw)
    return wrapper


@app.before_request
def csrf_guard():
    # JSON-only API + SameSite=Lax cookie: cross-site forms can't send application/json.
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path.startswith("/api/"):
        if request.path == "/api/billing/webhook":
            return None
        if not request.is_json:
            return err("Expected application/json", 415)
    return None


def spend(user_id: int, action: str) -> bool:
    """Atomically deduct credits and log it. Returns False if balance too low."""
    if MODE == "local":
        return True
    cost = COSTS[action]
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    cur = conn.execute(
        "UPDATE users SET credits = credits - ? WHERE id=? AND credits >= ?", (cost, user_id, cost)
    )
    if cur.rowcount == 0:
        conn.rollback()
        return False
    conn.execute("INSERT INTO ledger (user_id, delta, reason) VALUES (?,?,?)", (user_id, -cost, action))
    conn.commit()
    return True


def refund(user_id: int, action: str):
    if MODE == "local":
        return
    cost = COSTS[action]
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE users SET credits = credits + ? WHERE id=?", (cost, user_id))
    conn.execute("INSERT INTO ledger (user_id, delta, reason) VALUES (?,?,?)", (user_id, cost, f"refund:{action}"))
    conn.commit()


# ---------- pages ----------
@app.get("/")
def index():
    # Local mode is a personal single-user tool - skip the marketing page
    # and go straight to the dashboard. Hosted mode gets a real landing page.
    if MODE == "local":
        return send_from_directory(BASE / "static", "index.html")
    return send_from_directory(BASE / "static", "landing.html")


@app.get("/app")
def dashboard():
    return send_from_directory(BASE / "static", "index.html")


@app.get("/api/config")
def config():
    return jsonify({
        "mode": MODE, "costs": COSTS, "statuses": STATUSES, "free_credits": FREE_CREDITS,
        "billing_enabled": billing.enabled(),
        "pro_price_label": billing.PRO_PRICE_LABEL, "pro_monthly_credits": billing.PRO_MONTHLY_CREDITS,
    })


# ---------- auth ----------
@app.post("/api/signup")
@limiter.limit("5 per hour")
def signup():
    if MODE == "local":
        return err("Not needed in local mode")
    data = request.get_json()
    email = (data.get("email") or "").strip().lower()
    pw = data.get("password") or ""
    if "@" not in email or len(email) > 254:
        return err("Enter a valid email")
    if len(pw) < 8:
        return err("Password must be at least 8 characters")
    ip = get_remote_address()
    pw_hash = generate_password_hash(pw)
    conn = db()
    try:
        # BEGIN IMMEDIATE takes the write lock up front, so the count of
        # today's signups from this IP and the insert that acts on it happen
        # as one atomic step - two concurrent signups from the same IP can't
        # both read "under the cap" and both get a free grant (TOCTOU).
        conn.execute("BEGIN IMMEDIATE")
        n = dbmod.signups_today_for_ip(conn, ip)
        grant = FREE_CREDITS if n < MAX_FREE_SIGNUPS_PER_IP_PER_DAY else 0
        # Mark the refill as already done this month - otherwise an
        # IP-capped signup (grant=0, renewed_at left NULL) gets topped up to
        # FREE_CREDITS by the very next request, defeating the cap within
        # the same day.
        cur = conn.execute(
            "INSERT INTO users (email, pw_hash, credits, signup_ip, free_credits_renewed_at) VALUES (?,?,?,?,?)",
            (email, pw_hash, grant, ip, date.today().isoformat()),
        )
        if grant:
            conn.execute("INSERT INTO ledger (user_id, delta, reason) VALUES (?,?,?)",
                         (cur.lastrowid, grant, "signup_bonus"))
        conn.commit()
    except dbmod.IntegrityError:
        conn.rollback()
        return err("Account already exists")
    session.clear()
    session["uid"] = cur.lastrowid
    return jsonify({"ok": True})


@app.post("/api/login")
@limiter.limit("10 per minute")
def login():
    if MODE == "local":
        return err("Not needed in local mode")
    data = request.get_json()
    email = (data.get("email") or "").strip().lower()
    user = db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not user or not check_password_hash(user["pw_hash"], data.get("password") or ""):
        return err("Wrong email or password", 401)
    session.clear()
    session["uid"] = user["id"]
    return jsonify({"ok": True})


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/me")
@login_required
def me():
    u = g.user
    return jsonify({"email": u["email"], "credits": None if MODE == "local" else u["credits"],
                    "profile": u["profile"], "tier": u["tier"] if MODE != "local" else None})


@app.put("/api/profile")
@login_required
def save_profile():
    profile = (request.get_json().get("profile") or "")[:50_000]
    db().execute("UPDATE users SET profile=? WHERE id=?", (profile, g.user["id"]))
    db().commit()
    return jsonify({"ok": True})


# ---------- applications ----------
def row(r):
    return dict(r)


@app.get("/api/applications")
@login_required
def list_apps():
    rows = db().execute(
        "SELECT * FROM applications WHERE user_id=? ORDER BY id DESC", (g.user["id"],)
    ).fetchall()
    return jsonify([row(r) for r in rows])


@app.post("/api/applications")
@login_required
def create_app():
    d = request.get_json()
    company, role = (d.get("company") or "").strip(), (d.get("role") or "").strip()
    if not company or not role:
        return err("Company and role are required")
    cur = db().execute(
        "INSERT INTO applications (user_id, company, role, posting, notes) VALUES (?,?,?,?,?)",
        (g.user["id"], company[:200], role[:200], (d.get("posting") or "")[:60_000], (d.get("notes") or "")[:5000]),
    )
    db().commit()
    return jsonify({"id": cur.lastrowid})


def owned_app(app_id):
    return db().execute(
        "SELECT * FROM applications WHERE id=? AND user_id=?", (app_id, g.user["id"])
    ).fetchone()


@app.patch("/api/applications/<int:app_id>")
@login_required
def update_app(app_id):
    if not owned_app(app_id):
        return err("Not found", 404)
    d = request.get_json()
    fields = {k: d[k] for k in ("status", "notes", "company", "role", "posting") if k in d}
    if "status" in fields and fields["status"] not in STATUSES:
        return err("Invalid status")
    if fields:
        sets = ", ".join(f"{k}=?" for k in fields)
        db().execute(f"UPDATE applications SET {sets} WHERE id=?", (*[str(v)[:60_000] for v in fields.values()], app_id))
        db().commit()
    return jsonify({"ok": True})


@app.delete("/api/applications/<int:app_id>")
@login_required
def delete_app(app_id):
    db().execute("DELETE FROM applications WHERE id=? AND user_id=?", (app_id, g.user["id"]))
    db().commit()
    return jsonify({"ok": True})


def run_ai(app_id, action):
    a = owned_app(app_id)
    if not a:
        return None, err("Not found", 404)
    if not g.user["profile"].strip():
        return None, err("Add your profile/CV first")
    if not a["posting"].strip():
        return None, err("Paste the job posting first")
    if not spend(g.user["id"], action):
        return None, err("Not enough credits", 402)
    try:
        fn = ai.evaluate if action == "evaluate" else ai.tailor
        return fn(g.user["profile"], a["company"], a["role"], a["posting"]), None
    except ai.AIError as e:
        refund(g.user["id"], action)
        return None, err(str(e), 502)


@app.post("/api/applications/<int:app_id>/evaluate")
@login_required
def evaluate(app_id):
    result, failure = run_ai(app_id, "evaluate")
    if failure:
        return failure
    db().execute("UPDATE applications SET fit_score=?, evaluation=? WHERE id=?",
                 (result["fit_score"], result["summary_md"], app_id))
    db().commit()
    return jsonify(result)


@app.post("/api/applications/<int:app_id>/apply")
@login_required
def apply(app_id):
    result, failure = run_ai(app_id, "apply")
    if failure:
        return failure
    db().execute("UPDATE applications SET cover_letter=?, cv_bullets=? WHERE id=?",
                 (result["cover_letter"], result["cv_bullets"], app_id))
    db().commit()
    return jsonify(result)


# ---------- billing (Dodo Payments subscription) ----------
@app.post("/api/billing/checkout")
@login_required
def checkout():
    if MODE == "local" or not billing.enabled():
        return err("Billing is not enabled")
    try:
        url = billing.checkout_url(g.user["id"], g.user["email"])
    except Exception as e:
        return err(f"Could not start checkout: {e}", 502)
    return jsonify({"url": url})


@app.post("/api/billing/webhook")
def webhook():
    if not billing.enabled():
        return err("Billing is not enabled", 404)
    try:
        event = billing.parse_webhook(request.get_data(), dict(request.headers))
    except billing.WebhookError as e:
        return err(str(e), 400)
    if not event:
        return jsonify({"received": True})  # event type we don't act on

    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if event["kind"] == "cancel":
            # Match by the subscription id we stored at activation, not by
            # email - email can change, and binding by email alone would
            # let a cancel webhook for any subscription affect whichever
            # account currently holds that address.
            cur = conn.execute(
                "UPDATE users SET tier='free', dodo_subscription_id=NULL WHERE dodo_subscription_id=?",
                (event["subscription_id"],),
            )
            if cur.rowcount == 0:
                # Nothing stored that subscription id - don't drop the
                # cancellation silently (that would leave someone on Pro
                # forever). Fall back to the Pro account with this email;
                # log either way so a real mismatch is visible in practice.
                print(f"[billing] cancel: no user had dodo_subscription_id={event['subscription_id']!r}, "
                      f"falling back to email={event['email']!r}")
                cur = conn.execute(
                    "UPDATE users SET tier='free', dodo_subscription_id=NULL WHERE email=? AND tier='pro'",
                    (event["email"],),
                )
                if cur.rowcount == 0:
                    print(f"[billing] cancel: fallback by email also matched no Pro user ({event['email']!r})")
            conn.commit()
            return jsonify({"received": True})

        # "activate" (first charge) and "renew" (each cycle's payment.succeeded /
        # subscription.renewed) both reset credits to the monthly allowance -
        # gated to once per day so the two events Dodo sends for the same
        # cycle (e.g. subscription.active + payment.succeeded on day one)
        # can't both apply a top-up.
        applied = dbmod.apply_pro_renewal(
            conn, event["email"], event["subscription_id"], billing.PRO_MONTHLY_CREDITS
        )
        if applied:
            user = conn.execute("SELECT id FROM users WHERE email=?", (event["email"],)).fetchone()
            try:
                conn.execute(
                    "INSERT INTO ledger (user_id, delta, reason, ref) VALUES (?,?,?,?)",
                    (user["id"], billing.PRO_MONTHLY_CREDITS, f"dodo:{event['kind']}", event["event_id"]),
                )
            except dbmod.IntegrityError:
                pass  # this exact webhook delivery was already logged (retry) - credits already applied above
        conn.commit()
    except dbmod.IntegrityError:
        conn.rollback()
    return jsonify({"received": True})


init_db()

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=int(os.environ.get("PORT", "5050")), debug=False)
