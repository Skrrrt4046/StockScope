"""
StockScope — Flask routes.

Every URL the browser hits lives here. Routes are deliberately thin:
they parse the request, delegate to a feature module (fmp / ai / analyze /
strategy), shape the response, and return. No business logic in this file.

Layout:
  • Flask app + auth decorator + login/logout/index
  • Market dashboard          /api/market/{overview,calendar,summary}
  • Single-ticker dispatcher  /api/<endpoint>/<ticker>  (_API_ROUTES table)
  • Analysis endpoints        /api/analyze, /analyze-history, /analyze/cancel
  • Strategy endpoints        /api/strategy/describe, /find, /find-auto

Why the dispatcher pattern: the 12 single-ticker GETs (quote, profile,
metrics, …) share auth + FMP_KEY gating + ticker normalisation. The dict
lets each handler be a one-arg(ticker) callable and keeps the route body
to ~6 lines. Adding a new endpoint is a one-liner in _API_ROUTES.
"""
import json, re, hmac, datetime, concurrent.futures
from flask import Flask, request, redirect, Response, send_file, session, stream_with_context, url_for, g
from functools import wraps

from config import (
    ANTHROPIC_KEY, FMP_KEY, SECRET_KEY, HTML, OPEN_SIGNUP, SIGNUP_CODE, COOKIE_SECURE,
    APP_BASE_URL, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, PRO_EMAILS,
    GUEST_TIER,
    _AUTH_PAGE, LOGIN_FIELDS, REGISTER_FIELDS_BASE, INVITE_FIELD,
    FORGOT_FIELDS, RESET_FIELDS_BASE, GOOGLE_BUTTON,
    json_ok, json_error,
)
from fmp import (
    _fmp_get, _fmp_get_quote, _fmp_get_profile, _first, _to_ms_per_share,
    _fmp_to_quote, _fmp_to_profile, _fmp_to_metrics,
    _fmp_to_news,
    _candles_fmp, _earnings_history, _next_earnings_fmp, _targets_fmp, _recommendations_fmp, _institutional_fmp,
    _institutional_activity_fmp, _institutional_activity_stream,
    _fundamentals_fmp, _analyst_activity_fmp, _insider_activity_fmp,
    _earnings_transcript_fmp, _earnings_transcript_data,
    _search_fmp, _fund_overview_fmp, _fund_history_fmp, _institution_fmp,
    _market_overview_fmp, _market_calendar_fmp,
    _sector_overview_fmp, canonical_sector,
)
import ai
import analyze
import strategy
import db
import cache
import mailer
import billing


# ── Flask app ─────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = SECRET_KEY
# If SECRET_KEY is not fixed in .env, sessions expire on server restart.
# Add SECRET_KEY=<random hex> to .env for sessions that survive restarts.

# Trust ONE proxy hop (Railway's edge) for X-Forwarded-For/-Proto, so
# request.remote_addr is the real client IP rather than the proxy's. The
# IP-keyed rate limits + the login/forgot throttles depend on this; x_for=1
# takes only the entry the immediate upstream appended, so a client can't spoof
# its IP via a forged header. Harmless locally (no XFF header → unchanged).
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# Session-cookie hardening. HttpOnly keeps JS from reading the cookie; SameSite
# blocks it on cross-site requests (mitigates CSRF); Secure restricts it to
# HTTPS. Secure defaults ON (production is HTTPS) — the local dev runner in
# stock_server.py turns it OFF so login works over http://localhost.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30),
    # Hard cap on request bodies — Flask rejects anything larger with a 413
    # before the handler runs. Largest legitimate payload is /api/analyze with
    # a big closed-trades list (a few hundred KB); 2 MB leaves ample headroom.
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)


# ── Google OAuth (optional) ───────────────────────────────────
# "Sign in with Google" via OIDC (Authlib). Same degrade-to-off pattern as
# Redis and Resend: without both GOOGLE_CLIENT_* vars, `oauth` stays None, the
# button is hidden (_google_btn), and the /auth/google routes bounce to /login.
oauth = None
if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
    from authlib.integrations.flask_client import OAuth
    oauth = OAuth(app)
    oauth.register(
        name='google',
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        # Google's OIDC discovery doc supplies the endpoints + JWKS, and
        # Authlib then validates the id_token (signature, state, nonce) itself.
        server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
        client_kwargs={'scope': 'openid email'},
    )


def _google_btn():
    """The {oauth} slot content for the login/register pages."""
    return GOOGLE_BUTTON if oauth is not None else ''


@app.errorhandler(413)
def _too_large(_e):
    return json_error(413, 'Request body too large (limit 2 MB).')


@app.after_request
def _security_headers(resp):
    # Belt-and-braces response headers. nosniff stops MIME-type confusion on
    # API responses; DENY blocks framing (clickjacking); the referrer policy
    # keeps app URLs out of third-party request logs.
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    return resp


_EMAIL_RE  = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_KV_KEY_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,128}$')   # Store keys: known + ss_*_<id>
_SYMBOL_RE = re.compile(r'^[A-Za-z0-9^.\-]{1,20}$')    # tickers, fund symbols, CIKs
_MAX_EMAIL_LEN    = 254              # RFC 5321 ceiling
_MAX_PASSWORD_LEN = 256              # cap BEFORE scrypt — hashing cost scales with input
_MAX_KV_VALUE_LEN = 1024 * 1024      # 1 MB serialized per Store key


# ── Auth ──────────────────────────────────────────────────────
def current_user_id():
    """The signed-in user's id, or None. The session cookie is signed with
    SECRET_KEY, so a forged user_id can't pass Flask's signature check."""
    return session.get('user_id')


