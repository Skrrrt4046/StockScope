"""
StockScope — shared infrastructure.

What lives here:
  • Environment-derived constants (FMP_KEY, ANTHROPIC_KEY, …)
  • The shared `HTTP` requests.Session() used by every outbound call
  • Small JSON response helpers (`json_ok`, `json_error`) every route returns
  • Login-page HTML (rendered by the /login route)
  • FMP_SECTORS — the sector whitelist Claude must pick from when generating
    a screener filter spec

Why a separate module:
  No domain knowledge lives here, so every other module can import from
  `config` without forming a cycle. Treat this as the leaf of the import graph.
"""
import json, os, secrets, threading, requests
from dotenv import load_dotenv
from flask import Response

load_dotenv()

# ── Environment ───────────────────────────────────────────────
ANTHROPIC_KEY = os.environ.get('ANTHROPIC_KEY', '')
# Financial Modeling Prep — the single data source for every endpoint except
# the AI features. Sign up at https://site.financialmodelingprep.com
# Uses the /stable/ API base — the legacy /api/v3/ endpoints were sunset on
# 2025-08-31 and now return a "Legacy Endpoint" error.
FMP           = 'https://financialmodelingprep.com/stable'
FMP_KEY       = os.environ.get('FMP_KEY',       '')
SECRET_KEY    = os.environ.get('SECRET_KEY',    secrets.token_hex(32))
PORT          = int(os.environ.get('PORT', 5000))
HTML          = os.path.join(os.path.dirname(__file__), 'stock_research.html')

# ── Accounts / database (db.py) ───────────────────────────────
# StockScope is multi-tenant: every user has an email+password account and
# their own private data (history, trades, folders, watchlists). That data
# lives in a SQL database via db.py.
#
#   DATABASE_URL  — SQLAlchemy connection URL. UNLIKE Redis, the database is
#                   load-bearing (accounts can't degrade to a no-op), so when
#                   unset we fall back to a LOCAL SQLite file so `python
#                   stock_server.py` works on a dev box with no DB server.
#                   PRODUCTION MUST SET THIS to a Postgres URL — gunicorn's
#                   multiple workers would hit SQLite "database is locked"
#                   errors. On Railway: add a Postgres service and reference it.
#   OPEN_SIGNUP   — "1" lets anyone self-register; "0" (default) requires the
#                   shared SIGNUP_CODE below. Flip to "1" to open public sign-up
#                   — no code change needed.
#   SIGNUP_CODE   — shared registration code (see below).
SQLITE_DEFAULT = 'sqlite:///' + os.path.join(os.path.dirname(__file__), 'stockscope.db')
DATABASE_URL   = os.environ.get('DATABASE_URL', '') or SQLITE_DEFAULT
OPEN_SIGNUP    = os.environ.get('OPEN_SIGNUP', '0').strip().lower() in ('1', 'true', 'yes', 'on')
# A single SHARED registration code — the gate for new accounts. When set (and
# OPEN_SIGNUP is off), the register form requires this exact code: a simple
# "not just anyone" gate that everyone you share the code with can use. With
# neither OPEN_SIGNUP nor SIGNUP_CODE set, registration is CLOSED.
SIGNUP_CODE    = os.environ.get('SIGNUP_CODE', '').strip()
# Comma-separated emails that are auto-promoted to the 'pro' plan on login (the
# stopgap until Stripe drives plan changes). Lets you flip your own account to
# full access without touching the DB. Everyone else defaults to 'free'.
PRO_EMAILS     = {e.strip().lower() for e in os.environ.get('PRO_EMAILS', '').split(',') if e.strip()}

# Session cookie hardening (applied to the Flask app in routes.py). Secure
# cookies are ON by default (production is HTTPS); the local dev runner in
# stock_server.py turns this OFF so login works over plain http://localhost.
COOKIE_SECURE  = os.environ.get('COOKIE_SECURE', '1').strip().lower() in ('1', 'true', 'yes', 'on')

