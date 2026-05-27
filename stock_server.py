"""
StockScope — Flask server
  Local:    python stock_server.py
  Production: gunicorn stock_server:app
"""
from flask import Flask, request, redirect, make_response, Response, send_file, session
from functools import wraps
from datetime import datetime, timedelta
import json, os, secrets, threading, math, requests
import numpy as np
from scipy import stats as scipy_stats
from dotenv import load_dotenv

load_dotenv()

# ── Config ────────────────────────────────────────────────────
FINNHUB       = 'https://finnhub.io/api/v1'
FINNHUB_KEY   = os.environ.get('FINNHUB_KEY',   '')
ANTHROPIC_KEY = os.environ.get('ANTHROPIC_KEY', '')
APP_PASSWORD  = os.environ.get('APP_PASSWORD',  '')
SECRET_KEY    = os.environ.get('SECRET_KEY',    secrets.token_hex(32))
PORT          = int(os.environ.get('PORT', 5000))
HTML          = os.path.join(os.path.dirname(__file__), 'stock_research.html')

# ── Flask app ─────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = SECRET_KEY
# If SECRET_KEY is not fixed in .env, sessions expire on server restart.
# Add SECRET_KEY=<random hex> to .env for sessions that survive restarts.

# ── Shared HTTP session ───────────────────────────────────────
HTTP = requests.Session()
HTTP.headers.update({
    'User-Agent':      'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept':          'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
})

_YF_CRUMB    = None
_CRUMB_LOCK  = threading.Lock()
_EVENTS_CACHE = {}
_CACHE_LOCK   = threading.Lock()


def _get_yf_crumb():
    global _YF_CRUMB
    with _CRUMB_LOCK:
        if not _YF_CRUMB:
            HTTP.get('https://finance.yahoo.com/', timeout=10)
            r = HTTP.get('https://query1.finance.yahoo.com/v1/test/getcrumb', timeout=10)
            crumb = r.text.strip()
            if r.status_code != 200 or crumb.startswith('{'):
                raise Exception(f'Yahoo Finance crumb failed: {crumb[:120]}')
            _YF_CRUMB = crumb
        return _YF_CRUMB


def _reset_yf_crumb():
    global _YF_CRUMB
    with _CRUMB_LOCK:
        _YF_CRUMB = None