def requires_auth(f):
    """Gate every page + API route. No bypass: with accounts there is no
    "open site" mode anymore. API routes get a 401 JSON (so the SPA's fetch
    wrapper can redirect); page routes redirect to /login."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if current_user_id():
            return f(*args, **kwargs)
        if request.path.startswith('/api/'):
            return json_error(401, 'Authentication required — please sign in.')
        return redirect('/login')
    return decorated


def rate_limited(limit, window):
    """Per-user rate limit for JSON API routes: 429 once the signed-in user
    exceeds `limit` requests per `window` seconds. Place it BELOW @requires_auth
    so auth is checked first and current_user_id() is set. No-ops without Redis
    (cache.rate_limit_ok fails open). For per-IP limits on the pre-login HTML
    routes, the handlers call cache.rate_limit_ok inline (they render a page,
    not JSON)."""
    def deco(f):
        # Window is part of the key so two stacked limits on the same handler
        # (e.g. /api/analyze's 5/min + 25/hour) get independent buckets.
        name = f'{f.__name__}:{window}s'
        @wraps(f)
        def inner(*args, **kwargs):
            if not cache.rate_limit_ok(name, current_user_id(), limit, window):
                return json_error(429, 'Too many requests — please slow down and try again.')
            return f(*args, **kwargs)
        return inner
    return deco


# ── Guest tier (anonymous, no sign-in) ────────────────────────
def _is_guest():
    """True for an anonymous request (no signed-in user_id)."""
    return current_user_id() is None


def _signin_required(msg='Sign in free to unlock this feature.'):
    """401 for a guest hitting an account-only feature. The `signin_required`
    flag is what tells the SPA to show a 'sign in free' nudge instead of treating
    it as an expired session (which would force a /login redirect)."""
    return Response(json.dumps({'error': msg, 'signin_required': True}),
                    status=401, mimetype='application/json')


def public_route(user_limit, guest_limit, window, *, ticker_quota=False):
    """Gate a read-only research route open to BOTH signed-in users and anonymous
    guests (replaces @requires_auth + @rate_limited on those routes):
      • signed in       → per-USER rate limit (user_limit/window), as before.
      • guest, tier ON   → per-IP rate limit (guest_limit/window) via the
                           fail-closed guest limiter (+ optional per-IP daily
                           distinct-ticker ceiling for the per-ticker dispatcher).
      • guest, tier OFF  → behaves exactly like @requires_auth (401 / redirect).
    Place innermost-but-one as the outermost gate on the handler."""
    def deco(f):
        name = f'{f.__name__}:{window}s'
        @wraps(f)
        def inner(*args, **kwargs):
            uid = current_user_id()
            if uid:
                if not cache.rate_limit_ok(name, uid, user_limit, window):
                    return json_error(429, 'Too many requests — please slow down and try again.')
                return f(*args, **kwargs)
            # Anonymous from here on.
            if not GUEST_TIER:
                if request.path.startswith('/api/'):
                    return json_error(401, 'Authentication required — please sign in.')
                return redirect('/login')
            if not cache.guest_tier_available():
                return json_error(503, 'Guest browsing is temporarily unavailable — please sign in to continue.')
            ip = request.remote_addr or 'unknown'
            if not cache.guest_rate_limit_ok(name, ip, guest_limit, window):
                return json_error(429, 'Too many requests — slow down, or sign in free for higher limits.')
            if ticker_quota and not cache.guest_ticker_allowed(ip, kwargs.get('ticker', '')):
                return _signin_required("You've hit today's guest browsing limit. Sign in free to keep exploring.")
            return f(*args, **kwargs)
        return inner
    return deco


# 402 Payment Required is the freemium signal: the SPA's fetch wrapper treats it
# as "show the Upgrade-to-Pro nudge" rather than an error.
def _pro_required(msg='This is a Pro feature. Upgrade to Pro for access.'):
    return json_error(402, msg)


def free_quota(feature, limit):
    """Meter a feature for FREE accounts: 402 once `feature` has been used
    `limit` times (lifetime), otherwise run it and count a use on success
    (a 2xx response). Pro accounts are never counted or capped. Place innermost
    (below @requires_auth and any @rate_limited) so a use is only counted when
    the handler actually runs."""
    def deco(f):
        @wraps(f)
        def inner(*args, **kwargs):
            uid = current_user_id()
            free = not _is_pro()
            if free and db.get_feature_usage(uid, feature) >= limit:
                return _pro_required(
                    f"You've used all {limit} free uses of this feature. "
                    "Upgrade to Pro for unlimited access.")
            resp = f(*args, **kwargs)
            # Count only successful runs (2xx); failures/cancels don't burn a use.
            if free and 200 <= getattr(resp, 'status_code', 500) < 300:
                db.incr_feature_usage(uid, feature)
            return resp
        return inner
    return deco


# Lifetime free-plan caps for the metered AI features (see freemium gates).
# Every Claude-backed feature gives free accounts 2 lifetime uses, then 402s;
# Pro is uncapped. The keys double as the db.feature_usage counter names AND the
# /api/me `limits` map the SPA reads to show "N of 2 free left".
_FREE_AI_LIMITS = {'analyze': 2, 'strategy_describe': 2, 'find_setups': 2,
                   'news_chart': 5, 'market_brief': 10, 'find_auto': 2,
                   'events': 3, 'company_desc': 3, 'transcript': 3}

# User-facing 503 body for data endpoints when the market-data provider isn't
# available (no FMP_KEY, or the key is rejected). Kept free of internal detail
# (no ".env" / key names) so it reads fine if it ever surfaces to a user; the
# specific "FMP_KEY not set" reason is logged separately for the operator.
_DATA_UNAVAILABLE_MSG = 'Market data is temporarily unavailable. Please try again later.'


def _sync_comped_plan(user):
    """Reconcile a comped account with the PRO_EMAILS list, BOTH ways: promote to
    'pro' when the email is present, demote back to 'free' when it's removed. Real
    Stripe subscribers (identified by a stripe_customer_id) are NEVER touched here
    — their plan is owned by the billing webhook, not the comp list. Mutates the
    DB + the passed dict; returns the resolved plan.

    This is what makes PRO_EMAILS a true toggle: without the demote half, removing
    an email would leave the persisted users.plan='pro' in place forever."""
    listed = (user.get('email') or '').lower() in PRO_EMAILS
    plan   = user.get('plan', 'free')
    if listed and plan != 'pro':
        db.set_user_plan(user['id'], 'pro')
        user['plan'] = 'pro'
    elif (not listed and plan == 'pro'
          and not user.get('stripe_customer_id')
          and not user.get('granted_pro')):
        # Not comped, not a Stripe sub, not a free grant → nothing keeps this
        # 'pro', so it was a PRO_EMAILS grant whose email has since been removed.
        db.set_user_plan(user['id'], 'free')
        user['plan'] = 'free'
    return user.get('plan', 'free')


def _pro_is_sticky(user):
    """A pro that must NOT be demoted by the comp-list sweep — a Stripe
    subscriber or a directly-granted (free 'unlock Pro') account. Cached in the
    session so _current_plan can fast-path it without a DB hit."""
    return bool(user.get('stripe_customer_id')) or bool(user.get('granted_pro'))


def _login_user(user):
    """Establish the signed-in session for a user dict. Reconciles the PRO_EMAILS
    comp list (promote if listed, demote if removed) on every sign-in path."""
    _sync_comped_plan(user)
    session.permanent = True
    session['user_id'] = user['id']
    session['email']   = user['email']
    session['plan']    = user.get('plan', 'free')
    # Lets _current_plan fast-path a Stripe-backed or granted pro without a DB hit.
    session['pro_sticky'] = user.get('plan') == 'pro' and _pro_is_sticky(user)


# ── Remember-me (persistent login) ────────────────────────────
# The Flask session cookie above is short-lived — the browser drops it on close.
# "Keep me signed in" adds a SECOND, long-lived cookie holding a random token
# whose hash lives in db.remember_tokens. It is stateful and REVOCABLE but does
# NOT rotate: this is the pattern many sites use — it buys "sign out everywhere"
# (the feature users actually want) without the per-request rotation races. The
# token is revoked on logout (this device), /logout-all (all devices), and on a
# password reset (db.consume_password_reset). _remember_autologin re-establishes
# the session from it when the session cookie is gone.
REMEMBER_COOKIE  = 'ss_remember'
REMEMBER_MAX_AGE = db.REMEMBER_TOKEN_TTL_DAYS * 24 * 3600


def _issue_remember_cookie(resp, user_id):
    """Mint a persistent token for user_id and attach it to `resp`. Mirrors the
    session cookie's hardening (HttpOnly, Secure per COOKIE_SECURE, SameSite)."""
    token = db.create_remember_token(user_id)
    resp.set_cookie(REMEMBER_COOKIE, token, max_age=REMEMBER_MAX_AGE,
                    httponly=True, secure=COOKIE_SECURE, samesite='Lax', path='/')
    return resp


def _clear_remember_cookie(resp):
    resp.delete_cookie(REMEMBER_COOKIE, path='/')
    return resp


@app.before_request
def _remember_autologin():
    """Auto-sign-in: with no live session but a valid remember cookie, restore
    the session from it. An invalid/expired/forged cookie is flagged for deletion
    (see _remember_after) so a dead token isn't retried on every request."""
    if session.get('user_id'):
        return
    token = request.cookies.get(REMEMBER_COOKIE)
    if not token:
        return
    uid = db.get_remember_user_id(token)
    if uid is None:
        g._clear_remember = True
        return
    user = db.get_user_by_id(uid)
    if user is None:            # token outlived its account
        g._clear_remember = True
        return
    _login_user(user)


@app.after_request
def _remember_after(resp):
    if getattr(g, '_clear_remember', False):
        _clear_remember_cookie(resp)
    return resp


def _current_plan():
    """The current plan tier: 'guest' (anonymous), 'free', or 'pro'. For signed-in
    users it resolves + caches in the session, healing sessions that predate the
    plan column and keeping comped accounts in sync with PRO_EMAILS both ways."""
    if current_user_id() is None:
        return 'guest'
    uid    = current_user_id()
    plan   = session.get('plan')
    listed = (session.get('email') or '').lower() in PRO_EMAILS
    # Fast paths (no DB hit) when the cached plan already agrees with the comp list
    # or a known sticky (Stripe / granted) pro.
    if plan == 'pro' and (listed or session.get('pro_sticky')):
        return 'pro'
    if plan == 'free' and not listed:
        return 'free'
    # Reconcile from the DB: heals a missing cache, promotes/demotes comped
    # accounts after PRO_EMAILS changes, and confirms sticky pros (cached via
    # pro_sticky so we don't re-hit the DB on every request).
    u = db.get_user_by_id(uid) if uid else None
    if not u:
        return plan or 'free'
    resolved = _sync_comped_plan(u)
    session['plan']       = resolved
    session['pro_sticky'] = resolved == 'pro' and _pro_is_sticky(u)
    return resolved


def _is_pro():
    return _current_plan() == 'pro'


def _send_verification(user_id, email):
    """Mint a verification token and email the confirmation link. Best-effort
    (the send no-ops without Resend); the account stays unverified until clicked."""
    token = db.create_email_verification(user_id)
    base  = APP_BASE_URL or request.host_url.rstrip('/')
    mailer.send_verification(email, f'{base}/verify-email?token={token}')


def _check_email_page():
    """Shown after registration (or a resend): tells the user to confirm via
    the emailed link, with a resend form. We don't echo the address back (it'd
    be reflected unescaped), so the copy stays generic."""
    return _render_auth(
        title='Confirm your email', action='/resend-verification',
        fields=FORGOT_FIELDS, button='Resend confirmation email',
        footer='<a href="/login">Back to sign in</a>', error='',
        notice='Almost done — we emailed you a confirmation link. Click it to '
               'activate your account. Didn\'t get it? Enter your email to resend.')


def _render_auth(*, title, error, fields, action, button, footer, notice='',
                 oauth_html=''):
    err_html = f'<p class="error">{error}</p>' if error else ''
    if notice:
        err_html += f'<p class="notice">{notice}</p>'
    html = _AUTH_PAGE.format(title=title, error=err_html, fields=fields,
                             action=action, button=button, footer=footer,
                             oauth=oauth_html)
    return Response(html, content_type='text/html; charset=utf-8')


