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
import json, re, datetime, concurrent.futures
from flask import Flask, request, redirect, Response, send_file, session, stream_with_context
from functools import wraps

from config import (
    ANTHROPIC_KEY, FMP_KEY, SECRET_KEY, HTML, OPEN_SIGNUP, COOKIE_SECURE,
    _AUTH_PAGE, LOGIN_FIELDS, REGISTER_FIELDS_BASE, INVITE_FIELD,
    json_ok, json_error,
)
from fmp import (
    _fmp_get, _fmp_get_quote, _fmp_get_profile, _first, _to_ms_per_share,
    _fmp_to_quote, _fmp_to_profile, _fmp_to_metrics,
    _fmp_to_news,
    _candles_fmp, _earnings_history, _targets_fmp, _recommendations_fmp, _institutional_fmp,
    _institutional_activity_fmp, _institutional_activity_stream,
    _fundamentals_fmp, _analyst_activity_fmp, _insider_activity_fmp,
    _earnings_transcript_fmp, _earnings_transcript_data,
    _search_fmp, _fund_overview_fmp, _fund_history_fmp, _institution_fmp,
    _market_overview_fmp, _market_calendar_fmp,
)
import ai
import analyze
import strategy
import db
import cache


# ── Flask app ─────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = SECRET_KEY
# If SECRET_KEY is not fixed in .env, sessions expire on server restart.
# Add SECRET_KEY=<random hex> to .env for sessions that survive restarts.

# Session-cookie hardening. HttpOnly keeps JS from reading the cookie; SameSite
# blocks it on cross-site requests (mitigates CSRF); Secure restricts it to
# HTTPS. Secure defaults ON (production is HTTPS) — the local dev runner in
# stock_server.py turns it OFF so login works over http://localhost.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30),
)

_EMAIL_RE  = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_KV_KEY_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,128}$')   # Store keys: known + ss_*_<id>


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


def requires_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user_id():
            return json_error(401, 'Authentication required.')
        if not session.get('is_admin'):
            return json_error(403, 'Admin only.')
        return f(*args, **kwargs)
    return decorated


def _login_user(user):
    """Establish the signed-in session for a user dict."""
    session.permanent  = True
    session['user_id']  = user['id']
    session['email']    = user['email']
    session['is_admin'] = user['is_admin']


def _render_auth(*, title, error, fields, action, button, footer):
    err_html = f'<p class="error">{error}</p>' if error else ''
    html = _AUTH_PAGE.format(title=title, error=err_html, fields=fields,
                             action=action, button=button, footer=footer)
    return Response(html, content_type='text/html; charset=utf-8')


@app.route('/login', methods=['GET', 'POST'])
def login():
    footer = '<a href="/register">Need an account? Register</a>'
    if request.method == 'POST':
        email    = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''
        # Throttle brute force per email+IP (no-op without Redis).
        throttle_id = f'{email}|{request.remote_addr}'
        if not cache.login_attempt_ok(throttle_id):
            return _render_auth(
                title='Sign in', action='/login', fields=LOGIN_FIELDS,
                button='Sign in', footer=footer,
                error='Too many attempts — please wait a few minutes and try again.')
        user = db.verify_user(email, password)
        if user:
            cache.clear_login_failures(throttle_id)
            _login_user(user)
            return redirect('/')
        cache.record_login_failure(throttle_id)
        return _render_auth(
            title='Sign in', action='/login', fields=LOGIN_FIELDS,
            button='Sign in', footer=footer,
            error='Incorrect email or password.')
    return _render_auth(title='Sign in', action='/login', fields=LOGIN_FIELDS,
                        button='Sign in', footer=footer, error='')


