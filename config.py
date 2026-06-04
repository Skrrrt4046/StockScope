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
#   OPEN_SIGNUP   — "1" lets anyone self-register; "0" (default) is invite-only
#                   (a valid unused invite code is required to register). Flip
#                   to "1" later to open public sign-up — no code change needed.
#   ADMIN_EMAIL /
#   ADMIN_PASSWORD — bootstrap admin seeded at startup if no such user exists.
#                   The admin can mint invite codes (POST /api/admin/invite).
SQLITE_DEFAULT = 'sqlite:///' + os.path.join(os.path.dirname(__file__), 'stockscope.db')
DATABASE_URL   = os.environ.get('DATABASE_URL', '') or SQLITE_DEFAULT
OPEN_SIGNUP    = os.environ.get('OPEN_SIGNUP', '0').strip().lower() in ('1', 'true', 'yes', 'on')
ADMIN_EMAIL    = os.environ.get('ADMIN_EMAIL', '').strip().lower()
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')

# Session cookie hardening (applied to the Flask app in routes.py). Secure
# cookies are ON by default (production is HTTPS); the local dev runner in
# stock_server.py turns this OFF so login works over plain http://localhost.
COOKIE_SECURE  = os.environ.get('COOKIE_SECURE', '1').strip().lower() in ('1', 'true', 'yes', 'on')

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
#               an invite-code field when sign-up is invite-only)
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
    <div class="footer">{footer}</div>
  </div>
</body>
</html>
"""

# Field blocks reused by the route handlers (which fill the rest of _AUTH_PAGE).
LOGIN_FIELDS = (
    '<input type="email" name="email" placeholder="Email" autocomplete="email" autofocus required>'
    '<input type="password" name="password" placeholder="Password" autocomplete="current-password" required>'
)
REGISTER_FIELDS_BASE = (
    '<input type="email" name="email" placeholder="Email" autocomplete="email" autofocus required>'
    '<input type="password" name="password" placeholder="Password (min 8 characters)" '
    'autocomplete="new-password" minlength="8" required>'
)
# Shown only when sign-up is invite-only (OPEN_SIGNUP is false).
INVITE_FIELD = '<input type="text" name="invite" placeholder="Invite code" required>'


# ── Threading primitives ──────────────────────────────────────
# Module-level locks for module-level mutable state live next to their state,
# not here. This module is stateless.