@app.route('/login', methods=['GET', 'POST'])
def login():
    footer = ('<a href="/register">Need an account? Register</a><br>'
              '<a href="/forgot-password">Forgot your password?</a>')

    def page(error='', notice=''):
        return _render_auth(title='Sign in', action='/login', fields=LOGIN_FIELDS,
                            button='Sign in', footer=footer, error=error,
                            notice=notice, oauth_html=_google_btn())

    if request.method == 'POST':
        # Hard per-IP cap on ALL attempts. The fail counter below keys on
        # email|IP, which credential-stuffing dodges by rotating the email; this
        # caps raw attempt volume from one IP regardless.
        if not cache.rate_limit_ok('login-ip', request.remote_addr, 20, 60):
            return page(error='Too many attempts — please wait a few minutes and try again.')
        email    = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        # Oversized credentials can't belong to a real account (register caps
        # them) — reject before the scrypt comparison, whose cost scales with
        # input length.
        if len(email) > _MAX_EMAIL_LEN or len(password) > _MAX_PASSWORD_LEN:
            return page(error='Incorrect email or password.')
        # Throttle brute force per email+IP (no-op without Redis).
        throttle_id = f'{email}|{request.remote_addr}'
        if not cache.login_attempt_ok(throttle_id):
            return page(error='Too many attempts — please wait a few minutes and try again.')
        user = db.verify_user(email, password)
        if user:
            cache.clear_login_failures(throttle_id)
            if not user['email_verified']:
                # Correct password, but the email was never confirmed — don't
                # sign in. Offer a resend (link rendered raw inside the notice).
                return page(error='Please confirm your email before signing in — '
                            'check your inbox, or '
                            '<a href="/resend-verification">resend the link</a>.')
            _login_user(user)
            resp = redirect('/')
            # "Keep me signed in" → issue a persistent, revocable token cookie.
            if request.form.get('remember') == '1':
                _issue_remember_cookie(resp, user['id'])
            return resp
        cache.record_login_failure(throttle_id)
        return page(error='Incorrect email or password.')
    # /reset-password redirects here with ?reset=done after a successful reset;
    # the Google callback with ?gerr=… when it can't complete a sign-in.
    notice = ('Password updated — sign in with your new password.'
              if request.args.get('reset') == 'done' else '')
    error = {
        'auth':   'Google sign-in failed — please try again.',
        'invite': 'No StockScope account uses that Google email. Sign-ups are '
                  'invite-only — register with an invite code first.',
        'rate':   'Too many attempts — please wait a few minutes and try again.',
    }.get(request.args.get('gerr') or '', '')
    return page(error=error, notice=notice)


@app.route('/register', methods=['GET', 'POST'])
def register():
    # Invite field shown only when a shared SIGNUP_CODE actually gates signup.
    fields = REGISTER_FIELDS_BASE + (INVITE_FIELD if (not OPEN_SIGNUP and SIGNUP_CODE) else '')
    footer = '<a href="/login">Already have an account? Sign in</a>'

    def page(error=''):
        return _render_auth(title='Create account', action='/register',
                            fields=fields, button='Create account',
                            footer=footer, error=error,
                            oauth_html=_google_btn())

    if request.method != 'POST':
        return page()

    # Per-IP cap on account creation. SIGNUP_CODE already gates signup; this
    # also throttles brute-forcing that code (5 tries/hour from one IP).
    if not cache.rate_limit_ok('register-ip', request.remote_addr, 5, 3600):
        return page('Too many sign-up attempts — please try again later.')

    email    = (request.form.get('email') or '').strip().lower()
    password = request.form.get('password') or ''
    invite   = (request.form.get('invite') or '').strip()

    if not _EMAIL_RE.match(email) or len(email) > _MAX_EMAIL_LEN:
        return page('Enter a valid email address.')
    if len(password) < 8:
        return page('Password must be at least 8 characters.')
    if len(password) > _MAX_PASSWORD_LEN:
        return page(f'Password must be at most {_MAX_PASSWORD_LEN} characters.')
    if len(invite) > 128:
        return page('Enter a valid invite code.')
    # Signup gate: OPEN_SIGNUP → anyone; else the shared SIGNUP_CODE must match
    # (constant-time compare so a wrong code leaks no timing signal); with
    # neither configured, registration is closed.
    if not OPEN_SIGNUP:
        if not SIGNUP_CODE:
            return page('Registration is currently closed.')
        if not hmac.compare_digest(invite.encode(), SIGNUP_CODE.encode()):
            return page('Enter a valid invite code.')

    try:
        user = db.create_user(email, password)
    except ValueError:
        # Email taken. If that account never confirmed its email, treat this as
        # a resend (the person likely lost the first link) instead of a dead end.
        existing = db.get_user_by_email(email)
        if existing and not existing['email_verified']:
            _send_verification(existing['id'], email)
            return _check_email_page()
        return page('An account with that email already exists.')

    # New account starts UNVERIFIED: email the confirmation link and tell them
    # to check their inbox. We do NOT sign them in — login is gated on
    # email_verified, and the welcome email is sent once they confirm.
    _send_verification(user['id'], email)
    return _check_email_page()


# ── Email verification ────────────────────────────────────────
@app.route('/verify-email', methods=['GET', 'POST'])
def verify_email():
    footer = '<a href="/login">Back to sign in</a>'
    token  = (request.values.get('token') or '').strip()

    def invalid_page():
        # Dead link → offer the resend form right there.
        return _render_auth(
            title='Confirm your email', action='/resend-verification',
            fields=FORGOT_FIELDS, button='Resend confirmation email', footer=footer,
            error='That confirmation link is invalid or has expired — request a new one below.')

    if not _RESET_TOKEN_RE.match(token):     # same token shape as reset
        return invalid_page()

    # GET shows a confirm button; the POST does the mutation. This keeps an
    # email client that pre-fetches the link from silently burning the
    # single-use token before the user actually clicks.
    if request.method != 'POST':
        if not db.get_verification_user_id(token):
            return invalid_page()
        fields = f'<input type="hidden" name="token" value="{token}">'
        return _render_auth(title='Confirm your email', action='/verify-email',
                            fields=fields, button='Confirm my email', footer=footer,
                            error='', notice='Click below to activate your account.')

    user = db.consume_email_verification(token)
    if user is None:
        return invalid_page()
    # Confirmed → welcome them (best-effort) and sign them in.
    mailer.send_welcome(user['email'])
    _login_user(user)
    return redirect('/')


@app.route('/resend-verification', methods=['GET', 'POST'])
def resend_verification():
    footer = '<a href="/login">Back to sign in</a>'

    def page(error='', notice=''):
        return _render_auth(title='Confirm your email', action='/resend-verification',
                            fields=FORGOT_FIELDS, button='Resend confirmation email',
                            footer=footer, error=error, notice=notice)

    if request.method != 'POST':
        return page()

    email = (request.form.get('email') or '').strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > _MAX_EMAIL_LEN:
        return page(error='Enter a valid email address.')
    # IP-throttled like /forgot-password (no-op without Redis).
    if not cache.rate_limit_ok('resend-verify-ip', request.remote_addr, 10, 900):
        return page(error='Too many attempts — please wait a few minutes and try again.')

    user = db.get_user_by_email(email)
    if user and not user['email_verified']:
        _send_verification(user['id'], email)
    # Neutral response — don't reveal whether the email exists or is already verified.
    return page(notice='If that email needs confirming, a new link is on its way.')


# ── Google sign-in ────────────────────────────────────────────
@app.route('/auth/google')
def google_login():
    if oauth is None:
        return redirect('/login')
    if not cache.rate_limit_ok('google-start-ip', request.remote_addr, 20, 3600):
        return redirect('/login?gerr=rate')
    # The redirect URI must byte-match one registered on the Google OAuth
    # client. APP_BASE_URL wins when set — behind a proxy (Railway), url_for's
    # scheme/host reconstruction can disagree with the public URL.
    redirect_uri = (APP_BASE_URL + '/auth/google/callback') if APP_BASE_URL \
                   else url_for('google_callback', _external=True)
    return oauth.google.authorize_redirect(redirect_uri)