@app.route('/register', methods=['GET', 'POST'])
def register():
    # Invite field shown only when sign-up is invite-only.
    fields = REGISTER_FIELDS_BASE + ('' if OPEN_SIGNUP else INVITE_FIELD)
    footer = '<a href="/login">Already have an account? Sign in</a>'

    def page(error=''):
        return _render_auth(title='Create account', action='/register',
                            fields=fields, button='Create account',
                            footer=footer, error=error)

    if request.method != 'POST':
        return page()

    email    = (request.form.get('email') or '').strip().lower()
    password = request.form.get('password') or ''
    invite   = (request.form.get('invite') or '').strip()

    if not _EMAIL_RE.match(email):
        return page('Enter a valid email address.')
    if len(password) < 8:
        return page('Password must be at least 8 characters.')
    if not OPEN_SIGNUP and not db.invite_is_open(invite):
        return page('A valid, unused invite code is required.')

    try:
        user = db.create_user(email, password)
    except ValueError:
        return page('An account with that email already exists.')

    # Atomically claim the invite now; if we lost a race for it, undo the user.
    if not OPEN_SIGNUP and not db.consume_invite(invite, user['id']):
        db.delete_user(user['id'])
        return page('That invite code was just used. Ask for a new one.')

    _login_user(user)
    return redirect('/')


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')


# ── Admin ─────────────────────────────────────────────────────
@app.route('/api/admin/invite', methods=['POST'])
@requires_admin
def api_admin_invite():
    """Mint a single-use invite code (admin only). Bootstrap admin is seeded
    from ADMIN_EMAIL/ADMIN_PASSWORD at startup (see db.init_db)."""
    code = db.create_invite(current_user_id())
    return json_ok({'invite': code})


# ── Main page ─────────────────────────────────────────────────
@app.route('/')
@requires_auth
def index():
    return send_file(HTML)


# ── /api/<endpoint>/<ticker> dispatcher ───────────────────────
@app.route('/api/<endpoint>/<ticker>')
@requires_auth
def api(endpoint, ticker):
    """Single-ticker dispatcher. Each endpoint is a one-arg(ticker) callable
    registered in _API_ROUTES (defined at module-end so the lookup table can
    reference every helper without forward-references)."""
    handler = _API_ROUTES.get(endpoint)
    if handler is None:
        return Response('Not found', status=404)
    if endpoint in _API_FMP_REQUIRED and not FMP_KEY:
        return json_error(503,
            'FMP_KEY not configured. Add your Premium key to .env to enable data endpoints.')
    return handler(ticker.upper())


# ── Universal search ──────────────────────────────────────────
# Off the /api/<endpoint>/<ticker> dispatcher because the query is free text
# (institution names contain spaces), so it travels as ?q= instead of a path
# segment. Delegates straight to the data layer like every other adapter.
@app.route('/api/search')
@requires_auth
def api_search():
    if not FMP_KEY:
        return json_error(503,
            'FMP_KEY not configured. Add your Premium key to .env to enable data endpoints.')
    return _search_fmp(request.args.get('q') or '')


# ── Market dashboard (home page) ──────────────────────────────
# Off the /api/<endpoint>/<ticker> dispatcher because these are market-wide,
# not per-ticker. (Flask prefers static rules over converter rules, so
# /api/market/* never falls through to the dispatcher.) Data shaping lives in
# fmp.py / ai.py; these handlers just gate and delegate.
@app.route('/api/market/overview')
@requires_auth
def api_market_overview():
    if not FMP_KEY:
        return json_error(503,
            'FMP_KEY not configured. Add your Premium key to .env to enable data endpoints.')
    return _market_overview_fmp()


@app.route('/api/market/calendar')
@requires_auth
def api_market_calendar():
    if not FMP_KEY:
        return json_error(503,
            'FMP_KEY not configured. Add your Premium key to .env to enable data endpoints.')
    return _market_calendar_fmp()