# ── Login page HTML ───────────────────────────────────────────
_LOGIN_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>StockScope — Sign in</title>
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
    h1 {{ font-size: 22px; font-weight: 700; text-align: center; margin-bottom: 28px; }}
    input[type=password] {{
      width: 100%; padding: 10px 14px; margin-bottom: 14px;
      background: #0d1117; border: 1px solid #30363d; border-radius: 6px;
      color: #e6edf3; font-size: 14px; outline: none; transition: border-color .15s;
    }}
    input[type=password]:focus {{ border-color: #58a6ff; }}
    button {{
      width: 100%; padding: 10px; background: #238636; border: none;
      border-radius: 6px; color: #fff; font-size: 14px; font-weight: 600;
      cursor: pointer; transition: background .15s;
    }}
    button:hover {{ background: #2ea043; }}
    .error {{ color: #f85149; font-size: 13px; text-align: center; margin-bottom: 14px; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>StockScope</h1>
    {error}
    <form method="POST" action="/login">
      <input type="password" name="password" placeholder="Password" autofocus>
      <button type="submit">Sign in</button>
    </form>
  </div>
</body>
</html>
"""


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
        return Response(_LOGIN_PAGE.format(error=error_html), content_type='text/html; charset=utf-8')
    return Response(_LOGIN_PAGE.format(error=''), content_type='text/html; charset=utf-8')


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')


# ── Main page ─────────────────────────────────────────────────
@app.route('/')
@requires_auth
def index():
    return send_file(HTML)


# ── API routes ────────────────────────────────────────────────
@app.route('/api/<endpoint>/<ticker>')
@requires_auth
def api(endpoint, ticker):
    ticker = ticker.upper()
    today  = datetime.utcnow()
    k      = FINNHUB_KEY

    if endpoint == 'targets':
        return _targets_yahoo(ticker)
    if endpoint == 'institutional':
        return _institutional(ticker)
    if endpoint == 'summarize':
        return _summarize(ticker,
                          request.args.get('from', ''),
                          request.args.get('to',   ''))
    if endpoint == 'events':
        return _events(ticker)
    if endpoint == 'candles':
        return _candles_yahoo(ticker, request.args.get('range', '1mo'))
    if endpoint == 'earnings-history':
        return _earnings_history(ticker)

    routes = {
        'quote':           f'{FINNHUB}/quote?symbol={ticker}&token={k}',
        'profile':         f'{FINNHUB}/stock/profile2?symbol={ticker}&token={k}',
        'metrics':         f'{FINNHUB}/stock/metric?symbol={ticker}&metric=all&token={k}',
        'news':            (f'{FINNHUB}/company-news?symbol={ticker}'
                            f'&from={(today - timedelta(days=90)).strftime("%Y-%m-%d")}'
                            f'&to={today.strftime("%Y-%m-%d")}&token={k}'),
        'recommendations': f'{FINNHUB}/stock/recommendation?symbol={ticker}&token={k}',
        'estimates':       f'{FINNHUB}/stock/eps-estimates?symbol={ticker}&freq=quarterly&token={k}',
    }

    url = routes.get(endpoint)
    if not url:
        return Response('Not found', status=404)
    try:
        r = HTTP.get(url, timeout=12)
        return Response(r.content, status=r.status_code, content_type='application/json')
    except requests.RequestException as e:
        return _json_error(502, str(e))


# ── Helpers ───────────────────────────────────────────────────
def _json_ok(data):
    return Response(json.dumps(data).encode(), content_type='application/json')

def _json_error(status, msg):
    return Response(json.dumps({'error': msg}).encode(),
                    status=status, content_type='application/json')


# ── Business logic ────────────────────────────────────────────
def _candles_yahoo(ticker, range_par='1mo'):
    range_days = {
        '1d': 1, '5d': 5, '1mo': 30, '3mo': 90,
        '6mo': 183, '1y': 365, '2y': 730, '5y': 1825,
    }
    delta = range_days.get(range_par, 183)
    now   = datetime.utcnow()
    p2    = int(now.timestamp())
    p1    = int((now - timedelta(days=delta)).timestamp())
    url   = (f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}'
             f'?interval=1d&period1={p1}&period2={p2}')
    try:
        r      = HTTP.get(url, timeout=12)
        yf     = r.json()
        result = (yf.get('chart') or {}).get('result') or []
        if not result:
            return _json_ok({'s': 'no_data'})
        res  = result[0]
        q    = (res.get('indicators') or {}).get('quote', [{}])[0]
        data = {
            's': 'ok',
            't': res.get('timestamp', []),
            'c': q.get('close',  []),
            'h': q.get('high',   []),
            'l': q.get('low',    []),
            'o': q.get('open',   []),
            'v': q.get('volume', []),
        }
        return _json_ok(data)
    except Exception as e:
        return _json_error(502, str(e))


def _earnings_history(ticker):
    try:
        today   = datetime.utcnow()
        to_date = today.strftime('%Y-%m-%d')

        hist_url = f'{FINNHUB}/stock/earnings?symbol={ticker}&token={FINNHUB_KEY}'
        hist     = HTTP.get(hist_url, timeout=12).json() or []

        cal_from = (today - timedelta(days=365)).strftime('%Y-%m-%d')
        cal_url  = (f'{FINNHUB}/calendar/earnings'
                    f'?from={cal_from}&to={to_date}&symbol={ticker}&token={FINNHUB_KEY}')
        cal      = HTTP.get(cal_url, timeout=12).json().get('earningsCalendar') or []

        cal_dates = {}
        for item in cal:
            q, y, d = item.get('quarter'), item.get('year'), item.get('date', '')
            if q and y and d:
                cal_dates[(q, y)] = d

        six_months_ago = (today - timedelta(days=183)).strftime('%Y-%m-%d')
        results, seen  = [], set()
        for item in hist:
            period  = item.get('period', '')
            quarter = item.get('quarter')
            year    = item.get('year')
            if not period or not quarter or not year:
                continue

            actual_date = cal_dates.get((quarter, year))
            if not actual_date:
                try:
                    period_dt   = datetime.strptime(period, '%Y-%m-%d')
                    actual_date = (period_dt + timedelta(days=30)).strftime('%Y-%m-%d')
                except ValueError:
                    continue

            if actual_date < six_months_ago or actual_date > to_date:
                continue

            key = (quarter, year)
            if key in seen:
                continue
            seen.add(key)

            results.append({
                'date':     actual_date,
                'quarter':  quarter,
                'year':     year,
                'actual':   item.get('actual'),
                'estimate': item.get('estimate'),
                'surprise': item.get('surprisePercent'),
            })

        return _json_ok(results)
    except Exception as e:
        return _json_error(502, str(e))


def _targets_yahoo(ticker):
    global _YF_CRUMB
    try:
        crumb = _get_yf_crumb()
        url   = (f'https://query1.finance.yahoo.com/v10/finance/quoteSummary/{ticker}'
                 f'?modules=financialData&crumb={crumb}')
        r     = HTTP.get(url, timeout=12)
        if r.status_code == 401:
            _reset_yf_crumb()
            crumb = _get_yf_crumb()
            url   = (f'https://query1.finance.yahoo.com/v10/finance/quoteSummary/{ticker}'
                     f'?modules=financialData&crumb={crumb}')
            r     = HTTP.get(url, timeout=12)
        qs  = r.json()
        res = ((qs.get('quoteSummary') or {}).get('result') or [])
        if not res:
            return _json_ok({})
        fd = res[0].get('financialData', {})
        def raw(key): return (fd.get(key) or {}).get('raw')
        return _json_ok({
            'targetMean':       raw('targetMeanPrice'),
            'targetHigh':       raw('targetHighPrice'),
            'targetLow':        raw('targetLowPrice'),
            'targetMedian':     raw('targetMedianPrice'),
            'numberOfAnalysts': raw('numberOfAnalystOpinions'),
        })
    except Exception as e:
        return _json_error(502, str(e))


def _institutional(ticker):
    global _YF_CRUMB
    out = {'yahoo': None, 'nasdaq': None}

    try:
        crumb = _get_yf_crumb()
        url   = (f'https://query1.finance.yahoo.com/v10/finance/quoteSummary/{ticker}'
                 f'?modules=majorHoldersBreakdown,institutionOwnership,fundOwnership&crumb={crumb}')
        r     = HTTP.get(url, timeout=12)
        if r.status_code == 401:
            _reset_yf_crumb()
            crumb = _get_yf_crumb()
            url   = (f'https://query1.finance.yahoo.com/v10/finance/quoteSummary/{ticker}'
                     f'?modules=majorHoldersBreakdown,institutionOwnership,fundOwnership&crumb={crumb}')
            r     = HTTP.get(url, timeout=12)
        if r.status_code == 200:
            out['yahoo'] = r.json()
    except Exception as e:
        print(f'  [institutional yahoo] {e}')

    try:
        url = (f'https://api.nasdaq.com/api/company/{ticker}/institutional-holdings'
               f'?limit=15&type=TOTAL&sortColumn=marketValue&sortOrder=DESC')
        r   = HTTP.get(url, headers={
            'Accept':   'application/json, text/plain, */*',
            'Origin':   'https://www.nasdaq.com',
            'Referer':  'https://www.nasdaq.com/',
        }, timeout=12)
        if r.status_code == 200:
            out['nasdaq'] = r.json()
    except Exception as e:
        print(f'  [institutional nasdaq] {e}')

    return _json_ok(out)


def _summarize(ticker, from_date, to_date):
    if not ANTHROPIC_KEY:
        return _json_error(503, 'Set ANTHROPIC_KEY to enable AI summaries')
    try:
        news_url = (f'{FINNHUB}/company-news?symbol={ticker}'
                    f'&from={from_date}&to={to_date}&token={FINNHUB_KEY}')
        articles = HTTP.get(news_url, timeout=12).json()
    except Exception as e:
        return _json_error(502, f'Failed to fetch news: {e}')

    if not articles:
        return _json_ok({'summary': f'No news found for {ticker} between {from_date} and {to_date}.'})

    lines = []
    for a in articles[:40]:
        dt = datetime.utcfromtimestamp(a.get('datetime', 0)).strftime('%Y-%m-%d')
        lines.append(f'- [{dt}] {a.get("headline", "")} ({a.get("source", "")})')

    no_news_line  = f'No news found for {ticker} between {from_date} and {to_date}.'
    system_prompt = (
        'You are a deterministic text-emitting function. You ALWAYS produce one of exactly '
        'two outputs and nothing else:\n'
        '  (A) A markdown bullet list of 2–4 lines, each starting with "- [+] " or "- [-] " '
        '      or "- [~] ".\n'
        '  (B) The single fallback line provided in the user message, verbatim.\n\n'
        'You NEVER ask questions. You NEVER request more information. You NEVER explain your '
        'reasoning, apologize, hedge, or address the user. You NEVER mention that headlines '
        'are missing, mismatched, off-topic, or insufficient. If the input is imperfect you '
        'silently emit output (B). There is no third option.'
    )
    prompt = (
        f'TICKER: {ticker}\n'
        f'PERIOD: {from_date} to {to_date}\n\n'
        'CANDIDATE HEADLINES (some may be off-topic — ignore those silently):\n'
        + '\n'.join(lines) +
        f'\n\nTASK: From the candidate headlines above, keep only those clearly about {ticker} '
        '(the company itself, its products, its leadership, its filings, its earnings, or its '
        'direct parent/subsidiary). Discard headlines about other tickers, generic sector '
        'commentary, market wraps, or unrelated companies — do not mention that you discarded them.\n\n'
        'OUTPUT (A) — if at least one headline survives filtering:\n'
        'Emit 2–4 markdown bullets, one per key event that meaningfully moved the price. '
        'Format each exactly:\n'
        '- [+] **Event title (date):** One sentence on what happened and how it likely moved the stock.\n'
        '[+] = price-up event, [-] = price-down event, [~] = neutral/mixed. '
        'No intro line, no closing line, no commentary outside the bullets.\n\n'
        'OUTPUT (B) — if ZERO headlines survive filtering:\n'
        f'Emit this single line verbatim and nothing else:\n{no_news_line}'
    )

    try:
        cr = HTTP.post(
            'https://api.anthropic.com/v1/messages',
            headers={
                'x-api-key':         ANTHROPIC_KEY,
                'anthropic-version': '2023-06-01',
                'content-type':      'application/json',
            },
            json={
                'model':      'claude-haiku-4-5-20251001',
                'max_tokens': 350,
                'system':     system_prompt,
                'messages':   [{'role': 'user', 'content': prompt}],
            },
            timeout=30,
        )
        if cr.status_code != 200:
            return _json_error(502, f'Claude API error {cr.status_code}: {cr.text[:200]}')
        summary = cr.json()['content'][0]['text']
        return _json_ok({'summary': summary, 'articles': articles[:20]})
    except Exception as e:
        return _json_error(502, str(e))


def _events(ticker):
    if not ANTHROPIC_KEY:
        return _json_error(503, 'Set ANTHROPIC_KEY to enable Upcoming Events')

    today     = datetime.utcnow()
    from_date = today.strftime('%Y-%m-%d')
    to_date   = (today + timedelta(days=90)).strftime('%Y-%m-%d')

    cache_key = (ticker, from_date)
    with _CACHE_LOCK:
        if cache_key in _EVENTS_CACHE:
            return _json_ok({'events': _EVENTS_CACHE[cache_key]})

    earnings_lines = []
    try:
        url = (f'{FINNHUB}/calendar/earnings'
               f'?from={from_date}&to={to_date}&symbol={ticker}&token={FINNHUB_KEY}')
        cal = HTTP.get(url, timeout=12).json().get('earningsCalendar') or []
        for e in cal:
            when = ('Before Market Open' if e.get('hour') == 'bmo'
                    else 'After Market Close' if e.get('hour') == 'amc' else '')
            q, y = e.get('quarter', ''), e.get('year', '')
            earnings_lines.append(
                f"- CONFIRMED {e.get('date')}: Q{q} {y} Earnings"
                + (f' ({when})' if when else ''))
    except Exception as ex:
        print(f'  [events finnhub earnings] {ex}')

    try:
        global _YF_CRUMB
        crumb = _get_yf_crumb()
        url   = (f'https://query1.finance.yahoo.com/v10/finance/quoteSummary/{ticker}'
                 f'?modules=calendarEvents&crumb={crumb}')
        r     = HTTP.get(url, timeout=12)
        if r.status_code == 401:
            _reset_yf_crumb()
            crumb = _get_yf_crumb()
            url   = (f'https://query1.finance.yahoo.com/v10/finance/quoteSummary/{ticker}'
                     f'?modules=calendarEvents&crumb={crumb}')
            r     = HTTP.get(url, timeout=12)
        if r.status_code == 200:
            res = ((r.json().get('quoteSummary') or {}).get('result') or [])
            if res:
                cal_ev     = res[0].get('calendarEvents', {})
                earn_dates = (cal_ev.get('earnings') or {}).get('earningsDate', [])
                if earn_dates:
                    best = earn_dates[0].get('fmt', '')
                    if best and best >= from_date:
                        label = f'- CONFIRMED {best}: Earnings Release (Yahoo Finance)'
                        if not any(best in line for line in earnings_lines):
                            earnings_lines.append(label)
                ex_div = (cal_ev.get('exDividendDate') or {}).get('fmt', '')
                if ex_div and from_date <= ex_div <= to_date:
                    earnings_lines.append(f'- CONFIRMED {ex_div}: Ex-Dividend Date')
                div_date = (cal_ev.get('dividendDate') or {}).get('fmt', '')
                if div_date and from_date <= div_date <= to_date:
                    earnings_lines.append(f'- CONFIRMED {div_date}: Dividend Payment Date')
    except Exception as ex:
        print(f'  [events yahoo calendar] {ex}')

    news_lines = []
    try:
        news_from = (today - timedelta(days=60)).strftime('%Y-%m-%d')
        url       = (f'{FINNHUB}/company-news?symbol={ticker}'
                     f'&from={news_from}&to={from_date}&token={FINNHUB_KEY}')
        articles  = HTTP.get(url, timeout=12).json()[:25]
        for a in articles:
            dt = datetime.utcfromtimestamp(a.get('datetime', 0)).strftime('%Y-%m-%d')
            news_lines.append(f'- [{dt}] {a.get("headline", "")}')
    except Exception as ex:
        print(f'  [events news] {ex}')

    system_prompt = (
        'You are a financial event extractor. '
        'Output ONLY a valid JSON array — no markdown, no code fences, no explanation. '
        'Each element has exactly two string keys: "date" (YYYY-MM-DD) and "event" (≤60 chars). '
        'If nothing is found output the empty array [].'
    )
    prompt = (
        f'TICKER: {ticker}\n'
        f'TODAY: {from_date}\n'
        f'WINDOW: next 90 days (until {to_date})\n\n'
        'CONFIRMED CALENDAR EVENTS:\n'
        + ('\n'.join(earnings_lines) if earnings_lines else '(none)') +
        '\n\nRECENT NEWS HEADLINES (last 60 days — use for inferring upcoming catalysts):\n'
        + ('\n'.join(news_lines) if news_lines else '(none)') +
        f'\n\nTASK: List every upcoming event specific to {ticker} in the next 90 days '
        'that could materially move its stock price. '
        'Always include confirmed earnings above. '
        'Also include any likely upcoming events you can infer from the news: '
        'FDA PDUFA/AdCom dates, clinical trial readouts, product launches, '
        'investor days, major conferences, regulatory decisions, lock-up expirations, '
        'index additions/removals. '
        'Exclude generic market or sector events unrelated to this company. '
        'Sort by date ascending. Output ONLY the JSON array.'
    )

    try:
        cr = HTTP.post(
            'https://api.anthropic.com/v1/messages',
            headers={
                'x-api-key':         ANTHROPIC_KEY,
                'anthropic-version': '2023-06-01',
                'content-type':      'application/json',
            },
            json={
                'model':      'claude-haiku-4-5-20251001',
                'max_tokens': 600,
                'temperature': 0,
                'system':     system_prompt,
                'messages':   [{'role': 'user', 'content': prompt}],
            },
            timeout=30,
        )
        if cr.status_code != 200:
            return _json_error(502, f'Claude API error {cr.status_code}: {cr.text[:200]}')
        raw = cr.json()['content'][0]['text'].strip()
        if raw.startswith('```'):
            raw = raw.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
        events = json.loads(raw)
        with _CACHE_LOCK:
            _EVENTS_CACHE[cache_key] = events
        return _json_ok({'events': events})
    except json.JSONDecodeError as ex:
        return _json_error(502, f'Claude returned invalid JSON: {ex}')
    except Exception as ex:
        return _json_error(502, str(ex))


# ── Strategy Analysis (Trade_Analysis.py port) ────────────────
# Statistical evaluator for a stream of LIVE / walk-forward closed trades from
# StockScope. The frontend POSTs the currently selected strategy folder's
# closed trades to /api/analyze; this module computes a full report — core
# stats, equity/risk metrics, edge-significance (PSR + DSR), drop-N robustness,
# Monte Carlo (IID, block, stationary, shuffle), stability/decay, per-ticker
# concentration, plus a SPY benchmark fetched via the existing candles API.
# The result is returned as JSON for the frontend to render, and a compact
# snapshot is appended to analysis_history.json so improvement-over-time can
# be tracked. If ANTHROPIC_KEY is set, a Claude-written summary (including
# the user's per-trade notes) is included.

EULER_GAMMA              = 0.5772156649015329
ANALYSIS_HISTORY_FILE    = os.path.join(os.path.dirname(__file__), 'analysis_history.json')
ANALYSIS_RUIN_THRESHOLD  = 0.50    # 50% drawdown = "ruin"
ANALYSIS_MC_ITERATIONS   = 3000
ANALYSIS_BLOCK_SIZE      = 5
ANALYSIS_DROP_N          = 5
ANALYSIS_BOOTSTRAP_N     = 5000
ANALYSIS_RF_ANNUAL_PCT   = 4.5
ANALYSIS_SEED            = 42


def _json_safe(obj):
    """Recursively replace NaN/Inf with None so the result serialises cleanly.
    Also coerces numpy scalars and ndarrays to native Python types."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [_json_safe(v) for v in obj.tolist()]
    if isinstance(obj, (np.floating,)):
        return _json_safe(float(obj))
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return obj


def _trades_to_account_returns(trades, cost_pct=0.0):
    """StockScope closed trades → per-trade ACCOUNT-LEVEL decimal returns.
    A trade's contribution = ((close-entry)/entry) * portfolioPct / 10000."""
    out = []
    for t in trades:
        cp, ep, pp = t.get('closedPrice'), t.get('entry'), t.get('portfolioPct')
        if cp is None or ep is None or pp is None or ep <= 0:
            continue
        trade_pnl_pct = ((cp - ep) / ep) * 100.0
        account_pct   = (trade_pnl_pct * pp) / 100.0
        out.append(account_pct / 100.0 - cost_pct / 100.0)
    return np.array(out, dtype=float)


def _detect_cadence(trades):
    """Trades-per-year inferred from the savedAt timestamp range."""
    dates = []
    for t in trades:
        sa = t.get('savedAt')
        if not sa:
            continue
        try:
            dates.append(datetime.fromisoformat(sa.replace('Z', '+00:00')))
        except Exception:
            pass
    if len(dates) < 2:
        return 52.0
    dates.sort()
    span_days = (dates[-1] - dates[0]).total_seconds() / 86400.0
    if span_days <= 0:
        return 52.0
    return len(dates) / (span_days / 365.25)


# ── primitive metric helpers ──────────────────────────────────
def _equity_curve(returns, start=100.0):
    return start * np.concatenate([[1.0], np.cumprod(1.0 + returns)])

def _max_drawdown(equity):
    peak = np.maximum.accumulate(equity)
    return float(((equity - peak) / peak).min())

def _ulcer_index(equity):
    peak = np.maximum.accumulate(equity)
    dd   = (equity - peak) / peak * 100.0
    return float(np.sqrt(np.mean(dd ** 2)))

def _metric_intervals(values, levels=(0.90, 0.95, 0.99)):
    values = np.asarray(values)
    if values.size == 0:
        return None
    out = {}
    for c in levels:
        a = 1 - c
        out[f'{c}'] = [float(np.percentile(values, a / 2 * 100)),
                        float(np.percentile(values, (1 - a / 2) * 100))]
    return out

def _per_trade_rf(rf_annual_pct, trades_per_year):
    return (1 + rf_annual_pct / 100.0) ** (1.0 / trades_per_year) - 1.0

def _sharpe_simple(returns):
    if len(returns) < 2:
        return 0.0
    s = float(returns.std(ddof=1))
    return float(returns.mean() / s) if s > 0 else 0.0


# ── core stat blocks ──────────────────────────────────────────
def _core_stats(returns):
    n      = len(returns)
    wins   = returns[returns > 0]
    losses = returns[returns < 0]
    avg_w  = float(wins.mean())   if wins.size   else 0.0
    avg_l  = float(losses.mean()) if losses.size else 0.0
    gw     = float(wins.sum())
    gl     = float(-losses.sum())
    payoff = (avg_w / abs(avg_l)) if avg_l != 0 else float('inf')
    pf     = (gw / gl)            if gl > 0    else float('inf')
    exp_   = float(returns.mean()) if n else 0.0
    std    = float(returns.std(ddof=1)) if n > 1 else 0.0
    sqn    = float(np.sqrt(n) * exp_ / std) if std > 0 else None
    return {
        'n': n,
        'win_rate':      wins.size / n if n else 0.0,
        'avg_win':       avg_w,
        'avg_loss':      avg_l,
        'payoff':        payoff,
        'profit_factor': pf,
        'expectancy':    exp_,
        'std':           std,
        'sqn':           sqn,
    }

def _equity_metrics(returns, rf_annual, trades_per_year):
    eq           = _equity_curve(returns, 100.0)
    n            = len(returns)
    years        = n / trades_per_year if trades_per_year > 0 else 0.0
    total_return = float(eq[-1] / eq[0] - 1.0)
    cagr         = float((eq[-1] / eq[0]) ** (1.0 / years) - 1.0) if years > 0 else None
    mdd          = _max_drawdown(eq)
    calmar       = (cagr / abs(mdd)) if (mdd < 0 and cagr is not None) else None
    rf           = _per_trade_rf(rf_annual, trades_per_year)
    std          = float(returns.std(ddof=1)) if n > 1 else 0.0
    excess       = returns - rf
    sharpe_pt    = float(excess.mean() / std) if std > 0 else None
    downside     = returns[returns < rf] - rf
    dd_dev       = float(np.sqrt(np.mean(downside ** 2))) if downside.size else None
    sortino_pt   = (float(excess.mean() / dd_dev) if dd_dev and dd_dev > 0 else None)
    scale        = math.sqrt(trades_per_year) if trades_per_year > 0 else 1.0
    return {
        'final_equity': float(eq[-1]),
        'total_return': total_return,
        'cagr':         cagr,
        'max_drawdown': mdd,
        'calmar':       calmar,
        'ulcer_index':  _ulcer_index(eq),
        'ann_return':   float((1 + returns.mean()) ** trades_per_year - 1) if n else 0.0,
        'ann_vol':      float(std * scale),
        'sharpe_pt':    sharpe_pt,
        'sharpe_ann':   float(sharpe_pt * scale) if sharpe_pt is not None else None,
        'sortino_pt':   sortino_pt,
        'sortino_ann':  float(sortino_pt * scale) if sortino_pt is not None else None,
        'equity':       eq.tolist(),
    }

def _significance(returns, n_boot=ANALYSIS_BOOTSTRAP_N):
    n = len(returns)
    if n < 2:
        return {'t_stat': None, 'p_one_sided_t': None,
                'boot_mean_ci': None, 'boot_p_le_zero': None}
    t_stat, p_two = scipy_stats.ttest_1samp(returns, 0.0)
    p_one = p_two / 2 if t_stat > 0 else 1 - p_two / 2
    boot_means = np.array([
        np.random.choice(returns, size=n, replace=True).mean()
        for _ in range(n_boot)
    ])
    return {
        't_stat':         float(t_stat),
        'p_one_sided_t':  float(p_one),
        'boot_mean_ci':   _metric_intervals(boot_means),
        'boot_p_le_zero': float(np.mean(boot_means <= 0.0)),
    }

def _psr(returns, sr_ref=0.0):
    """Probabilistic Sharpe Ratio — P(true SR > sr_ref) adjusted for skew/kurt."""
    n = len(returns)
    if n < 2:
        return None, 0.0
    sr = _sharpe_simple(returns)
    g3 = float(scipy_stats.skew(returns))
    g4 = float(scipy_stats.kurtosis(returns, fisher=False))
    denom = math.sqrt(max(1e-12, 1 - g3 * sr + ((g4 - 1) / 4.0) * sr ** 2))
    if denom == 0:
        return None, sr
    z = (sr - sr_ref) * math.sqrt(n - 1) / denom
    return float(scipy_stats.norm.cdf(z)), sr

def _dsr(returns, num_trials):
    """Deflated Sharpe — PSR benchmarked vs expected MAX SR under N trials."""
    n = len(returns)
    if n < 2:
        return None, 0.0
    sr = _sharpe_simple(returns)
    g3 = float(scipy_stats.skew(returns))
    g4 = float(scipy_stats.kurtosis(returns, fisher=False))
    var_sr = (1 - g3 * sr + ((g4 - 1) / 4.0) * sr ** 2) / (n - 1)
    if num_trials <= 1:
        sr0 = 0.0
    else:
        z1 = float(scipy_stats.norm.ppf(1 - 1.0 / num_trials))
        z2 = float(scipy_stats.norm.ppf(1 - 1.0 / (num_trials * math.e)))
        sr0 = math.sqrt(max(var_sr, 0.0)) * ((1 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    dsr_val, _ = _psr(returns, sr_ref=sr0)
    return dsr_val, float(sr0)

def _drop_n(returns, max_drop):
    s = np.sort(returns)
    rows = []
    for k in range(0, max_drop + 1):
        db = s[:len(s) - k] if k else s
        dw = s[k:]          if k else s
        rows.append({
            'k': k,
            'mean_drop_best':   float(db.mean()) if db.size else None,
            'sharpe_drop_best': _sharpe_simple(db) if db.size else None,
            'mean_drop_worst':  float(dw.mean()) if dw.size else None,
            'sharpe_drop_worst':_sharpe_simple(dw) if dw.size else None,
        })
    return rows

def _resample_returns(returns, horizon, method, block_size):
    n = len(returns)
    if method == 'iid':
        return np.random.choice(returns, size=horizon, replace=True)
    if method == 'shuffle':
        return np.random.permutation(returns)[:horizon] if horizon <= n \
            else np.random.permutation(returns)
    if method == 'block':
        out = []
        while len(out) < horizon:
            start = np.random.randint(0, n)
            idx   = (start + np.arange(block_size)) % n
            out.extend(returns[idx])
        return np.array(out[:horizon])
    if method == 'stationary':
        p = 1.0 / block_size
        out = []
        while len(out) < horizon:
            start  = np.random.randint(0, n)
            length = np.random.geometric(p)
            idx    = (start + np.arange(length)) % n
            out.extend(returns[idx])
        return np.array(out[:horizon])
    raise ValueError(method)

def _monte_carlo(returns, method, iterations, horizon, block_size, ruin_threshold):
    finals     = np.empty(iterations)
    mdds       = np.empty(iterations)
    ruin_dd    = np.zeros(iterations, dtype=bool)
    ruin_cap   = np.zeros(iterations, dtype=bool)
    ruin_level = 100.0 * (1 - ruin_threshold)
    for i in range(iterations):
        r        = _resample_returns(returns, horizon, method, block_size)
        eq       = _equity_curve(r, 100.0)
        finals[i]= eq[-1]
        mdds[i]  = _max_drawdown(eq)
        ruin_dd[i]  = mdds[i] <= -ruin_threshold
        ruin_cap[i] = eq.min() <= ruin_level
    return {
        'final_ci':         _metric_intervals(finals),
        'max_dd_ci':        _metric_intervals(mdds),
        'p_ruin_drawdown':  float(ruin_dd.mean()),
        'p_ruin_capital':   float(ruin_cap.mean()),
    }

def _stability(returns):
    n = len(returns)
    def seg(arr):
        return {'mean':   float(arr.mean()) if arr.size else 0.0,
                'sharpe': _sharpe_simple(arr),
                'n':      int(len(arr))}
    halves = np.array_split(returns, 2) if n >= 2 else [returns]
    thirds = np.array_split(returns, 3) if n >= 3 else [returns]
    if n >= 2:
        lr = scipy_stats.linregress(np.arange(n), returns)
        slope, pv = float(lr.slope), float(lr.pvalue)
    else:
        slope, pv = None, None
    return {
        'halves':      [seg(h) for h in halves],
        'thirds':      [seg(t) for t in thirds],
        'trend_slope': slope,
        'trend_p':     pv,
    }

def _concentration(trades):
    by_ticker = {}
    for t in trades:
        cp, ep, pp = t.get('closedPrice'), t.get('entry'), t.get('portfolioPct')
        if cp is None or ep is None or pp is None or ep <= 0:
            continue
        trade_pnl = ((cp - ep) / ep) * 100.0
        acct      = (trade_pnl * pp) / 100.0
        by_ticker[t['ticker']] = by_ticker.get(t['ticker'], 0.0) + acct
    if not by_ticker:
        return {'by_ticker': {}, 'top_ticker': None, 'top_ticker_share': None}
    sorted_items = sorted(by_ticker.items(), key=lambda kv: abs(kv[1]), reverse=True)
    total_abs    = sum(abs(v) for v in by_ticker.values()) or 1.0
    return {
        'by_ticker':        {k: float(v) for k, v in by_ticker.items()},
        'top_ticker':       sorted_items[0][0],
        'top_ticker_share': float(abs(sorted_items[0][1]) / total_abs),
    }


# ── Benchmark (uses existing Yahoo candles plumbing) ──────────
def _benchmark_metrics(ticker, start_iso, end_iso):
    """Buy-and-hold metrics for `ticker` over the trade date range."""
    if not ticker or not start_iso or not end_iso:
        return None
    try:
        start_dt = datetime.fromisoformat(start_iso.replace('Z', '+00:00'))
        end_dt   = datetime.fromisoformat(end_iso.replace('Z', '+00:00'))
    except Exception:
        return None

    days_span = max((end_dt - start_dt).days, 1)
    # Need to fetch enough lookback so the window is fully covered (API ends "now").
    days_to_now = max((datetime.utcnow().replace(tzinfo=start_dt.tzinfo) - start_dt).days, 1)
    need = days_to_now + 5
    rng  = ('1mo' if need <= 30 else '3mo' if need <= 90 else '6mo' if need <= 183
            else '1y' if need <= 365 else '2y' if need <= 730 else '5y')
    range_days = {'1mo': 30, '3mo': 90, '6mo': 183, '1y': 365, '2y': 730, '5y': 1825}
    delta = range_days[rng]
    now   = datetime.utcnow()
    p1, p2 = int((now - timedelta(days=delta)).timestamp()), int(now.timestamp())

    try:
        url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}'
               f'?interval=1d&period1={p1}&period2={p2}')
        r   = HTTP.get(url, timeout=12)
        res = ((r.json().get('chart') or {}).get('result') or [])
        if not res:
            return None
        ts     = res[0].get('timestamp', []) or []
        closes = ((res[0].get('indicators') or {}).get('quote', [{}])[0].get('close')) or []
        s_ts, e_ts = start_dt.timestamp(), end_dt.timestamp()
        pairs = [(t, c) for t, c in zip(ts, closes) if c is not None and s_ts <= t <= e_ts]
        if len(pairs) < 2:
            return None
        closes_arr = np.array([c for _, c in pairs])
        daily      = np.diff(closes_arr) / closes_arr[:-1]
        peak       = np.maximum.accumulate(closes_arr)
        years      = days_span / 365.25
        return {
            'ticker':       ticker,
            'total_return': float(closes_arr[-1] / closes_arr[0] - 1.0),
            'cagr':         float((closes_arr[-1] / closes_arr[0]) ** (1.0 / years) - 1.0)
                            if years > 0 else None,
            'max_drawdown': float(((closes_arr - peak) / peak).min()),
            'sharpe_ann':   (float(daily.mean() / daily.std(ddof=1) * math.sqrt(252))
                             if daily.std(ddof=1) > 0 else None),
        }
    except Exception:
        return None


# ── Heuristic verdict (deterministic over metrics) ────────────
def _heuristic(metrics, num_trials):
    cs   = metrics['core']
    em   = metrics['equity']
    sig  = metrics['significance']
    psr  = metrics['psr']
    dsr  = metrics['dsr']
    sr0  = metrics['sr0']
    sr   = metrics['sr']
    drops= metrics['drops']
    stab = metrics['stability']
    mc   = metrics['monte_carlo']
    conc = metrics['concentration']
    bench= metrics.get('benchmark')
    n    = cs['n']

    findings, fails = [], 0
    def add(mark, text):
        findings.append({'mark': mark, 'text': text})

    pct = lambda x: f"{x*100:.2f}%" if x is not None and math.isfinite(x) else 'n/a'
    fnum= lambda x, d=3: f"{x:.{d}f}" if x is not None and math.isfinite(x) else 'n/a'

    # 1. Edge sign
    if cs['expectancy'] > 0:
        add('OK', f"Positive expectancy: {pct(cs['expectancy'])} per trade "
                  f"(profit factor {fnum(cs['profit_factor'], 2)}).")
    else:
        fails += 1
        add('BAD', f"Negative/zero expectancy ({pct(cs['expectancy'])}) — no edge.")

    # 2. Statistical significance
    p, bp = sig.get('p_one_sided_t'), sig.get('boot_p_le_zero')
    if p is not None and p < 0.05 and psr is not None and psr > 0.95:
        add('OK', f"Edge is statistically significant (one-sided p={fnum(p, 4)}, "
                  f"bootstrap P(mean≤0)={fnum(bp, 4)}, PSR={fnum(psr)}).")
    elif (p is not None and p < 0.10) or (psr is not None and psr > 0.90):
        fails += 1
        add('WARN', f"Edge is borderline, not proven (one-sided p={fnum(p, 4)}, "
                    f"PSR={fnum(psr)}). Needs >95% confidence.")
    else:
        fails += 1
        add('BAD', f"Edge indistinguishable from noise (one-sided p={fnum(p, 4)}, "
                   f"PSR={fnum(psr)}).")

    # 3. DSR / multi-testing
    if num_trials <= 1:
        add('WARN', "Deflated Sharpe NOT adjusted (NUM_TRIALS=1). If you tried "
                    "multiple variants, set numTrials — the real DSR will be lower.")
    elif dsr is not None and dsr > 0.95:
        add('OK', f"Survives data-mining adjustment (DSR={fnum(dsr)} vs "
                  f"expected-max SR0={fnum(sr0)}).")
    else:
        fails += 1
        add('BAD', f"Fails data-mining adjustment (DSR={fnum(dsr)} over "
                   f"{num_trials} trials) — likely selection bias.")

    # 4. CI of mean spans zero?
    ci = sig.get('boot_mean_ci')
    if ci is not None and '0.95' in ci:
        lo95 = ci['0.95'][0]
        if lo95 <= 0:
            add('WARN', f"95% CI for true mean trade return includes ≤0 "
                        f"(low end {pct(lo95)}) — flat/losing cannot be ruled out.")
        else:
            add('OK', f"95% CI for mean trade return stays positive "
                      f"(low end {pct(lo95)}).")

    # 5. Drop-best fragility
    k_break = next((r['k'] for r in drops
                    if r['k'] > 0 and (r['mean_drop_best'] is None
                                       or r['mean_drop_best'] <= 0
                                       or (r['sharpe_drop_best'] or 0) <= 0)), None)
    frag_limit = max(1, round(0.15 * n))
    if k_break is None:
        add('OK', f"Robust: edge survives removing the best {ANALYSIS_DROP_N} trades.")
    elif k_break <= frag_limit:
        fails += 1
        add('BAD', f"Fragile: edge collapses after dropping only {k_break} of {n} "
                   "best trades — depends on a few outliers.")
    else:
        add('WARN', f"Moderately outlier-dependent: edge breaks after dropping "
                    f"{k_break} best trades.")

    # 6. Stability / decay
    h        = stab['halves']
    m1, m2   = h[0]['mean'], h[-1]['mean'] if len(h) > 1 else (h[0]['mean'], h[0]['mean'])
    decay    = (stab['trend_slope'] is not None and stab['trend_p'] is not None
                and stab['trend_slope'] < 0 and stab['trend_p'] < 0.05)
    if decay:
        fails += 1
        add('BAD', f"Statistically significant edge decay "
                   f"(trend slope p={fnum(stab['trend_p'], 3)}).")
    elif (m1 > 0 > m2) or (m1 != 0 and abs(m1 - m2) > abs(m1)):
        add('WARN', f"Performance is front-loaded (1st half {pct(m1)} vs 2nd "
                    f"half {pct(m2)}) — possible regime dependence.")
    else:
        add('OK', f"Performance stable across halves ({pct(m1)} vs {pct(m2)}).")

    # 7. Risk of ruin
    pr = mc.get('block', {}).get('p_ruin_drawdown')
    if pr is None:
        add('WARN', "Risk-of-ruin not computed.")
    elif pr < 0.05:
        add('OK', f"Low ruin risk: P(≥ -{int(ANALYSIS_RUIN_THRESHOLD*100)}% drawdown) "
                  f"= {pct(pr)} (block bootstrap).")
    elif pr < 0.15:
        add('WARN', f"Moderate ruin risk: P(≥ -{int(ANALYSIS_RUIN_THRESHOLD*100)}% "
                    f"drawdown) = {pct(pr)} (block bootstrap).")
    else:
        fails += 1
        add('BAD', f"High ruin risk: P(≥ -{int(ANALYSIS_RUIN_THRESHOLD*100)}% drawdown) "
                   f"= {pct(pr)} (block bootstrap).")

    # 8. Sample size
    if sr and sr > 0:
        n_req = int(math.ceil(((1.645 + 0.842) / sr) ** 2))
        if n >= n_req:
            add('OK', f"Sample size adequate: {n} trades vs ~{n_req} needed for "
                      "80% power at the observed effect.")
        else:
            fails += 1
            add('BAD', f"Underpowered: {n} trades; need ~{n_req} for 80% power. "
                       "Tests cannot be definitive yet.")
    else:
        add('WARN', "Per-trade Sharpe ≤ 0 — power analysis not meaningful.")

    # 9. Concentration
    ts = conc.get('top_ticker_share')
    if ts is not None and conc.get('top_ticker'):
        tt = conc['top_ticker']
        if ts > 0.5:
            fails += 1
            add('BAD', f"High concentration: {tt} alone is {ts*100:.0f}% of total "
                       "|P&L| — strategy depends on one ticker.")
        elif ts > 0.35:
            add('WARN', f"Notable concentration: {tt} is {ts*100:.0f}% of total |P&L|.")
        else:
            add('OK', f"Diversified: largest contributor ({tt}) is {ts*100:.0f}% "
                      "of total |P&L|.")

    # 10. Benchmark comparison
    if bench is not None and bench.get('sharpe_ann') is not None:
        beat = em['sharpe_ann'] is not None and em['sharpe_ann'] > bench['sharpe_ann']
        mark = 'OK' if beat else 'WARN'
        add(mark, f"Risk-adjusted vs {bench['ticker']}: strategy Sharpe(ann) "
                  f"{fnum(em['sharpe_ann'], 2)} vs benchmark "
                  f"{fnum(bench['sharpe_ann'], 2)}.")
    else:
        add('WARN', "No benchmark comparison available.")

    if   fails == 0: verdict = 'LIKELY WINNING'
    elif fails <= 2: verdict = 'PROMISING BUT UNPROVEN'
    elif fails <= 4: verdict = 'INSUFFICIENT EVIDENCE'
    else:            verdict = 'LIKELY NOT VIABLE'

    return {'findings': findings, 'fails': fails, 'verdict': verdict}


# ── AI summary via Claude (uses HTTP, not the SDK) ────────────
def _build_metrics_brief(m, trades):
    cs, em, sig = m['core'], m['equity'], m['significance']
    psr, dsr, sr, sr0 = m['psr'], m['dsr'], m['sr'], m['sr0']
    drops, stab, mc, conc, bench = m['drops'], m['stability'], m['monte_carlo'], m['concentration'], m.get('benchmark')
    n = cs['n']

    def pct(x):  return f"{x*100:.2f}%" if x is not None and math.isfinite(x) else 'n/a'
    def fnum(x, d=4):
        if x is None or not math.isfinite(x): return 'n/a'
        return f"{x:.{d}f}"

    L = []
    L.append(f"Trades: {n} | Cadence: {m['cadence']:.1f}/yr | "
             f"Risk-free: {m['rf_annual']:.2f}% | NUM_TRIALS: {m['num_trials']}")
    L.append(f"Win rate {pct(cs['win_rate'])}; avg win {pct(cs['avg_win'])}, "
             f"avg loss {pct(cs['avg_loss'])}; payoff {fnum(cs['payoff'])}; "
             f"profit factor {fnum(cs['profit_factor'])}; "
             f"expectancy/trade {pct(cs['expectancy'])}; "
             f"std/trade {pct(cs['std'])}; SQN {fnum(cs['sqn'])}")
    L.append(f"Final equity {fnum(em['final_equity'], 2)} (from 100); "
             f"total return {pct(em['total_return'])}; CAGR {pct(em['cagr'])}; "
             f"max DD {pct(em['max_drawdown'])}; Calmar {fnum(em['calmar'])}; "
             f"Ulcer {fnum(em['ulcer_index'])}; "
             f"Sharpe ann/pt {fnum(em['sharpe_ann'])}/{fnum(em['sharpe_pt'])}; "
             f"Sortino ann/pt {fnum(em['sortino_ann'])}/{fnum(em['sortino_pt'])}")
    L.append(f"Significance: t={fnum(sig.get('t_stat'))}, one-sided p="
             f"{fnum(sig.get('p_one_sided_t'), 5)}, bootstrap P(mean≤0)="
             f"{fnum(sig.get('boot_p_le_zero'), 5)}; per-trade SR {fnum(sr)}; "
             f"PSR={fnum(psr, 4)}; DSR={fnum(dsr, 4)} "
             f"(expected-max SR0={fnum(sr0)} over {m['num_trials']} trials)")
    if sig.get('boot_mean_ci') and '0.95' in sig['boot_mean_ci']:
        lo, hi = sig['boot_mean_ci']['0.95']
        L.append(f"95% bootstrap CI for mean trade return: [{pct(lo)}, {pct(hi)}]")
    L.append("Drop-best/worst N robustness:")
    for r in drops:
        L.append(f"  k={r['k']}: drop-best mean {pct(r['mean_drop_best'])} "
                 f"SR {fnum(r['sharpe_drop_best'])} | drop-worst mean "
                 f"{pct(r['mean_drop_worst'])} SR {fnum(r['sharpe_drop_worst'])}")
    L.append("Stability halves: " + " ; ".join(
        f"mean {pct(h['mean'])} SR {fnum(h['sharpe'])} (n={h['n']})"
        for h in stab['halves']))
    L.append("Stability thirds: " + " ; ".join(
        f"mean {pct(t['mean'])} SR {fnum(t['sharpe'])} (n={t['n']})"
        for t in stab['thirds']))
    L.append(f"Return-vs-time slope {fnum(stab.get('trend_slope'), 6)} "
             f"(p={fnum(stab.get('trend_p'), 4)})")
    for method in ('iid', 'block', 'stationary', 'shuffle'):
        d = mc[method]
        fc = (d['final_ci'] or {}).get('0.95', [None, None])
        dc = (d['max_dd_ci'] or {}).get('0.95', [None, None])
        L.append(f"MC {method}: final 95% CI [{fnum(fc[0], 2)}, {fnum(fc[1], 2)}]; "
                 f"maxDD 95% CI [{pct(dc[0])}, {pct(dc[1])}]; "
                 f"P(DD≤-{int(ANALYSIS_RUIN_THRESHOLD*100)}%)="
                 f"{pct(d['p_ruin_drawdown'])}; "
                 f"P(cap≤-{int(ANALYSIS_RUIN_THRESHOLD*100)}%)="
                 f"{pct(d['p_ruin_capital'])}")
    if conc.get('top_ticker'):
        by_t = ', '.join(f'{k}: {v:+.2f}%' for k, v in
                         sorted(conc['by_ticker'].items(),
                                key=lambda kv: -abs(kv[1]))[:10])
        L.append(f"Concentration: top {conc['top_ticker']} = "
                 f"{conc['top_ticker_share']*100:.0f}% of |P&L|. By ticker: {by_t}")
    if bench:
        L.append(f"Benchmark ({bench['ticker']}): CAGR {pct(bench['cagr'])}, "
                 f"Sharpe(ann) {fnum(bench['sharpe_ann'])}, "
                 f"MaxDD {pct(bench['max_drawdown'])}")
    else:
        L.append("Benchmark: not available.")

    # User-written notes — high-signal context for Claude
    notes = []
    for t in trades:
        nt = (t.get('notes') or '').strip()
        if not nt:
            continue
        date = (t.get('savedAt') or '')[:10]
        notes.append(f"  - {t.get('ticker','?')} ({date}): {nt[:240]}")
    if notes:
        L.append("\nUser-written trade notes (look for behavioural patterns — "
                 "e.g., FOMO, holding losers, breaking own rules):")
        L.extend(notes[:25])

    return "\n".join(L)


def _ai_analysis_summary(metrics, trades):
    if not ANTHROPIC_KEY:
        return None

    system = (
        "You are a senior quantitative trading analyst reviewing the output of "
        "a Monte Carlo / statistical backtest analyzer. You are given metrics "
        "for a strategy evaluated on its per-trade ACCOUNT-LEVEL percentage "
        "returns (position sizing already baked in). The data is LIVE / "
        "walk-forward (no in-sample bias).\n\n"
        "Write a concise, decision-oriented assessment for the trader. Requirements:\n"
        "- Plain ASCII text. No markdown headers, no tables, no emoji.\n"
        "- Start with the single most important takeaway in one sentence.\n"
        "- Then 5-9 short bullet lines (prefix each with '- ') covering: edge "
        "size & significance, data-mining caveat, outlier/robustness "
        "dependence, ticker concentration, time stability/decay, risk of ruin, "
        "sample-size adequacy, and benchmark context. If user notes are "
        "provided, weave in any behavioural pattern you can spot.\n"
        "- End with 'VERDICT: ' followed by one of LIKELY WINNING / PROMISING "
        "BUT UNPROVEN / INSUFFICIENT EVIDENCE / LIKELY NOT VIABLE, plus a "
        "one-clause justification.\n"
        "- Quantify with the numbers provided. Keep under ~320 words. "
        "Honest about uncertainty. This is analysis, not financial advice."
    )

    brief = _build_metrics_brief(metrics, trades)
    try:
        cr = HTTP.post(
            'https://api.anthropic.com/v1/messages',
            headers={
                'x-api-key':         ANTHROPIC_KEY,
                'anthropic-version': '2023-06-01',
                'content-type':      'application/json',
            },
            json={
                'model':      'claude-haiku-4-5-20251001',
                'max_tokens': 1200,
                'system':     system,
                'messages':   [{'role': 'user',
                                'content': f'Strategy metrics:\n\n{brief}'}],
            },
            timeout=45,
        )
        if cr.status_code != 200:
            return f"(AI summary unavailable: API error {cr.status_code})"
        return cr.json()['content'][0]['text'].strip()
    except Exception as e:
        return f"(AI summary unavailable: {e.__class__.__name__})"


def _save_snapshot(folder_name, metrics):
    """Append a compact snapshot of this run to analysis_history.json."""
    try:
        existing = []
        if os.path.exists(ANALYSIS_HISTORY_FILE):
            with open(ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
                existing = json.load(f)
        snap = {
            'timestamp':    datetime.utcnow().isoformat() + 'Z',
            'folderName':   folder_name,
            'n':            metrics['core']['n'],
            'expectancy':   metrics['core']['expectancy'],
            'win_rate':     metrics['core']['win_rate'],
            'profit_factor':metrics['core']['profit_factor'],
            'sharpe_ann':   metrics['equity']['sharpe_ann'],
            'cagr':         metrics['equity']['cagr'],
            'max_drawdown': metrics['equity']['max_drawdown'],
            'psr':          metrics.get('psr'),
            'dsr':          metrics.get('dsr'),
            'p_ruin_block': metrics['monte_carlo'].get('block', {}).get('p_ruin_drawdown'),
            'verdict':      metrics.get('verdict', ''),
        }
        existing.append(_json_safe(snap))
        with open(ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
            json.dump(existing, f, indent=2)
    except Exception as e:
        print(f"  [snapshot save] {e}")


# ── Analysis endpoints ────────────────────────────────────────
@app.route('/api/analyze', methods=['POST'])
@requires_auth
def api_analyze():
    body = request.get_json(silent=True) or {}
    raw_trades = body.get('trades') or []
    folder_name = (body.get('folderName') or 'All Trades').strip()
    benchmark_ticker = (body.get('benchmark') or 'SPY').strip().upper()
    num_trials = max(1, int(body.get('numTrials') or 1))

    # Keep only fully-closed trades with the fields needed for account-level math.
    closed = [t for t in raw_trades
              if t.get('closedAt') and t.get('closedPrice') is not None
              and t.get('entry') is not None and t.get('portfolioPct') is not None]
    if len(closed) < 3:
        return _json_error(400,
            f'Need at least 3 closed trades with entry/closedPrice/portfolioPct; '
            f'got {len(closed)}.')

    returns = _trades_to_account_returns(closed)
    if returns.size < 3:
        return _json_error(400, 'Not enough valid trades after filtering.')

    np.random.seed(ANALYSIS_SEED)
    cadence = _detect_cadence(closed)

    core   = _core_stats(returns)
    equity = _equity_metrics(returns, ANALYSIS_RF_ANNUAL_PCT, cadence)
    sig    = _significance(returns)
    psr, sr   = _psr(returns)
    dsr, sr0  = _dsr(returns, num_trials)
    drops  = _drop_n(returns, ANALYSIS_DROP_N)
    stab   = _stability(returns)

    horizon = len(returns)
    mc = {m: _monte_carlo(returns, m, ANALYSIS_MC_ITERATIONS, horizon,
                          ANALYSIS_BLOCK_SIZE, ANALYSIS_RUIN_THRESHOLD)
          for m in ('iid', 'block', 'stationary', 'shuffle')}

    conc = _concentration(closed)

    saved_dates  = sorted([t['savedAt']  for t in closed if t.get('savedAt')])
    closed_dates = sorted([t['closedAt'] for t in closed if t.get('closedAt')])
    date_range   = {'first_trade': saved_dates[0] if saved_dates else None,
                    'last_close':  closed_dates[-1] if closed_dates else None}

    benchmark = _benchmark_metrics(benchmark_ticker,
                                   date_range['first_trade'],
                                   date_range['last_close']) if benchmark_ticker else None

    metrics = {
        'core':          core,
        'equity':        equity,
        'significance':  sig,
        'psr':           psr,
        'dsr':           dsr,
        'sr':            sr,
        'sr0':           sr0,
        'num_trials':    num_trials,
        'drops':         drops,
        'stability':     stab,
        'monte_carlo':   mc,
        'concentration': conc,
        'cadence':       cadence,
        'rf_annual':     ANALYSIS_RF_ANNUAL_PCT,
        'date_range':    date_range,
        'benchmark':     benchmark,
        'folder_name':   folder_name,
    }

    heuristic = _heuristic(metrics, num_trials)
    metrics['heuristic'] = heuristic
    metrics['verdict']   = heuristic['verdict']

    metrics['ai_summary'] = _ai_analysis_summary(metrics, closed)

    _save_snapshot(folder_name, metrics)

    return _json_ok(_json_safe(metrics))


@app.route('/api/analyze-history')
@requires_auth
def api_analyze_history():
    """Return all saved analysis snapshots (newest first)."""
    try:
        if not os.path.exists(ANALYSIS_HISTORY_FILE):
            return _json_ok([])
        with open(ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        # newest first
        data = sorted(data, key=lambda s: s.get('timestamp', ''), reverse=True)
        return _json_ok(data)
    except Exception as e:
        return _json_error(500, str(e))


@app.route('/api/analyze-history/delete', methods=['POST'])
@requires_auth
def api_analyze_history_delete():
    """Remove a snapshot by `timestamp`, or wipe the whole file with `{all: true}`."""
    body = request.get_json(silent=True) or {}
    try:
        if body.get('all'):
            with open(ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
                json.dump([], f)
            return _json_ok({'removed': 'all'})

        ts = body.get('timestamp')
        if not ts:
            return _json_error(400, 'Provide `timestamp` (or {"all": true}).')
        if not os.path.exists(ANALYSIS_HISTORY_FILE):
            return _json_ok({'removed': 0})
        with open(ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        before = len(data)
        data   = [s for s in data if s.get('timestamp') != ts]
        with open(ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
        return _json_ok({'removed': before - len(data)})
    except Exception as e:
        return _json_error(500, str(e))


# ── Run ───────────────────────────────────────────────────────
if __name__ == '__main__':
    print(f'\n  StockScope  →  http://localhost:{PORT}\n')
    app.run(host='0.0.0.0', port=PORT, debug=False)