@app.route('/auth/google/callback')
def google_callback():
    if oauth is None:
        return redirect('/login')
    try:
        # Exchanges the code and validates the id_token (signature against
        # Google's JWKS, plus the state + nonce Authlib stored in the session).
        token = oauth.google.authorize_access_token()
        info  = token.get('userinfo') or {}
    except Exception as e:
        print(f'  [auth] Google callback failed: {e}')
        return redirect('/login?gerr=auth')
    sub   = (info.get('sub') or '').strip()
    email = (info.get('email') or '').strip().lower()
    # Only a Google-VERIFIED email may resolve to (or link with) an account —
    # an unverified address could be someone else's, and matching on it would
    # hand over that user's account.
    if not sub or not email or not info.get('email_verified'):
        return redirect('/login?gerr=auth')
    user = db.find_or_link_google_user(sub, email)
    if user is None:
        # No account for this Google identity. Google sign-in can't carry an
        # invite code, so under invite-only it signs in existing accounts ONLY
        # (anything else would bypass the invite gate).
        if not OPEN_SIGNUP:
            return redirect('/login?gerr=invite')
        user = db.create_google_user(email, sub)
        mailer.send_welcome(email)
    _login_user(user)
    # Google sign-in is a deliberate, persistent action (no checkbox on the
    # button), so issue a remember token by default — revocable like any other.
    resp = redirect('/')
    _issue_remember_cookie(resp, user['id'])
    return resp


# ── Password reset ────────────────────────────────────────────
# Two-step flow: /forgot-password emails a single-use 1-hour token link
# (db.create_password_reset + mailer.send_password_reset); /reset-password
# redeems it. Tokens are stored hashed — see db.PASSWORD_RESETS.

# token_urlsafe(32) is 43 url-safe base64 chars. Validating the shape before
# the token is echoed into the form's hidden <input> keeps arbitrary text out
# of the HTML (and short-circuits junk before a DB lookup).
_RESET_TOKEN_RE = re.compile(r'^[A-Za-z0-9_\-]{20,128}$')


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    footer = '<a href="/login">Back to sign in</a>'

    def page(error='', notice=''):
        return _render_auth(title='Reset your password', action='/forgot-password',
                            fields=FORGOT_FIELDS, button='Email me a reset link',
                            footer=footer, error=error, notice=notice)

    if request.method != 'POST':
        return page()

    email = (request.form.get('email') or '').strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > _MAX_EMAIL_LEN:
        return page(error='Enter a valid email address.')

    # Throttle per IP (reuses the shared failed-login counters; no-op without
    # Redis) so this form can't flood inboxes or probe for accounts in bulk.
    # Every request counts against the budget — there's no "success" to clear.
    throttle_id = f'reset|{request.remote_addr}'
    if not cache.login_attempt_ok(throttle_id):
        return page(error='Too many attempts — please wait a few minutes and try again.')
    cache.record_login_failure(throttle_id)

    user = db.get_user_by_email(email)
    if user:
        token = db.create_password_reset(user['id'])
        base  = APP_BASE_URL or request.host_url.rstrip('/')
        mailer.send_password_reset(email, f'{base}/reset-password?token={token}')
    # Identical response whether or not the account exists, so this form
    # can't be used to discover which emails are registered.
    return page(notice='If an account exists for that email, a reset link is on its way.')


@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    footer = '<a href="/login">Back to sign in</a>'
    token  = (request.values.get('token') or '').strip()

    def invalid_page():
        # Dead link → offer the request-a-new-one form right there.
        return _render_auth(
            title='Reset your password', action='/forgot-password',
            fields=FORGOT_FIELDS, button='Email me a reset link', footer=footer,
            error='That reset link is invalid or has expired — request a new one.')

    if not _RESET_TOKEN_RE.match(token):
        return invalid_page()

    def page(error=''):
        fields = (RESET_FIELDS_BASE +
                  f'<input type="hidden" name="token" value="{token}">')
        return _render_auth(title='Choose a new password', action='/reset-password',
                            fields=fields, button='Set new password',
                            footer=footer, error=error)

    if request.method != 'POST':
        return page() if db.get_reset_user_id(token) else invalid_page()

    # Per-IP cap on reset submissions (the token itself is unguessable; this
    # just bounds submission volume).
    if not cache.rate_limit_ok('reset-ip', request.remote_addr, 10, 900):
        return page('Too many attempts — please wait a few minutes and try again.')

    password = request.form.get('password') or ''
    if len(password) < 8:
        return page('Password must be at least 8 characters.')
    if len(password) > _MAX_PASSWORD_LEN:
        return page(f'Password must be at most {_MAX_PASSWORD_LEN} characters.')

    # Atomic claim: marks the token used + sets the new hash in one
    # transaction, so a double-submit can't redeem the link twice.
    if db.consume_password_reset(token, password) is None:
        return invalid_page()
    return redirect('/login?reset=done')


@app.route('/logout', methods=['POST'])
def logout():
    # POST-only: a GET logout can be triggered by a cross-site top-level
    # navigation (SameSite=Lax sends the session cookie on those), which is a
    # logout-CSRF nuisance. A POST is not sent cross-site under Lax, so this
    # closes that vector. The frontend "Sign out" control submits a form POST.
    # Revoke THIS device's persistent token (if any) and drop its cookie.
    token = request.cookies.get(REMEMBER_COOKIE)
    if token:
        db.delete_remember_token(token)
    session.clear()
    resp = redirect('/login')
    _clear_remember_cookie(resp)
    return resp


@app.route('/logout-all', methods=['POST'])
@requires_auth
def logout_all():
    """Sign out everywhere: revoke EVERY persistent token for this user, not
    just this device's. The headline feature the stateful token model buys —
    e.g. after losing a device. Other sessions drop on their next request (their
    remember cookie no longer resolves, and their session cookie isn't renewed)."""
    db.delete_user_remember_tokens(current_user_id())
    session.clear()
    resp = redirect('/login')
    _clear_remember_cookie(resp)
    return resp


# ── Main page ─────────────────────────────────────────────────
@app.route('/')
def index():
    """Serve the SPA. With the guest tier ON, anonymous visitors get it too (the
    SPA boots in guest mode from /api/me's signed_in:false); with it OFF this
    falls back to the old behaviour — anonymous visitors are sent to /login."""
    if current_user_id() is None and not GUEST_TIER:
        return redirect('/login')
    return send_file(HTML)


# ── /api/<endpoint>/<ticker> dispatcher ───────────────────────
@app.route('/api/<endpoint>/<ticker>')
@public_route(120, 30, 60, ticker_quota=True)   # signed-in 120/min/user · guest 30/min/IP (+ daily distinct-ticker cap)
def api(endpoint, ticker):
    """Single-ticker dispatcher. Each endpoint is a one-arg(ticker) callable
    registered in _API_ROUTES (defined at module-end so the lookup table can
    reference every helper without forward-references)."""
    handler = _API_ROUTES.get(endpoint)
    if handler is None:
        return Response('Not found', status=404)
    # Sanity-gate the path segment before it reaches the data layer: covers
    # tickers (AAPL, BRK.B, BF-B), fund symbols, and 13F CIKs (digits). Junk
    # or oversized segments are rejected here instead of burning an FMP call.
    if not _SYMBOL_RE.match(ticker):
        return json_error(400, 'Invalid symbol.')
    # Guest tier: only the lightweight research endpoints are open (see
    # _GUEST_ENDPOINTS). Everything else — full financials & history, the deep
    # View-All pages, the raw transcript, and every AI feature — needs an account.
    if _is_guest() and endpoint not in _GUEST_ENDPOINTS:
        return _signin_required('Sign in free to unlock full financials, history, and AI features.')
    if endpoint in _API_FMP_REQUIRED and not FMP_KEY:
        return json_error(503, _DATA_UNAVAILABLE_MSG)
    # Free-plan metering for the per-ticker Claude features (news summary,
    # upcoming events, company description, earnings-transcript summary) lives
    # inside their own adapters via free_quota / hand-rolled counters — there is
    # no blanket Pro gate here anymore.
    return handler(ticker.upper())


# ── Universal search ──────────────────────────────────────────
# Off the /api/<endpoint>/<ticker> dispatcher because the query is free text
# (institution names contain spaces), so it travels as ?q= instead of a path
# segment. Delegates straight to the data layer like every other adapter.
@app.route('/api/search')
@public_route(30, 10, 60)     # signed-in 30/min/user · guest 10/min/IP
def api_search():
    if not FMP_KEY:
        return json_error(503, _DATA_UNAVAILABLE_MSG)
    return _search_fmp(request.args.get('q') or '')


# Sector page. Off the dispatcher because a sector name has spaces ("Real
# Estate") and would fail the path-segment _SYMBOL_RE gate — so it travels as
# ?name= like search does. Market-wide data, so no Pro gate (mirrors the free
# home-page sector strip); shared-cached per sector in fmp._sector_overview_fmp.
@app.route('/api/sector')
@public_route(30, 15, 60)     # signed-in 30/min/user · guest 15/min/IP
def api_sector():
    if not FMP_KEY:
        return json_error(503, _DATA_UNAVAILABLE_MSG)
    sector = canonical_sector(request.args.get('name') or '')
    if not sector:
        return json_error(404, 'Unknown sector.')
    return _sector_overview_fmp(sector)


