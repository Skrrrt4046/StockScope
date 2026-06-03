"""
StockScope — Flask routes.

Every URL the browser hits lives here. Routes are deliberately thin:
they parse the request, delegate to a feature module (fmp / ai / analyze /
strategy), shape the response, and return. No business logic in this file.

Layout:
  • Flask app + auth decorator + login/logout/index
  • Single-ticker dispatcher  /api/<endpoint>/<ticker>  (_API_ROUTES table)
  • Analysis endpoints        /api/analyze, /analyze-history, /analyze/cancel
  • Strategy endpoints        /api/strategy/describe, /find, /find-auto

Why the dispatcher pattern: the 12 single-ticker GETs (quote, profile,
metrics, …) share auth + FMP_KEY gating + ticker normalisation. The dict
lets each handler be a one-arg(ticker) callable and keeps the route body
to ~6 lines. Adding a new endpoint is a one-liner in _API_ROUTES.
"""
import os, json, re, concurrent.futures
from flask import Flask, request, redirect, Response, send_file, session
from functools import wraps

from config import (
    ANTHROPIC_KEY, FMP_KEY, APP_PASSWORD, SECRET_KEY, HTML,
    LOGIN_PAGE, json_ok, json_error,
)
from fmp import (
    _fmp_get, _fmp_get_quote, _fmp_get_profile, _first, _to_ms_per_share,
    _fmp_to_finnhub_quote, _fmp_to_finnhub_profile, _fmp_to_finnhub_metrics,
    _fmp_to_finnhub_news, _fmp_to_finnhub_recommendations, _fmp_to_finnhub_estimates,
    _candles_fmp, _earnings_history, _targets_fmp, _institutional_fmp,
    _institutional_activity_fmp,
    _fundamentals_fmp, _analyst_activity_fmp,
    _earnings_transcript_fmp, _earnings_transcript_data,
)
import ai
import analyze
import strategy


# ── Flask app ─────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = SECRET_KEY
# If SECRET_KEY is not fixed in .env, sessions expire on server restart.
# Add SECRET_KEY=<random hex> to .env for sessions that survive restarts.


# ── Auth ──────────────────────────────────────────────────────
def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not APP_PASSWORD or session.get('authenticated'):
            return f(*args, **kwargs)
        return redirect('/login')
    return decorated


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        if APP_PASSWORD and request.form.get('password') == APP_PASSWORD:
            session.permanent = True
            session['authenticated'] = True
            return redirect('/')
        error_html = '<p class="error">Incorrect password — please try again.</p>'
        return Response(LOGIN_PAGE.format(error=error_html), content_type='text/html; charset=utf-8')
    return Response(LOGIN_PAGE.format(error=''), content_type='text/html; charset=utf-8')


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')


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

    analyze.save_snapshot(folder_name, metrics, request_id=request_id)
    return json_ok(analyze.json_safe(metrics))