# ── Anonymous "guest" tier (no sign-in) ───────────────────────
# A read-only browsing tier below 'free': not signed in, identified by "no
# user_id" and rate-limited by client IP. Gives a no-friction taste of the
# research pages while gating everything that needs an account (financials &
# history, watchlists, trade tracking, all AI features).
#   GUEST_TIER            — master switch, DEFAULT OFF. "0"/unset: `/` redirects
#                           anonymous visitors to /login exactly as before this
#                           tier existed. "1": `/` serves the SPA to anonymous
#                           visitors in guest mode. Kept off by default so the tier
#                           is dark until explicitly enabled (flip to "1" in prod
#                           once verified — and turn off again if abuse spikes).
#   GUEST_RATE_FAILCLOSED — when the guest per-IP limiter can't reach Redis, "1"/
#                           default FAILS CLOSED (guest API → 503) rather than
#                           serving an unthrottled open surface. The dev runner in
#                           stock_server.py forces this OFF so local guest testing
#                           works without Redis (same pattern as COOKIE_SECURE).
GUEST_TIER            = os.environ.get('GUEST_TIER', '0').strip().lower() in ('1', 'true', 'yes', 'on')
GUEST_RATE_FAILCLOSED = os.environ.get('GUEST_RATE_FAILCLOSED', '1').strip().lower() in ('1', 'true', 'yes', 'on')

# ── Redis (shared cache — optional, used by cache.py) ─────────
# Powers the cross-worker cache + the shared FMP rate-limit counter. When
# REDIS_URL is unset (e.g. local Windows dev, where Redis isn't running) or the
# server is unreachable, REDIS stays None and cache.py degrades to "no cache" —
# the app then behaves EXACTLY as it did before Redis existed. This is what
# makes the cache layer safe to ship before Redis is actually provisioned.
# On Railway: add a Redis service and reference its (private) URL into this var.
REDIS_URL = os.environ.get('REDIS_URL', '')
REDIS     = None
if REDIS_URL:
    # The whole block is wrapped so ANY failure — a missing `redis` package, a
    # bad URL, or a connection that never comes up — degrades to "no cache"
    # rather than crashing the app at import. Redis is never load-bearing.
    try:
        import time as _time
        import redis as _redis
        # Connection tuning:
        #   • decode_responses → str in/out (cache.py json-encodes values itself).
        #   • short socket timeouts so a Redis hiccup degrades fast instead of
        #     hanging a request thread.
        #   • socket_keepalive + health_check_interval keep pooled connections
        #     warm and validate them before use, so idle connections aren't
        #     recycled into reconnect churn (the TCP_INVALID_SYN flow-log noise).
        #   • retry_on_timeout lets a transient blip self-heal instead of erroring.
        REDIS = _redis.from_url(
            REDIS_URL, decode_responses=True,
            socket_connect_timeout=3, socket_timeout=3,
            socket_keepalive=True, health_check_interval=30, retry_on_timeout=True,
        )
        # Railway's PRIVATE network comes up a moment AFTER the container starts,
        # and this runs at import (early in each worker's boot). A single ping
        # here could lose that race and wrongly mark Redis unavailable for the
        # worker's whole life. So retry briefly before giving up — this is what
        # lets us keep the fast private URL without the boot-timing risk.
        _connected = False
        _last_err  = None
        for _attempt in range(10):             # ~10 tries × 1.5s ≈ up to 15s
            try:
                REDIS.ping()
                _connected = True
                break
            except Exception as e:
                _last_err = e
                _time.sleep(1.5)
        if not _connected:
            raise _last_err                    # → outer except sets REDIS = None
        print('  [config] Redis connected — shared cache enabled')
    except Exception as e:
        print(f'  [config] Redis unavailable ({e}) — running without shared cache')
        REDIS = None

# ── Transactional email (mailer.py) ───────────────────────────
# Account mail (welcome, email verification, password reset) is sent through
# Resend (a plain HTTPS API call on the shared HTTP session — no SDK). Like the
# AI features it degrades gracefully: when these vars are unset mailer.py sends
# nothing (send_email() no-ops), so a mail outage can never block account
# creation.
#   RESEND_API_KEY — Resend API key (re_…). Set this + MAIL_FROM (with a
#                    Resend-verified sending domain) to enable email.
#   MAIL_FROM      — the From header; MUST be an address at the Resend-verified
#                    domain, e.g. "StockScope <noreply@stock--scope.com>".
#   APP_BASE_URL   — public base URL, used to build links inside emails (e.g.
#                    the password-reset link). No trailing slash.
RESEND_API_KEY = os.environ.get('RESEND_API_KEY', '').strip()
MAIL_FROM      = os.environ.get('MAIL_FROM', '').strip()
APP_BASE_URL   = os.environ.get('APP_BASE_URL', '').strip().rstrip('/')