# ── Market dashboard (home page) ──────────────────────────────
# Off the /api/<endpoint>/<ticker> dispatcher because these are market-wide,
# not per-ticker. (Flask prefers static rules over converter rules, so
# /api/market/* never falls through to the dispatcher.) Data shaping lives in
# fmp.py / ai.py; these handlers just gate and delegate.
@app.route('/api/market/overview')
@public_route(60, 20, 60)     # signed-in 60/min/user · guest 20/min/IP
def api_market_overview():
    if not FMP_KEY:
        return json_error(503, _DATA_UNAVAILABLE_MSG)
    return _market_overview_fmp()


@app.route('/api/market/calendar')
@public_route(60, 20, 60)     # signed-in 60/min/user · guest 20/min/IP
def api_market_calendar():
    if not FMP_KEY:
        return json_error(503, _DATA_UNAVAILABLE_MSG)
    return _market_calendar_fmp()


@app.route('/api/market/summary')
@requires_auth
@rate_limited(10, 60)         # Claude brief; already globally cached 2min + single-flight
@free_quota('market_brief', _FREE_AI_LIMITS['market_brief'])  # free plan: lifetime cap (the SPA gates the auto-load behind a Generate button)
def api_market_summary():
    return ai.market_summary()


# ── Institutional Activity streaming loader ───────────────────
# Streams the View Activity build as Server-Sent Events: one `data:` frame
# carrying {"progress": {...}} per 13F quarter as it resolves, then a final
# frame with {"data": {...}}. Lets the loading bar step per-quarter on a cold
# cache load WITHOUT Redis (progress rides the response stream), and accelerate
# on a warm load (every frame arrives near-instantly).
#
# Why SSE + padding (not plain NDJSON): in production the app sits behind an
# edge proxy (Railway) that BUFFERS small response chunks until a few KB have
# accumulated — so tiny ~40-byte progress lines never flush until the large final
# payload pushes the buffer over its threshold, and the bar appears frozen at
# "0 of 20" until the very end. `text/event-stream` makes proxies treat the
# response as unbuffered, `X-Accel-Buffering: no` disables nginx proxy buffering,
# and the per-frame comment padding makes each frame independently exceed common
# byte thresholds — so every progress tick is delivered immediately. (Locally,
# via the dev server, none of this is needed; it just doesn't hurt.)
# Kept off the dispatcher because it returns a streaming Response, not a
# one-shot JSON body.
_SSE_PAD = ':' + (' ' * 4096) + '\n'   # comment line — ignored by the EventSource parser

@app.route('/api/institutional-activity-stream/<ticker>')
@requires_auth
def api_institutional_activity_stream(ticker):
    if not FMP_KEY:
        return json_error(503, _DATA_UNAVAILABLE_MSG)
    if not _SYMBOL_RE.match(ticker):
        return json_error(400, 'Invalid symbol.')

    n = 40 if _is_pro() else _FREE_INST_QUARTERS
    def gen():
        for msg in _institutional_activity_stream(ticker.upper(), n):
            yield _SSE_PAD + 'data: ' + json.dumps(msg) + '\n\n'

    return Response(stream_with_context(gen()),
                    mimetype='text/event-stream',
                    headers={'X-Accel-Buffering': 'no',
                             'Cache-Control': 'no-cache'})


# ── Analysis endpoints ────────────────────────────────────────
@app.route('/api/analyze', methods=['POST'])
@requires_auth
@rate_limited(5, 60)          # Monte-Carlo run — heavy CPU, fresh every call
@rate_limited(25, 3600)       # + hourly ceiling
@free_quota('analyze', 2)     # free plan: 2 lifetime uses
def api_analyze():
    """Run the full statistical evaluator on a strategy folder's closed trades.
    Heavy lifting lives in analyze.compute_metrics(); the Claude prose summary
    is added separately via ai.analysis_summary() (it's optional)."""
    body = request.get_json(silent=True) or {}
    raw_trades = body.get('trades')
    if not isinstance(raw_trades, list):
        raw_trades = []
    folder_name = str(body.get('folderName') or 'All Trades').strip()
    benchmark_ticker = str(body.get('benchmark') or 'SPY').strip().upper()
    if not _SYMBOL_RE.match(benchmark_ticker):
        benchmark_ticker = 'SPY'
    try:
        num_trials = max(1, min(int(body.get('numTrials') or 1), 100_000))
    except (TypeError, ValueError):
        num_trials = 1
    request_id = str(body.get('requestId') or '').strip() or None

    # Keep only fully-closed trades with the fields needed for account-level math.
    closed = [t for t in raw_trades if isinstance(t, dict)
              and t.get('closedAt') and t.get('closedPrice') is not None
              and t.get('entry') is not None and t.get('portfolioPct') is not None]
    if len(closed) < 3:
        return json_error(400,
            f'Need at least 3 closed trades with entry/closedPrice/portfolioPct; '
            f'got {len(closed)}.')

    metrics = analyze.compute_metrics(closed, num_trials, benchmark_ticker, folder_name)
    if metrics['core']['n'] < 3:
        return json_error(400, 'Not enough valid trades after filtering.')

    metrics['ai_summary'] = ai.analysis_summary(metrics, closed)

    analyze.save_snapshot(current_user_id(), folder_name, metrics, request_id=request_id)
    return json_ok(analyze.json_safe(metrics))


@app.route('/api/analyze-history')
@requires_auth
def api_analyze_history():
    """Compact snapshot list for the History view (newest first), THIS user only."""
    try:
        data = db.list_history(current_user_id())   # already newest-first
        return json_ok([analyze.compact_snapshot(s) for s in data])
    except Exception as e:
        return json_error(500, str(e))


@app.route('/api/analyze/cancel', methods=['POST'])
@requires_auth
def api_analyze_cancel():
    """User clicked Back during analysis. Mark the requestId as cancelled so
    save_snapshot drops it if it gets there later; also delete any matching
    snapshot already saved in case the server beat the cancel signal."""
    body = request.get_json(silent=True) or {}
    rid  = (body.get('requestId') or '').strip()
    if not rid:
        return json_ok({'cancelled': 0, 'removed': 0})

    analyze.mark_cancelled(rid)
    try:
        removed = db.delete_history_by_request(current_user_id(), rid)
    except Exception:
        removed = 0
    return json_ok({'cancelled': 1, 'removed': removed})


@app.route('/api/analyze-history/entry/<string:timestamp>')
@requires_auth
def api_analyze_history_entry(timestamp):
    """Full saved analysis for a single timestamp — used by the 'View' button
    in the History table so the user can re-display any past run."""
    try:
        match = db.get_history_entry(current_user_id(), timestamp)
        if not match:
            return json_error(404, 'Snapshot not found')
        return json_ok(match)
    except Exception as e:
        return json_error(500, str(e))


@app.route('/api/analyze-history/delete', methods=['POST'])
@requires_auth
def api_analyze_history_delete():
    """Remove a snapshot by `timestamp`, or wipe this user's history with {all: true}."""
    body = request.get_json(silent=True) or {}
    try:
        if body.get('all'):
            db.delete_history(current_user_id(), wipe=True)
            return json_ok({'removed': 'all'})

        ts = body.get('timestamp')
        if not ts:
            return json_error(400, 'Provide `timestamp` (or {"all": true}).')
        removed = db.delete_history(current_user_id(), timestamp=ts)
        return json_ok({'removed': removed})
    except Exception as e:
        return json_error(500, str(e))


# ── Per-user Store (backs the frontend localStorage replacement) ──
@app.route('/api/me', methods=['GET'])
@public_route(60, 30, 60)
def api_me():
    """The current account state, fetched once at boot so the SPA can apply the
    freemium gates (hide/disable Pro features, show remaining uses). Anonymous
    callers get plan:'guest' + signed_in:false so the SPA boots in guest mode;
    Pro accounts report no caps."""
    if _is_guest():
        return json_ok({
            'signed_in': False,
            'plan':      'guest',
            'usage':     {},
            'limits':    {},
            'open_signup': OPEN_SIGNUP,          # lets the SPA word the sign-in nudge
            'billing_enabled':    billing.enabled(),
            'can_manage_billing': False,
        })
    plan = _current_plan()
    pro  = plan == 'pro'
    user = db.get_user_by_id(current_user_id()) or {}
    return json_ok({
        'signed_in': True,
        'email': session.get('email'),
        'plan':  plan,
        'usage':  {} if pro else db.get_all_feature_usage(current_user_id()),
        'limits': {} if pro else dict(_FREE_AI_LIMITS),
        'open_signup': OPEN_SIGNUP,
        'billing_enabled':    billing.enabled(),
        # Only subscribers (have a Stripe customer) can open the manage/cancel portal.
        'can_manage_billing': billing.enabled() and bool(user.get('stripe_customer_id')),
    })


# ── Billing (Stripe) ──────────────────────────────────────────
def _base_url():
    return APP_BASE_URL or request.host_url.rstrip('/')