@app.route('/api/analyze-history')
@requires_auth
def api_analyze_history():
    """Compact snapshot list for the History view (newest first)."""
    try:
        if not os.path.exists(analyze.ANALYSIS_HISTORY_FILE):
            return json_ok([])
        with open(analyze.ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        data = sorted(data, key=lambda s: s.get('timestamp', ''), reverse=True)
        return json_ok([analyze.compact_snapshot(s) for s in data])
    except Exception as e:
        return json_error(500, str(e))


@app.route('/api/analyze/cancel', methods=['POST'])
@requires_auth
def api_analyze_cancel():
    """User clicked Back during analysis. Mark the requestId as cancelled so
    save_snapshot drops it if it gets there later; also wipe any matching
    snapshot already on disk in case the server beat the cancel signal."""
    body = request.get_json(silent=True) or {}
    rid  = (body.get('requestId') or '').strip()
    if not rid:
        return json_ok({'cancelled': 0, 'removed': 0})

    analyze.mark_cancelled(rid)

    removed = 0
    try:
        if os.path.exists(analyze.ANALYSIS_HISTORY_FILE):
            with open(analyze.ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            before = len(data)
            data   = [s for s in data if s.get('requestId') != rid]
            removed = before - len(data)
            if removed:
                with open(analyze.ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2)
    except Exception:
        pass
    return json_ok({'cancelled': 1, 'removed': removed})


@app.route('/api/analyze-history/entry/<string:timestamp>')
@requires_auth
def api_analyze_history_entry(timestamp):
    """Full saved analysis for a single timestamp — used by the 'View' button
    in the History table so the user can re-display any past run."""
    try:
        if not os.path.exists(analyze.ANALYSIS_HISTORY_FILE):
            return json_error(404, 'No history')
        with open(analyze.ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        match = next((s for s in data if s.get('timestamp') == timestamp), None)
        if not match:
            return json_error(404, 'Snapshot not found')
        return json_ok(match)
    except Exception as e:
        return json_error(500, str(e))


@app.route('/api/analyze-history/delete', methods=['POST'])
@requires_auth
def api_analyze_history_delete():
    """Remove a snapshot by `timestamp`, or wipe the whole file with `{all: true}`."""
    body = request.get_json(silent=True) or {}
    try:
        if body.get('all'):
            with open(analyze.ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
                json.dump([], f)
            return json_ok({'removed': 'all'})

        ts = body.get('timestamp')
        if not ts:
            return json_error(400, 'Provide `timestamp` (or {"all": true}).')
        if not os.path.exists(analyze.ANALYSIS_HISTORY_FILE):
            return json_ok({'removed': 0})
        with open(analyze.ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        before = len(data)
        data   = [s for s in data if s.get('timestamp') != ts]
        with open(analyze.ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
        return json_ok({'removed': before - len(data)})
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
    return json_ok(_fmp_to_finnhub_quote(_fmp_get_quote(ticker) or []))

def _ep_profile(ticker):
    """Build the Finnhub-style profile, then attach `floatShares` from FMP's
    `/shares-float` endpoint. Pass-through: whatever FMP returns is what the
    Float tile shows. No reliability checks, no fallbacks, no derivation —
    if FMP gives a number, the tile shows it; if not, the tile shows "—"."""
    prof_raw = _fmp_get_profile(ticker) or []
    out      = _fmp_to_finnhub_profile(prof_raw)

    sf = _first(_fmp_get('/shares-float', symbol=ticker)) or {}
    if sf.get('floatShares'):
        out['floatShares'] = _to_ms_per_share(sf['floatShares'])

    return json_ok(out)

def _ep_metrics(ticker):
    ratios = _fmp_get('/ratios-ttm',      symbol=ticker) or []
    keymet = _fmp_get('/key-metrics-ttm', symbol=ticker) or []
    quote  = _fmp_get_quote(ticker)   or []
    prof   = _fmp_get_profile(ticker) or []
    return json_ok(_fmp_to_finnhub_metrics(ratios, keymet, quote, prof))

def _ep_news(ticker):
    # 180 days back. FMP uses 'from'/'to' YYYY-MM-DD.
    from datetime import datetime, timedelta
    today_str = datetime.utcnow().strftime('%Y-%m-%d')
    from_str  = (datetime.utcnow() - timedelta(days=180)).strftime('%Y-%m-%d')
    raw = (_fmp_get('/news/stock', symbols=ticker, from_=from_str, to=today_str, limit=50)
           or _fmp_get('/news/stock', symbols=ticker, limit=50)
           or [])
    return json_ok(_fmp_to_finnhub_news(raw))

def _ep_recommendations(ticker):
    grades = _fmp_get('/grades-consensus', symbol=ticker) or []
    return json_ok(_fmp_to_finnhub_recommendations(grades))

def _ep_estimates(ticker):
    est = _fmp_get('/analyst-estimates', symbol=ticker, period='quarter', limit=8) or []
    return json_ok(_fmp_to_finnhub_estimates(est))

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
    'recommendations':  _ep_recommendations,
    'estimates':        _ep_estimates,
    # Composite / multi-call endpoints.
    'targets':          _targets_fmp,
    'analyst-activity': _analyst_activity_fmp,
    'institutional':    _institutional_fmp,
    'institutional-activity': _institutional_activity_fmp,
    'candles':          _ep_candles,
    'earnings-history': _earnings_history,
    'fundamentals':     _fundamentals_fmp,
    'earnings-transcript': _ep_earnings_transcript,
    # Claude-backed.
    'summarize':           _ep_summarize,
    'events':              ai.upcoming_events,
    'company-description': _ep_company_description,
}

# Endpoints that hit FMP (so they need FMP_KEY). `summarize` is excluded
# because it can still answer from no-news → fallback line.
_API_FMP_REQUIRED = {
    'quote', 'profile', 'metrics', 'news', 'recommendations', 'estimates',
    'targets', 'analyst-activity', 'institutional', 'institutional-activity',
    'candles', 'earnings-history', 'fundamentals',
    'earnings-transcript', 'events', 'company-description',
}