@app.route('/api/market/summary')
@requires_auth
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
        return json_error(503,
            'FMP_KEY not configured. Add your Premium key to .env to enable data endpoints.')

    def gen():
        for msg in _institutional_activity_stream(ticker.upper()):
            yield _SSE_PAD + 'data: ' + json.dumps(msg) + '\n\n'

    return Response(stream_with_context(gen()),
                    mimetype='text/event-stream',
                    headers={'X-Accel-Buffering': 'no',
                             'Cache-Control': 'no-cache'})


# ── Analysis endpoints ────────────────────────────────────────
@app.route('/api/analyze', methods=['POST'])
@requires_auth
def api_analyze():
    """Run the full statistical evaluator on a strategy folder's closed trades.
    Heavy lifting lives in analyze.compute_metrics(); the Claude prose summary
    is added separately via ai.analysis_summary() (it's optional)."""
    body = request.get_json(silent=True) or {}
    raw_trades = body.get('trades') or []
    folder_name = (body.get('folderName') or 'All Trades').strip()
    benchmark_ticker = (body.get('benchmark') or 'SPY').strip().upper()
    num_trials = max(1, int(body.get('numTrials') or 1))
    request_id = (body.get('requestId') or '').strip() or None

    # Keep only fully-closed trades with the fields needed for account-level math.
    closed = [t for t in raw_trades
              if t.get('closedAt') and t.get('closedPrice') is not None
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
@app.route('/api/store', methods=['GET'])
@requires_auth
def api_store_get():
    """All of this user's key→value data, for the frontend to hydrate once on
    page load."""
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
        return json_error(503,
            'Set FMP_KEY in .env to enable Auto-Scan Market. '
            'Get a free key at https://site.financialmodelingprep.com')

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
    return ai.summarize_news(ticker,
                             request.args.get('from', ''),
                             request.args.get('to',   ''))

def _ep_candles(ticker):
    return _candles_fmp(ticker, request.args.get('range', '1mo'))

def _ep_company_description(ticker):
    """Claude-reformatted version of the company's profile.description.
    Loaded separately from /fundamentals so the page renders fast and the
    formatted prose swaps in a few seconds later. Falls back to the raw
    FMP description if Claude is unavailable or returns empty."""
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
    return json_ok({'description': formatted, 'source': 'claude'})


def _ep_earnings_transcript(ticker):
    """Fetch the latest earnings-call transcript and add a Claude-generated
    bullet summary. The raw `content` field is always included so the frontend
    can open a full-transcript page without a second round-trip."""
    t = _earnings_transcript_data(ticker)
    if not t:
        return json_ok({'transcript': None})
    summary_points = ai.summarize_earnings_transcript(
        ticker, t.get('date', ''), t['content']
    )
    t['summary_points'] = summary_points
    return json_ok({'transcript': t})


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
    'institutional-activity': _institutional_activity_fmp,
    'insider-activity':       _insider_activity_fmp,
    'candles':          _ep_candles,
    'earnings-history': _earnings_history,
    'fundamentals':     _fundamentals_fmp,
    'earnings-transcript': _ep_earnings_transcript,
    # ETF / mutual fund / institution pages. 'fund-overview' serves both fund
    # types (FMP's /etf/* endpoints answer for mutual funds too); 'institution'
    # takes a CIK in the <ticker> slot (digits — upper-casing is a no-op).
    'fund-overview':    _fund_overview_fmp,
    'fund-history':     _fund_history_fmp,
    'institution':      _institution_fmp,
    # Claude-backed.
    'summarize':           _ep_summarize,
    'events':              ai.upcoming_events,
    'company-description': _ep_company_description,
}

# Endpoints that hit FMP (so they need FMP_KEY). `summarize` is excluded
# because it can still answer from no-news → fallback line.
_API_FMP_REQUIRED = {
    'quote', 'profile', 'metrics', 'news', 'recommendations',
    'targets', 'analyst-activity', 'institutional', 'institutional-activity',
    'candles', 'earnings-history', 'fundamentals', 'insider-activity',
    'earnings-transcript', 'events', 'company-description',
    'fund-overview', 'fund-history', 'institution',
}