@app.route('/api/billing/checkout', methods=['POST'])
@requires_auth
@rate_limited(10, 60)
def api_billing_checkout():
    """Start a Pro subscription checkout; returns the hosted Stripe URL to
    redirect to. Already-pro accounts are sent to the portal instead."""
    if not billing.enabled():
        return json_error(503, 'Billing is not configured.')
    user = db.get_user_by_id(current_user_id())
    if not user:
        return json_error(401, 'Authentication required.')
    if _current_plan() == 'pro':
        # Already subscribed — offer management rather than a second sub.
        url = billing.create_portal_session(user, _base_url())
        return json_ok({'url': url, 'already_pro': True}) if url else json_ok({'already_pro': True})
    url = billing.create_checkout_session(user, _base_url())
    if not url:
        return json_error(502, 'Could not start checkout. Please try again.')
    return json_ok({'url': url})


@app.route('/api/billing/portal', methods=['POST'])
@requires_auth
@rate_limited(10, 60)
def api_billing_portal():
    """Open the Stripe Customer Portal (manage card / cancel) for a subscriber."""
    if not billing.enabled():
        return json_error(503, 'Billing is not configured.')
    user = db.get_user_by_id(current_user_id())
    url  = billing.create_portal_session(user or {}, _base_url())
    if not url:
        return json_error(400, 'No subscription to manage.')
    return json_ok({'url': url})


@app.route('/api/billing/grant-pro', methods=['POST'])
@requires_auth
@rate_limited(10, 60)
def api_billing_grant_pro():
    """Grant the current account Pro for free — monetisation is disabled, so the
    "Upgrade to Pro" button unlocks Pro directly instead of going through Stripe.
    Persists plan='pro' + the granted_pro flag (so _sync_comped_plan won't demote
    it) and updates the session so every gate applies immediately. The Stripe
    checkout path (api_billing_checkout / billing.py) is left intact but unused."""
    uid = current_user_id()
    db.set_user_plan(uid, 'pro')
    db.set_granted_pro(uid, True)
    session['plan']       = 'pro'
    session['pro_sticky'] = True
    return json_ok({'plan': 'pro'})


@app.route('/api/billing/cancel-pro', methods=['POST'])
@requires_auth
@rate_limited(10, 60)
def api_billing_cancel_pro():
    """Cancel a free (directly-granted) Pro membership — the counterpart to
    grant-pro now that monetisation is off. Downgrades to free, clears the
    granted_pro flag, and updates the session so the gates re-apply immediately.
    (A real Stripe subscriber, if any legacy ones exist, cancels via the Customer
    Portal instead — the SPA only calls this for non-Stripe pros. Note: an account
    listed in PRO_EMAILS will be re-promoted on the next request by design.)"""
    uid = current_user_id()
    db.set_user_plan(uid, 'free')
    db.set_granted_pro(uid, False)
    session['plan']       = 'free'
    session['pro_sticky'] = False
    return json_ok({'plan': 'free'})


@app.route('/api/billing/sync', methods=['POST'])
@requires_auth
def api_billing_sync():
    """Re-read the user's plan from the DB into the session (bypassing the
    cached session value). Called by the SPA after returning from checkout so
    the new Pro status takes effect without a re-login — the webhook updates the
    DB, this pulls it into the session."""
    user = db.get_user_by_id(current_user_id()) or {}
    plan = user.get('plan', 'free')
    session['plan'] = plan
    return json_ok({'plan': plan})


@app.route('/api/stripe/webhook', methods=['POST'])
def api_stripe_webhook():
    """Stripe → us. NO auth (Stripe calls it) and NOT rate-limited; security is
    the signature check inside billing.handle_webhook, the only thing that can
    grant/revoke Pro. Reads the RAW body (signature is over the raw bytes)."""
    status, msg = billing.handle_webhook(request.get_data(), request.headers.get('Stripe-Signature', ''))
    return Response(msg, status=status)


@app.route('/api/store', methods=['GET'])
@public_route(60, 30, 60)
def api_store_get():
    """All of this user's key→value data, for the frontend to hydrate once on
    page load. Guests have no server-side store (their recents live in
    localStorage), so they get an empty object — boot must not 401 for them."""
    if _is_guest():
        return json_ok({})
    try:
        return json_ok(db.get_all_kv(current_user_id()))
    except Exception as e:
        return json_error(500, str(e))


@app.route('/api/store/<key>', methods=['PUT'])
@requires_auth
def api_store_put(key):
    """Upsert one Store key for this user. Body: {"value": <any JSON>}."""
    if not _KV_KEY_RE.match(key or ''):
        return json_error(400, 'Invalid store key.')
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or 'value' not in body:
        return json_error(400, 'Body must be {"value": ...}.')
    if len(json.dumps(body['value'])) > _MAX_KV_VALUE_LEN:
        return json_error(413, 'Store value too large (limit 1 MB per key).')
    try:
        db.set_kv(current_user_id(), key, body['value'])
        return json_ok({'ok': True})
    except Exception as e:
        return json_error(500, str(e))


@app.route('/api/store/<key>', methods=['DELETE'])
@requires_auth
def api_store_delete(key):
    """Remove one Store key for this user (e.g. clearSetups)."""
    if not _KV_KEY_RE.match(key or ''):
        return json_error(400, 'Invalid store key.')
    try:
        db.delete_kv(current_user_id(), key)
        return json_ok({'ok': True})
    except Exception as e:
        return json_error(500, str(e))


# ── AI Strategy: describe / find / find-auto ──────────────────
_TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.\-]{0,9}$')