# ── Google sign-in (routes.py OAuth) ──────────────────────────
# "Sign in with Google" via OIDC (Authlib). Credentials come from a Google
# Cloud OAuth 2.0 Web client whose authorized redirect URI is
# {APP_BASE_URL}/auth/google/callback. Same degrade-to-off pattern as Redis and
# Resend: when either var is unset the button is hidden and the /auth/google
# routes bounce back to /login.
GOOGLE_CLIENT_ID     = os.environ.get('GOOGLE_CLIENT_ID', '').strip()
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET', '').strip()

# ── Stripe billing (billing.py) ───────────────────────────────
# Pro subscription ($9.99 CAD/mo) via Stripe Checkout + Customer Portal + a
# webhook that flips users.plan. Same degrade-to-off pattern as Redis/Resend: when
# these are unset, billing.py is disabled and the checkout/portal routes return
# an error (the freemium gates still work, there's just no way to buy — fine for
# a dev box without Stripe).
#   STRIPE_SECRET_KEY     — server-side API key (sk_test_… / sk_live_…).
#   STRIPE_WEBHOOK_SECRET — signing secret for the /api/stripe/webhook endpoint.
#   STRIPE_PRICE_ID       — the recurring $9.99 CAD price (price_…).
STRIPE_SECRET_KEY     = os.environ.get('STRIPE_SECRET_KEY', '').strip()
STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET', '').strip()
STRIPE_PRICE_ID       = os.environ.get('STRIPE_PRICE_ID', '').strip()


# ── Shared HTTP session ───────────────────────────────────────
# One session shared across every outbound call (FMP, Claude, SPY benchmark)
# so connection-pool reuse is automatic and the UA headers are set once.
HTTP = requests.Session()
HTTP.headers.update({
    'User-Agent':      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept':          'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
})


# ── JSON response helpers ─────────────────────────────────────
# Every route returns a Flask Response built by one of these two functions,
# so content-type + JSON encoding stay consistent across the API surface.
def json_ok(data):
    return Response(json.dumps(data).encode(), content_type='application/json')

def json_error(status, msg):
    return Response(json.dumps({'error': msg}).encode(),
                    status=status, content_type='application/json')


# ── FMP sector whitelist ──────────────────────────────────────
# The 11 GICS-style sectors FMP's stock screener accepts. The Claude filter-
# generation prompt embeds this list so the model can only emit valid values.
FMP_SECTORS = [
    'Technology', 'Healthcare', 'Financial Services', 'Consumer Cyclical',
    'Consumer Defensive', 'Industrials', 'Energy', 'Utilities',
    'Real Estate', 'Communication Services', 'Basic Materials',
]