@app.route('/api/strategy/describe', methods=['POST'])
@requires_auth
@rate_limited(6, 60)          # Claude-backed
@free_quota('strategy_describe', 2)   # free plan: 2 lifetime uses
def api_strategy_describe():
    """Tier 1 — Claude reads CLOSED + ACTIVE trades + notes and writes the strategy.
    Active trades are included as evidence of the trader's current thinking,
    marked [OPEN] so Claude doesn't treat unknown outcomes as wins/losses."""
    if not ANTHROPIC_KEY:
        return json_error(503, 'Set ANTHROPIC_KEY to enable AI features')
    body = request.get_json(silent=True) or {}
    trades = body.get('trades') or []
    closed_count = sum(1 for t in trades if t.get('closedAt'))
    active_count = sum(1 for t in trades if not t.get('closedAt') and t.get('entry') not in (None, 0))
    total = closed_count + active_count
    if total < 3:
        return json_error(400,
            f'Need at least 3 trades total (open + closed); got {total} '
            f'({closed_count} closed, {active_count} open).')

    # Fetch chart context for every trade in parallel (silently skipped for
    # trades where the ticker is delisted / data older than FMP's window).
    # Each trade dict is keyed by id() so the summary builder can splice the
    # context into the right line.
    chart_contexts = {}
    valid_trades   = [t for t in trades if t.get('entry') not in (None, 0)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for t, ctx in zip(valid_trades, ex.map(strategy._fetch_trade_chart_context, valid_trades)):
            if ctx:
                chart_contexts[id(t)] = ctx

    trades_text = strategy._build_trades_summary_for_claude(trades, chart_contexts)
    folder_name = (body.get('folderName') or 'Untitled strategy').strip()

    chart_covered = len(chart_contexts)
    user = (f"Strategy folder: {folder_name}\n"
            f"Closed trades: {closed_count}   Open trades: {active_count}   "
            f"Chart context available for: {chart_covered}\n\n"
            f"Trades (chronological, oldest first; [OPEN] = still in progress; "
            f"'chart:' line shows pre-trade trend + MFE/MAE during hold):\n"
            f"{trades_text}")

    text, err = ai.claude_call(ai._SYS_STRATEGY_DESCRIBE, user,
                               max_tokens=1500, timeout=60)
    if err:
        return json_error(502, err)
    return json_ok({
        'description':  text,
        'closed_count': closed_count,
        'active_count': active_count,
        'trade_count':  total,
    })


@app.route('/api/strategy/find', methods=['POST'])
@requires_auth
@rate_limited(6, 60)          # Claude-backed
@free_quota('find_setups', 2)         # free plan: 2 lifetime uses (Analyze List)
def api_strategy_find():
    """Tier 2 — User supplies a watchlist; Claude triages each ticker into
    BUY_NOW / SETTING_UP / NOT_WORTH against the strategy description."""
    if not ANTHROPIC_KEY:
        return json_error(503, 'Set ANTHROPIC_KEY to enable AI features')
    body = request.get_json(silent=True) or {}
    description = (body.get('description') or '').strip()
    if len(description) < 50:
        return json_error(400, 'Provide a strategy description (run /api/strategy/describe first).')

    # Normalise + validate the user's ticker list.
    raw_tickers = body.get('tickers') or []
    if isinstance(raw_tickers, str):
        raw_tickers = re.split(r'[\s,;]+', raw_tickers)
    tickers = []
    seen = set()
    for t in raw_tickers:
        t = (t or '').strip().upper()
        if not t or t in seen:
            continue
        if not _TICKER_RE.match(t):
            continue
        seen.add(t)
        tickers.append(t)
    if not tickers:
        return json_error(400, 'Provide a list of tickers (e.g. ["AAPL","MSFT"] or "AAPL,MSFT,GOOGL").')
    if len(tickers) > 80:
        return json_error(400, f'Watchlist too large ({len(tickers)} tickers). Limit is 80.')

    # Parallel snapshot fetch.
    snapshots = []
    failed    = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for ticker, snap in zip(tickers, ex.map(strategy._fetch_ticker_snapshot, tickers)):
            if snap and snap.get('price'):
                snapshots.append(snap)
            else:
                failed.append(ticker)
    if not snapshots:
        return json_error(502, 'Failed to fetch market data for any ticker in the list.')

    return strategy.triage_setups(description, snapshots,
                                  requested=len(tickers), failed=failed)


@app.route('/api/strategy/find-auto', methods=['POST'])
@requires_auth
@rate_limited(6, 60)          # Claude-backed
@free_quota('find_auto', 2)   # free plan: 2 lifetime uses
def api_strategy_find_auto():
    """Auto-Scan Market — pipeline:

      1. Fetch chart snapshots for the user's WATCHLIST tickers.
      2. Derive an FMP screener filter spec from majority patterns in those
         snapshots (price range, RSI band, SMA distance, common candle
         patterns, etc.). This replaces the previous Claude-from-description
         filter step — the watchlist is a better signal of what the user is
         looking for than a paragraph of prose.
      3. Run the FMP /company-screener with those filters.
      4. Fetch snapshots for the screener survivors that AREN'T already in
         the user's watchlist (the point is to surface NEW tickers).
      5. Cut the snapshot list by Python-side technical filters.
      6. Triage final survivors against the strategy description via Claude.

    The strategy description still drives the per-ticker triage in step 6 —
    only the universe-narrowing in steps 2–5 changed."""
    if not ANTHROPIC_KEY:
        return json_error(503, 'Set ANTHROPIC_KEY to enable AI features')
    if not FMP_KEY:
        return json_error(503, _DATA_UNAVAILABLE_MSG)

    body = request.get_json(silent=True) or {}
    description = (body.get('description') or '').strip()
    if len(description) < 50:
        return json_error(400, 'Provide a strategy description first.')

    # ── Watchlist is now required — that's what we derive filters from. ──
    raw_tickers = body.get('tickers') or []
    if isinstance(raw_tickers, str):
        raw_tickers = re.split(r'[\s,;]+', raw_tickers)
    tickers, seen = [], set()
    for t in raw_tickers:
        t = (t or '').strip().upper()
        if not t or t in seen or not _TICKER_RE.match(t):
            continue
        seen.add(t)
        tickers.append(t)
    if not tickers:
        return json_error(400,
            'Auto-Scan now derives filters from your watchlist — '
            'add at least one ticker first.')
    if len(tickers) > 80:
        return json_error(400, f'Watchlist too large ({len(tickers)} tickers). Limit is 80.')

    # ── Stage 1: snapshot the watchlist (parallel). ──────────────
    watch_snaps, watch_failed = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for ticker, snap in zip(tickers, ex.map(strategy._fetch_ticker_snapshot, tickers)):
            if snap and snap.get('price'):
                watch_snaps.append(snap)
            else:
                watch_failed.append(ticker)
    if not watch_snaps:
        return json_error(502,
            'Could not fetch market data for any watchlist ticker — '
            'cannot derive filters from an empty universe.')

    # ── Stage 2: derive filters from majority watchlist patterns. ──
    # Caller may pass `filters` to override (power-user / testing path).
    filters = strategy._derive_filters_from_snapshots(watch_snaps)
    body_filters = body.get('filters')
    if isinstance(body_filters, dict):
        filters.update(body_filters)

    # ── Stage 3: FMP screener. ──────────────────────────────────
    fmp_results, err = strategy._run_fmp_screener(filters)
    if err:
        return json_error(502, f'Screener call failed: {err}')
    if not fmp_results:
        return json_ok({
            'buy_now': [], 'setting_up': [], 'not_worth': [],
            'scanned_count': 0, 'requested': 0, 'failed': watch_failed,
            'filters_used':   filters,
            'fmp_count':      0,
            'watchlist_size': len(watch_snaps),
            'message': ('Screener returned 0 candidates from your watchlist patterns. '
                        'Try a more diverse watchlist or remove outlier tickers.'),
        })

    # ── Stage 4: snapshot the survivors, excluding watchlist tickers. ──
    # The whole point of Auto-Scan is to find NEW ideas, not re-suggest the
    # tickers the user already has on their watchlist.
    watchlist_set = set(tickers)
    max_results   = int(filters.get('max_results') or 60)
    to_fetch      = [r['symbol'] for r in fmp_results
                     if r.get('symbol')
                     and _TICKER_RE.match(r['symbol'])
                     and r['symbol'].upper() not in watchlist_set][:max_results * 2]
    if not to_fetch:
        return json_error(502,
            'FMP screener returned no NEW symbols — every match is already in '
            'your watchlist. Try removing some watchlist tickers or widening the search.')

    snapshots, snap_failed = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for ticker, snap in zip(to_fetch, ex.map(strategy._fetch_ticker_snapshot, to_fetch)):
            if snap and snap.get('price'):
                snapshots.append(snap)
            else:
                snap_failed.append(ticker)
    if not snapshots:
        return json_error(502, 'Could not fetch market data for any screener candidate.')

    # ── Stage 5: Python-side technical cut. ──────────────────────
    survivors = strategy._apply_technical_filters(snapshots, filters)[:max_results]
    if not survivors:
        return json_ok({
            'buy_now': [], 'setting_up': [], 'not_worth': [],
            'scanned_count': 0, 'requested': len(to_fetch), 'failed': snap_failed,
            'filters_used':   filters,
            'fmp_count':      len(fmp_results),
            'watchlist_size': len(watch_snaps),
            'message': (f'Screener returned {len(fmp_results)} candidates, '
                        f'{len(snapshots)} had fetchable technicals, but 0 passed the '
                        f'technical filters. Your watchlist patterns may be too narrow — '
                        f'try adding more variety.'),
        })

    # ── Stage 6: Claude triage against the strategy description. ──
    resp = strategy.triage_setups(
        description, survivors,
        requested=len(to_fetch), failed=snap_failed,
        source_label='MARKET SCREENER RESULTS',
    )
    payload = json.loads(resp.get_data(as_text=True))
    payload['filters_used']   = filters
    payload['fmp_count']      = len(fmp_results)
    payload['watchlist_size'] = len(watch_snaps)
    return json_ok(payload)


# ── /api/<endpoint>/<ticker> dispatch table ───────────────────
# Each handler takes a single upper-case ticker; query params are read
# directly from `request.args` when needed.

def _ep_quote(ticker):
    return json_ok(_fmp_to_quote(_fmp_get_quote(ticker) or []))

def _ep_profile(ticker):
    """Build the frontend-shaped profile, then attach `floatShares` from FMP's
    `/shares-float` endpoint. Pass-through: whatever FMP returns is what the
    Float tile shows. No reliability checks, no fallbacks, no derivation —
    if FMP gives a number, the tile shows it; if not, the tile shows "—"."""
    prof_raw = _fmp_get_profile(ticker) or []
    out      = _fmp_to_profile(prof_raw)

    sf = _first(_fmp_get('/shares-float', symbol=ticker)) or {}
    if sf.get('floatShares'):
        out['floatShares'] = _to_ms_per_share(sf['floatShares'])

    return json_ok(out)

def _ep_metrics(ticker):
    ratios = _fmp_get('/ratios-ttm',      symbol=ticker) or []
    keymet = _fmp_get('/key-metrics-ttm', symbol=ticker) or []
    quote  = _fmp_get_quote(ticker)   or []
    prof   = _fmp_get_profile(ticker) or []
    return json_ok(_fmp_to_metrics(ratios, keymet, quote, prof))

def _ep_news(ticker):
    # 180 days back. FMP uses 'from'/'to' YYYY-MM-DD.
    from datetime import datetime, timedelta
    today_str = datetime.utcnow().strftime('%Y-%m-%d')
    from_str  = (datetime.utcnow() - timedelta(days=180)).strftime('%Y-%m-%d')
    raw = (_fmp_get('/news/stock', symbols=ticker, from_=from_str, to=today_str, limit=50)
           or _fmp_get('/news/stock', symbols=ticker, limit=50)
           or [])
    return json_ok(_fmp_to_news(raw))

def _ep_summarize(ticker):
    # News on Chart's "Analyze Period" IS the metered premium feature: free users
    # get _FREE_AI_LIMITS['news_chart'] AI analyses. A run that finds nothing in
    # the window (no news AND no earnings → the response's `noContent` flag) is
    # NOT counted, so analysing a quiet period doesn't burn a use. Pro = unlimited.
    uid   = current_user_id()
    free  = not _is_pro()
    limit = _FREE_AI_LIMITS['news_chart']
    if free and db.get_feature_usage(uid, 'news_chart') >= limit:
        return _pro_required(
            f"You've used all {limit} free News-on-Chart analyses. "
            "Upgrade to Pro for unlimited access.")
    resp = ai.summarize_news(ticker,
                             request.args.get('from', ''),
                             request.args.get('to',   ''))
    if free and 200 <= getattr(resp, 'status_code', 500) < 300:
        if not (resp.get_json() or {}).get('noContent'):
            db.incr_feature_usage(uid, 'news_chart')
    return resp

def _ep_candles(ticker):
    return _candles_fmp(ticker, request.args.get('range', '1mo'))

# Free plan: statements limited to 3 years / 6 quarters (server-enforced).
_FREE_STATEMENT_YEARS    = 3
_FREE_STATEMENT_QUARTERS = 6
# Free plan: institutional-activity history limited to 8 quarters.
_FREE_INST_QUARTERS      = 8

def _ep_fundamentals(ticker):
    if _is_pro():
        return _fundamentals_fmp(ticker)
    return _fundamentals_fmp(ticker, max_annual=_FREE_STATEMENT_YEARS,
                             max_quarter=_FREE_STATEMENT_QUARTERS)

def _ep_institutional_activity(ticker):
    n = 40 if _is_pro() else _FREE_INST_QUARTERS
    return _institutional_activity_fmp(ticker, num_quarters=n)

def _ep_fund_overview(ticker):
    return _fund_overview_fmp(ticker, include_all_holdings=True)

def _ep_company_description(ticker):
    """Claude-reformatted version of the company's profile.description.
    Loaded separately from /fundamentals so the page renders fast and the
    formatted prose swaps in a few seconds later. Falls back to the raw
    FMP description if Claude is unavailable or returns empty.

    Free plan: metered at 2 lifetime uses. The SPA doesn't auto-fetch this for
    free users — it shows a "Generate (N free left)" button, so a use is only
    spent on a deliberate click. Once the cap is hit we return a `pro_required`
    marker (the frontend shows the upgrade nudge); a use is counted only when
    Claude actually produces the formatted prose (source='claude'), never on the
    raw-text fallback."""
    uid  = current_user_id()
    free = not _is_pro()
    if free and db.get_feature_usage(uid, 'company_desc') >= _FREE_AI_LIMITS['company_desc']:
        return json_ok({'description': '', 'source': 'pro', 'pro_required': True})
    profile = _first(_fmp_get_profile(ticker)) or {}
    raw = (profile.get('description') or '').strip()
    if not raw:
        return json_ok({'description': '', 'source': 'fmp'})
    # Skip Claude for very short descriptions — nothing to reformat.
    if len(raw) < 200:
        return json_ok({'description': raw, 'source': 'fmp'})
    formatted, err = ai.format_company_description(ticker, raw)
    if err or not formatted:
        return json_ok({'description': raw, 'source': 'fmp'})
    if free:
        db.incr_feature_usage(uid, 'company_desc')
    return json_ok({'description': formatted, 'source': 'claude'})


def _ep_earnings_transcript(ticker):
    """Fetch the latest earnings-call transcript and add a Claude-generated
    bullet summary. The raw `content` field is always included so the frontend
    can open a full-transcript page without a second round-trip.

    Plan split: the raw transcript (Read Transcript) is ALWAYS free. The AI bullet
    summary is metered at 2 lifetime free uses. Pro auto-includes the summary.
    For free we only run Claude when the frontend explicitly asks (?summary=1) —
    so the auto-load that fetches the raw text never spends a use:
      • no ?summary=1  → raw transcript, summary_points=None, summary_metered=True
                         (the SPA shows a "Generate (N free left)" button)
      • ?summary=1 + quota left → run Claude, count a use only if it produced
                                  bullets, return summary_points
      • ?summary=1 + cap hit    → summary_points=None, summary_pro_required=True"""
    t = _earnings_transcript_data(ticker)
    if not t:
        return json_ok({'transcript': None})
    if _is_pro():
        t['summary_points'] = ai.summarize_earnings_transcript(
            ticker, t.get('date', ''), t['content']
        )
        return json_ok({'transcript': t})
    # Free plan.
    t['summary_points'] = None
    if request.args.get('summary') != '1':
        t['summary_metered'] = True            # raw-only fetch; offer Generate
        return json_ok({'transcript': t})
    uid = current_user_id()
    if db.get_feature_usage(uid, 'transcript') >= _FREE_AI_LIMITS['transcript']:
        t['summary_pro_required'] = True
        return json_ok({'transcript': t})
    points = ai.summarize_earnings_transcript(ticker, t.get('date', ''), t['content'])
    t['summary_points'] = points
    if points:                                 # count only a real generation
        db.incr_feature_usage(uid, 'transcript')
    return json_ok({'transcript': t})


def _ep_events(ticker):
    """Upcoming-events adapter. Metered for free at _FREE_AI_LIMITS['events']
    lifetime uses (the SPA gates the fetch behind a Generate button). Hand-rolled
    rather than @free_quota — like News-on-Chart, a run that finds NO upcoming
    events ('events' is empty) does NOT burn a use; only a non-empty result
    counts. ai.upcoming_events already returns a non-2xx on failure, so failures
    never count either."""
    uid  = current_user_id()
    free = not _is_pro()
    limit = _FREE_AI_LIMITS['events']
    if free and db.get_feature_usage(uid, 'events') >= limit:
        return _pro_required(
            f"You've used all {limit} free upcoming-events extractions. "
            "Upgrade to Pro for unlimited access.")
    resp = ai.upcoming_events(ticker)
    if free and 200 <= getattr(resp, 'status_code', 500) < 300:
        if (resp.get_json() or {}).get('events'):   # non-empty list → catalysts found → count
            db.incr_feature_usage(uid, 'events')
    return resp


_API_ROUTES = {
    # Lightweight: 1 FMP call → translate → return.
    'quote':            _ep_quote,
    'profile':          _ep_profile,
    'metrics':          _ep_metrics,
    'news':             _ep_news,
    'recommendations':  _recommendations_fmp,
    # Composite / multi-call endpoints.
    'targets':          _targets_fmp,
    'analyst-activity': _analyst_activity_fmp,
    'institutional':    _institutional_fmp,
    'institutional-activity': _ep_institutional_activity,
    'insider-activity':       _insider_activity_fmp,
    'candles':          _ep_candles,
    'earnings-history': _earnings_history,
    'next-earnings':    _next_earnings_fmp,
    'fundamentals':     _ep_fundamentals,
    'earnings-transcript': _ep_earnings_transcript,
    # ETF / mutual fund / institution pages. 'fund-overview' serves both fund
    # types (FMP's /etf/* endpoints answer for mutual funds too); 'institution'
    # takes a CIK in the <ticker> slot (digits — upper-casing is a no-op).
    'fund-overview':    _ep_fund_overview,
    'fund-history':     _fund_history_fmp,
    'institution':      _institution_fmp,
    # Claude-backed (all metered for free — 2 lifetime uses each).
    'summarize':           _ep_summarize,
    'events':              _ep_events,
    'company-description': _ep_company_description,
}

# Endpoints that hit FMP (so they need FMP_KEY). `summarize` is excluded
# because it can still answer from no-news → fallback line.
_API_FMP_REQUIRED = {
    'quote', 'profile', 'metrics', 'news', 'recommendations',
    'targets', 'analyst-activity', 'institutional', 'institutional-activity',
    'candles', 'earnings-history', 'next-earnings', 'fundamentals', 'insider-activity',
    'earnings-transcript', 'events', 'company-description',
    'fund-overview', 'fund-history', 'institution',
}

# All per-ticker Claude endpoints (summarize, events, company-description,
# earnings-transcript) are metered for free accounts (lifetime caps in
# _FREE_AI_LIMITS) rather than hard Pro-gated — the metering lives inside each
# adapter (free_quota for market_brief/find_auto; hand-rolled counters in
# `_ep_summarize`, `_ep_events`, `_ep_company_description`,
# `_ep_earnings_transcript` so a use is spent only on a real Claude generation).
# There is no blanket Pro allow-list anymore.

# Dispatcher endpoints the anonymous GUEST tier may call (everything else needs
# an account — see the api() guest gate). Guests get the lightweight research
# data that powers the main stock/ETF/fund/institution pages (quote, profile,
# key-stat metrics, news, price chart, analyst consensus + targets, institutional
# SUMMARY). Deliberately excluded: `fundamentals` (full financials), the deep
# View-All pages (`analyst-activity`, `institutional-activity`, `insider-activity`,
# `fund-history`), the raw transcript, and every AI feature.
_GUEST_ENDPOINTS = {
    'quote', 'profile', 'metrics', 'news', 'recommendations', 'targets',
    'candles', 'earnings-history', 'next-earnings', 'institutional',
    'fund-overview', 'institution',
}