# ── Auth page HTML (login + register) ─────────────────────────
# Both pages share one chrome via `_AUTH_PAGE`. Substitution points:
#   {title}   — browser tab + heading subtitle
#   {error}   — empty string or a red notice line
#   {fields}  — the form's <input>s (login = email+password; register adds
#               an invite-code field when a shared SIGNUP_CODE gates signup)
#   {action}  — form POST target (/login or /register)
#   {button}  — submit button label
#   {footer}  — the cross-link ("Need an account? Register" / "Have one? Sign in")
_AUTH_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>StockScope — {title}</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: #0d1117; color: #e6edf3;
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      display: flex; align-items: center; justify-content: center; min-height: 100vh;
    }}
    .card {{
      background: #161b22; border: 1px solid #30363d; border-radius: 12px;
      padding: 40px 36px; width: 340px;
    }}
    h1 {{ font-size: 22px; font-weight: 700; text-align: center; margin-bottom: 6px; }}
    .sub {{ font-size: 13px; color: #8b949e; text-align: center; margin-bottom: 24px; }}
    input {{
      width: 100%; padding: 10px 14px; margin-bottom: 14px;
      background: #0d1117; border: 1px solid #30363d; border-radius: 6px;
      color: #e6edf3; font-size: 14px; outline: none; transition: border-color .15s;
    }}
    input:focus {{ border-color: #58a6ff; }}
    button {{
      width: 100%; padding: 10px; background: #238636; border: none;
      border-radius: 6px; color: #fff; font-size: 14px; font-weight: 600;
      cursor: pointer; transition: background .15s;
    }}
    button:hover {{ background: #2ea043; }}
    .error {{ color: #f85149; font-size: 13px; text-align: center; margin-bottom: 14px; }}
    .notice {{ color: #3fb950; font-size: 13px; text-align: center; margin-bottom: 14px; }}
    .remember {{ display: flex; align-items: center; gap: 8px; font-size: 13px; color: #8b949e; margin: -2px 0 16px; cursor: pointer; user-select: none; }}
    .remember input {{ width: auto; margin: 0; cursor: pointer; }}
    .divider {{ display: flex; align-items: center; gap: 10px; color: #8b949e; font-size: 12px; margin: 18px 0 14px; }}
    .divider::before, .divider::after {{ content: ''; flex: 1; height: 1px; background: #30363d; }}
    .gbtn {{
      display: flex; align-items: center; justify-content: center; gap: 8px;
      padding: 10px; border: 1px solid #30363d; border-radius: 6px;
      color: #e6edf3; font-size: 14px; font-weight: 600; text-decoration: none;
      transition: background .15s;
    }}
    .gbtn:hover {{ background: #21262d; }}
    .footer {{ font-size: 13px; color: #8b949e; text-align: center; margin-top: 18px; }}
    .footer a {{ color: #58a6ff; text-decoration: none; }}
    .footer a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>StockScope</h1>
    <div class="sub">{title}</div>
    {error}
    <form method="POST" action="{action}">
      {fields}
      <button type="submit">{button}</button>
    </form>
    {oauth}
    <div class="footer">{footer}</div>
  </div>
</body>
</html>
"""

# Field blocks reused by the route handlers (which fill the rest of _AUTH_PAGE).
LOGIN_FIELDS = (
    '<input type="email" name="email" placeholder="Email" autocomplete="email" autofocus required>'
    '<input type="password" name="password" placeholder="Password" autocomplete="current-password" required>'
    # Persistent login: ticking this issues a revocable remember-me token so the
    # session survives a browser restart (routes.login + _issue_remember_cookie).
    '<label class="remember"><input type="checkbox" name="remember" value="1">Keep me signed in</label>'
)
REGISTER_FIELDS_BASE = (
    '<input type="email" name="email" placeholder="Email" autocomplete="email" autofocus required>'
    '<input type="password" name="password" placeholder="Password (min 8 characters)" '
    'autocomplete="new-password" minlength="8" required>'
)
# Shown only when a shared SIGNUP_CODE gates registration (see routes.register).
INVITE_FIELD = '<input type="text" name="invite" placeholder="Invite code" required>'
# Password-reset flow (/forgot-password asks for the email; /reset-password
# takes the new password — the route appends a hidden token <input>).
FORGOT_FIELDS = (
    '<input type="email" name="email" placeholder="Email" autocomplete="email" autofocus required>'
)
RESET_FIELDS_BASE = (
    '<input type="password" name="password" placeholder="New password (min 8 characters)" '
    'autocomplete="new-password" minlength="8" autofocus required>'
)
# "Continue with Google" block, filled into _AUTH_PAGE's {oauth} slot on the
# login/register pages when the GOOGLE_CLIENT_* vars are configured (routes
# pass '' otherwise, and on the password-reset pages where it doesn't belong).
GOOGLE_BUTTON = (
    '<div class="divider">or</div>'
    '<a class="gbtn" href="/auth/google">'
    '<svg width="16" height="16" viewBox="0 0 18 18" xmlns="http://www.w3.org/2000/svg">'
    '<path fill="#4285F4" d="M17.64 9.2c0-.637-.057-1.251-.164-1.84H9v3.481h4.844a4.14 4.14 0 0 1-1.796 2.716v2.259h2.908c1.702-1.567 2.684-3.875 2.684-6.615z"/>'
    '<path fill="#34A853" d="M9 18c2.43 0 4.467-.806 5.956-2.18l-2.908-2.259c-.806.54-1.837.86-3.048.86-2.344 0-4.328-1.584-5.036-3.711H.957v2.332A8.997 8.997 0 0 0 9 18z"/>'
    '<path fill="#FBBC05" d="M3.964 10.71A5.41 5.41 0 0 1 3.682 9c0-.593.102-1.17.282-1.71V4.958H.957A8.996 8.996 0 0 0 0 9c0 1.452.348 2.827.957 4.042l3.007-2.332z"/>'
    '<path fill="#EA4335" d="M9 3.58c1.321 0 2.508.454 3.44 1.345l2.582-2.58C13.463.891 11.426 0 9 0A8.997 8.997 0 0 0 .957 4.958L3.964 7.29C4.672 5.163 6.656 3.58 9 3.58z"/>'
    '</svg>Continue with Google</a>'
)


# ── Threading primitives ──────────────────────────────────────
# Module-level locks for module-level mutable state live next to their state,
# not here. This module is stateless.
