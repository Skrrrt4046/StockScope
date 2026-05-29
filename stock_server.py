"""
StockScope — Flask server
  Local:    python stock_server.py
  Production: gunicorn stock_server:app
"""
from flask import Flask, request, redirect, make_response, Response, send_file, session
from functools import wraps
from datetime import datetime, timedelta
import concurrent.futures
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


ANALYSIS_HISTORY_CAP_PER_FOLDER = 10

# Request IDs the client has flagged as cancelled (user clicked Back during
# analysis). Checked in _save_snapshot so a snapshot from an abandoned run
# never lands in history. Cleared opportunistically to stay bounded.
_CANCELLED_REQUESTS = set()
_CANCEL_LOCK = threading.Lock()


def _save_snapshot(folder_name, metrics, request_id=None):
    """Save the FULL analysis to analysis_history.json (so the History view can
    re-display any past run in full). Older entries beyond the 10-most-recent
    per strategy folder are pruned to keep the file from growing without bound."""
    # If the user already clicked Back, drop this snapshot on the floor.
    if request_id:
        with _CANCEL_LOCK:
            if request_id in _CANCELLED_REQUESTS:
                _CANCELLED_REQUESTS.discard(request_id)
                return

    try:
        existing = []
        if os.path.exists(ANALYSIS_HISTORY_FILE):
            with open(ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
                existing = json.load(f)

        snap = {
            'timestamp':  datetime.utcnow().isoformat() + 'Z',
            'folderName': folder_name,
            'requestId':  request_id,
            **_json_safe(metrics),
        }
        existing.append(snap)

        # Prune per-folder, keeping the most recent N.
        by_folder = {}
        for s in existing:
            by_folder.setdefault(s.get('folderName', ''), []).append(s)
        kept = []
        for snaps in by_folder.values():
            snaps.sort(key=lambda s: s.get('timestamp', ''), reverse=True)
            kept.extend(snaps[:ANALYSIS_HISTORY_CAP_PER_FOLDER])
        kept.sort(key=lambda s: s.get('timestamp', ''), reverse=True)

        with open(ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
            json.dump(kept, f, indent=2)
    except Exception as e:
        print(f"  [snapshot save] {e}")


def _compact_snapshot(s):
    """Project a full saved analysis down to the fields the History list shows."""
    core     = s.get('core')         or {}
    equity   = s.get('equity')       or {}
    mc_block = (s.get('monte_carlo') or {}).get('block', {}) or {}
    return {
        'timestamp':    s.get('timestamp'),
        'folderName':   s.get('folderName'),
        'n':            core.get('n'),
        'expectancy':   core.get('expectancy'),
        'win_rate':     core.get('win_rate'),
        'profit_factor':core.get('profit_factor'),
        'sharpe_ann':   equity.get('sharpe_ann'),
        'cagr':         equity.get('cagr'),
        'max_drawdown': equity.get('max_drawdown'),
        'psr':          s.get('psr'),
        'dsr':          s.get('dsr'),
        'p_ruin_block': mc_block.get('p_ruin_drawdown'),
        'verdict':      s.get('verdict', ''),
    }


# ── Analysis endpoints ────────────────────────────────────────
@app.route('/api/analyze', methods=['POST'])
@requires_auth
def api_analyze():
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

    _save_snapshot(folder_name, metrics, request_id=request_id)

    return _json_ok(_json_safe(metrics))


@app.route('/api/analyze-history')
@requires_auth
def api_analyze_history():
    """Compact snapshot list for the History view (newest first)."""
    try:
        if not os.path.exists(ANALYSIS_HISTORY_FILE):
            return _json_ok([])
        with open(ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        data = sorted(data, key=lambda s: s.get('timestamp', ''), reverse=True)
        return _json_ok([_compact_snapshot(s) for s in data])
    except Exception as e:
        return _json_error(500, str(e))


@app.route('/api/analyze/cancel', methods=['POST'])
@requires_auth
def api_analyze_cancel():
    """User clicked Back during analysis. Mark the requestId as cancelled so
    _save_snapshot drops it if it gets there later; also wipe any matching
    snapshot already on disk in case the server beat the cancel signal."""
    body = request.get_json(silent=True) or {}
    rid  = (body.get('requestId') or '').strip()
    if not rid:
        return _json_ok({'cancelled': 0, 'removed': 0})

    with _CANCEL_LOCK:
        _CANCELLED_REQUESTS.add(rid)
        if len(_CANCELLED_REQUESTS) > 200:                  # prevent unbounded growth
            _CANCELLED_REQUESTS.clear()
            _CANCELLED_REQUESTS.add(rid)

    removed = 0
    try:
        if os.path.exists(ANALYSIS_HISTORY_FILE):
            with open(ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            before = len(data)
            data   = [s for s in data if s.get('requestId') != rid]
            removed = before - len(data)
            if removed:
                with open(ANALYSIS_HISTORY_FILE, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2)
    except Exception:
        pass
    return _json_ok({'cancelled': 1, 'removed': removed})


@app.route('/api/analyze-history/entry/<string:timestamp>')
@requires_auth
def api_analyze_history_entry(timestamp):
    """Full saved analysis for a single timestamp — used by the 'View' button
    in the History table so the user can re-display any past run."""
    try:
        if not os.path.exists(ANALYSIS_HISTORY_FILE):
            return _json_error(404, 'No history')
        with open(ANALYSIS_HISTORY_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        match = next((s for s in data if s.get('timestamp') == timestamp), None)
        if not match:
            return _json_error(404, 'Snapshot not found')
        return _json_ok(match)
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


# ── AI Strategy Description + Setup Screener (Tier 1 + 2) ────
# Tier 1: /api/strategy/describe  → Claude reads closed trades + notes, writes
#         a structured plain-English description of the trader's pattern.
# Tier 2: /api/strategy/find      → Fetches recent technicals for ~50 large-cap
#         tickers in parallel, then Claude ranks the top matches against the
#         description and proposes entry/SL/TP for each. Suggestions only —
#         the trader still decides what to act on.

# A small, well-known universe so a scan completes in seconds. Replaceable.
STRATEGY_UNIVERSE = [
    'AAPL', 'MSFT', 'GOOGL', 'AMZN', 'NVDA', 'META', 'TSLA', 'LLY', 'V',
    'UNH', 'XOM', 'JPM', 'JNJ', 'WMT', 'MA', 'PG', 'AVGO', 'HD', 'CVX',
    'MRK', 'COST', 'ABBV', 'PEP', 'KO', 'ADBE', 'BAC', 'TMO', 'CRM', 'CSCO',
    'MCD', 'NFLX', 'ACN', 'ABT', 'LIN', 'PFE', 'DHR', 'TXN', 'ORCL', 'VZ',
    'INTC', 'DIS', 'AMD', 'WFC', 'PM', 'CMCSA', 'NEE', 'COP', 'INTU', 'NKE',
    'AMAT', 'GS',
]


def _detect_chart_patterns(opens, highs, lows, closes, rsi14):
    """Programmatic candlestick + price-action pattern detection on the most
    recent candles. Returns a list of short string flags. Deterministic — no
    LLM interpretation — so Claude gets a reliable signal rather than having
    to infer patterns from raw numbers."""
    flags = []
    n = len(closes)
    if n < 5:
        return flags

    o,  h,  l,  c  = opens[-1], highs[-1], lows[-1], closes[-1]
    po, ph, pl, pc = opens[-2], highs[-2], lows[-2], closes[-2]
    body  = abs(c - o)
    pbody = abs(pc - po)
    rng   = h - l

    # Engulfing — current candle's body fully covers the previous body in the
    # opposite direction. Classic reversal signal.
    if pc < po and c > o and c >= po and o <= pc and body > pbody * 0.9:
        flags.append('bullish_engulfing')
    if pc > po and c < o and c <= po and o >= pc and body > pbody * 0.9:
        flags.append('bearish_engulfing')

    # Hammer / Shooting Star — small body at one end of a long range.
    if rng > 0:
        body_top    = max(c, o)
        body_bottom = min(c, o)
        body_top_pos    = (body_top    - l) / rng   # 1.0 = at the high
        body_bottom_pos = (body_bottom - l) / rng   # 0.0 = at the low
        if body < rng * 0.35 and body_bottom_pos > 0.6:
            flags.append('hammer')                # bullish: rejection of lows
        if body < rng * 0.35 and body_top_pos < 0.4:
            flags.append('shooting_star')         # bearish: rejection of highs

    # Inside / Outside Bar — last candle's range contained within / containing
    # the prior candle's range. Volatility contraction vs expansion.
    if h <= ph and l >= pl:
        flags.append('inside_bar')
    if h >= ph and l <= pl:
        flags.append('outside_bar')

    # 5-bar trend strength.
    if n >= 5:
        last5 = closes[-5:]
        ups = sum(1 for i in range(1, 5) if last5[i] > last5[i-1])
        if ups >= 4:
            flags.append('strong_5d_uptrend')
        elif ups <= 1:
            flags.append('strong_5d_downtrend')

    # 20-day breakout / breakdown — close at a new 20-day extreme.
    if n >= 21:
        prior_highs_20 = highs[-21:-1]
        prior_lows_20  = lows[-21:-1]
        if c > max(prior_highs_20):
            flags.append('20d_breakout')
        if c < min(prior_lows_20):
            flags.append('20d_breakdown')

    # RSI extremes — already in the snapshot numerically, but adding the flag
    # makes it explicit so Claude doesn't have to remember the 70/30 thresholds.
    if rsi14 is not None:
        if   rsi14 >= 70: flags.append('RSI_overbought')
        elif rsi14 <= 30: flags.append('RSI_oversold')

    # Gap up / Gap down — today's open vs prior close.
    if c > 0 and pc > 0:
        gap_pct = (o / pc - 1) * 100
        if   gap_pct >=  2: flags.append('gap_up')
        elif gap_pct <= -2: flags.append('gap_down')

    return flags


def _compute_volume_metrics(volumes, closes):
    """Beyond a single 'today vs 20-day avg' ratio, give Claude:
       • recent trend in participation         (5d avg vs 20d avg)
       • accumulation vs distribution          (up-day vs down-day volume)
       • OBV slope direction                   (price-volume confirmation)"""
    out = {'vol_trend_5_20': None, 'up_down_vol_ratio': None, 'obv_trend': None}
    n = min(len(volumes), len(closes))
    if n < 21:
        return out

    avg5  = sum(volumes[-5:])  / 5
    avg20 = sum(volumes[-20:]) / 20
    if avg20 > 0:
        out['vol_trend_5_20'] = round(avg5 / avg20, 2)

    up_vol, down_vol = 0.0, 0.0
    for i in range(-20, 0):
        if closes[i] > closes[i-1]:
            up_vol += volumes[i]
        elif closes[i] < closes[i-1]:
            down_vol += volumes[i]
    if down_vol > 0:
        out['up_down_vol_ratio'] = round(up_vol / down_vol, 2)

    # OBV (On-Balance Volume) — running signed-volume total.
    obv = [0.0]
    for i in range(1, n):
        if   closes[i] > closes[i-1]: obv.append(obv[-1] + volumes[i])
        elif closes[i] < closes[i-1]: obv.append(obv[-1] - volumes[i])
        else:                         obv.append(obv[-1])
    if len(obv) >= 20:
        # Linear-regression slope over the last 20 OBV points, normalized by
        # the 20-day avg volume so the threshold below isn't ticker-specific.
        ys = obv[-20:]
        xs = list(range(20))
        mx = sum(xs) / 20
        my = sum(ys) / 20
        num = sum((xs[i] - mx) * (ys[i] - my) for i in range(20))
        den = sum((xs[i] - mx) ** 2 for i in range(20))
        slope = num / den if den > 0 else 0.0
        rel   = (slope / avg20) if avg20 > 0 else 0.0
        if   rel >  0.05: out['obv_trend'] = 'rising'
        elif rel < -0.05: out['obv_trend'] = 'falling'
        else:             out['obv_trend'] = 'flat'

    return out


def _fetch_ticker_snapshot(ticker):
    """Recent OHLC for one ticker → derived technicals + chart patterns + volume
    metrics for the Find Setups scanner. Single Yahoo Finance request; no auth.
    Returns None on any failure."""
    try:
        now = datetime.utcnow()
        # ~300 calendar days so SMA200 (200 trading days) has the data it needs.
        p1, p2 = int((now - timedelta(days=300)).timestamp()), int(now.timestamp())
        url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}'
               f'?interval=1d&period1={p1}&period2={p2}')
        r   = HTTP.get(url, timeout=10)
        res = ((r.json().get('chart') or {}).get('result') or [None])[0]
        if not res:
            return None
        q = (res.get('indicators') or {}).get('quote', [{}])[0]
        # Keep aligned arrays — drop any index where ANY field is null so all
        # the per-bar lookups (engulfing, gap, etc.) can index by position safely.
        ts      = res.get('timestamp') or []
        zipped  = list(zip(
            ts,
            q.get('open')   or [],
            q.get('high')   or [],
            q.get('low')    or [],
            q.get('close')  or [],
            q.get('volume') or [],
        ))
        zipped  = [r for r in zipped if all(v is not None for v in r)]
        if len(zipped) < 6:
            return None
        opens   = [r[1] for r in zipped]
        highs   = [r[2] for r in zipped]
        lows    = [r[3] for r in zipped]
        closes  = [r[4] for r in zipped]
        volumes = [r[5] for r in zipped]

        current = closes[-1]
        # Use only the last ~90 trading days for the "3 month" window — earlier
        # bars are still kept for SMA200 + pattern lookbacks.
        hi3mo   = max(highs[-90:])
        lo3mo   = min(lows[-90:])
        ret_5d  = (current / closes[-6]  - 1) * 100 if len(closes) >= 6  else None
        ret_20d = (current / closes[-21] - 1) * 100 if len(closes) >= 21 else None
        avg_vol = sum(volumes[-20:]) / max(1, len(volumes[-20:])) if volumes else None
        last_vol = volumes[-1] if volumes else None

        sma50           = sum(closes[-50:])  / 50  if len(closes) >= 50  else None
        sma200          = sum(closes[-200:]) / 200 if len(closes) >= 200 else None
        dist_sma50_pct  = round((current / sma50  - 1) * 100, 2) if sma50  else None
        dist_sma200_pct = round((current / sma200 - 1) * 100, 2) if sma200 else None

        try:
            window_highs = highs[-90:]
            days_since_3mo_high = len(window_highs) - 1 - max(
                i for i, v in enumerate(window_highs) if v == hi3mo
            )
        except ValueError:
            days_since_3mo_high = None

        # RSI(14) — Wilder smoothing.
        rsi14 = None
        if len(closes) >= 15:
            gains, losses = [], []
            for i in range(1, len(closes)):
                d = closes[i] - closes[i-1]
                gains.append(max(d, 0))
                losses.append(max(-d, 0))
            avg_g = sum(gains[:14])  / 14
            avg_l = sum(losses[:14]) / 14
            for i in range(14, len(gains)):
                avg_g = (avg_g * 13 + gains[i])  / 14
                avg_l = (avg_l * 13 + losses[i]) / 14
            rsi14 = 100.0 if avg_l == 0 else round(100 - 100 / (1 + avg_g / avg_l), 1)

        # ATR(14) as % of price — volatility gauge for SL sizing.
        atr14_pct = None
        if len(closes) >= 15:
            trs = []
            for i in range(-14, 0):
                h, l, pc = highs[i], lows[i], closes[i-1]
                trs.append(max(h - l, abs(h - pc), abs(l - pc)))
            atr14_pct = round(sum(trs) / 14 / current * 100, 2)

        patterns      = _detect_chart_patterns(opens, highs, lows, closes, rsi14)
        vol_metrics   = _compute_volume_metrics(volumes, closes)

        return {
            'ticker':              ticker,
            'price':               round(current, 2),
            '3mo_high':            round(hi3mo,    2),
            '3mo_low':             round(lo3mo,    2),
            'pct_from_3mo_high':   round((current / hi3mo - 1) * 100, 2),
            'pct_from_3mo_low':    round((current / lo3mo - 1) * 100, 2),
            'days_since_3mo_high': days_since_3mo_high,
            '5d_return_pct':       round(ret_5d,  2) if ret_5d  is not None else None,
            '20d_return_pct':      round(ret_20d, 2) if ret_20d is not None else None,
            'sma50':               round(sma50,  2) if sma50  else None,
            'sma200':              round(sma200, 2) if sma200 else None,
            'dist_sma50_pct':      dist_sma50_pct,
            'dist_sma200_pct':     dist_sma200_pct,
            'rsi14':               rsi14,
            'atr14_pct':           atr14_pct,
            'avg_volume_20d':      int(avg_vol) if avg_vol else None,
            'last_volume':         int(last_vol) if last_vol else None,
            'volume_ratio':        round(last_vol / avg_vol, 2) if (avg_vol and last_vol) else None,
            'vol_trend_5_20':      vol_metrics.get('vol_trend_5_20'),
            'up_down_vol_ratio':   vol_metrics.get('up_down_vol_ratio'),
            'obv_trend':           vol_metrics.get('obv_trend'),
            'patterns':            patterns,
        }
    except Exception:
        return None


def _fetch_trade_chart_context(trade):
    """Fetch daily candles around the trade window and derive chart context:
    pre-trade trend, where entry sat in the recent range, and during the hold:
    max favourable excursion (best paper gain), max adverse excursion (worst
    drawdown), actual trading days held. Returns None on any failure (most
    commonly: trade is older than Yahoo's free 5y window, or network error)."""
    ticker   = trade.get('ticker')
    saved_at = trade.get('savedAt')
    entry    = trade.get('entry')
    if not (ticker and saved_at and entry):
        return None
    try:
        start_dt = datetime.fromisoformat(saved_at.replace('Z', '+00:00'))
        if trade.get('closedAt'):
            end_dt = datetime.fromisoformat(trade['closedAt'].replace('Z', '+00:00'))
        else:
            end_dt = datetime.utcnow().replace(tzinfo=start_dt.tzinfo)

        now = datetime.utcnow().replace(tzinfo=start_dt.tzinfo)
        fetch_start = start_dt - timedelta(days=90)   # 60 trading days of pre-trade context
        fetch_end   = min(end_dt + timedelta(days=2), now)
        if (now - fetch_start).days > 1800:           # older than ~5y → Yahoo free tier won't cover it
            return None

        url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}'
               f'?interval=1d&period1={int(fetch_start.timestamp())}'
               f'&period2={int(fetch_end.timestamp())}')
        r   = HTTP.get(url, timeout=8)
        res = ((r.json().get('chart') or {}).get('result') or [None])[0]
        if not res:
            return None
        ts      = res.get('timestamp') or []
        q       = (res.get('indicators') or {}).get('quote', [{}])[0]
        opens   = q.get('open')  or []
        highs   = q.get('high')  or []
        lows    = q.get('low')   or []
        closes  = q.get('close') or []

        start_ts, end_ts = start_dt.timestamp(), end_dt.timestamp()
        pre_bars = []   # before entry
        in_bars  = []   # during the hold
        for i, t in enumerate(ts):
            if i >= len(closes) or closes[i] is None:
                continue
            bar = {'ts': t, 'h': highs[i], 'l': lows[i], 'c': closes[i]}
            if t < start_ts:
                pre_bars.append(bar)
            elif t <= end_ts:
                in_bars.append(bar)

        ctx = {}
        if len(pre_bars) >= 5:
            anchor = pre_bars[-min(21, len(pre_bars))]['c']
            last   = pre_bars[-1]['c']
            if anchor > 0:
                ctx['pre_trend_20d_pct'] = round((last / anchor - 1) * 100, 1)
            recent = pre_bars[-60:]
            lo = min(b['l'] for b in recent if b['l'] is not None)
            hi = max(b['h'] for b in recent if b['h'] is not None)
            if hi > lo:
                ctx['entry_in_60d_range_pct'] = round((entry - lo) / (hi - lo) * 100, 0)
                ctx['pre_60d_high'] = round(hi, 2)
                ctx['pre_60d_low']  = round(lo, 2)
        if in_bars:
            mhi = max(b['h'] for b in in_bars if b['h'] is not None)
            mlo = min(b['l'] for b in in_bars if b['l'] is not None)
            ctx['mfe_pct']           = round((mhi - entry) / entry * 100, 1)
            ctx['mae_pct']           = round((mlo - entry) / entry * 100, 1)
            ctx['days_held_trading'] = len(in_bars)
        return ctx if ctx else None
    except Exception:
        return None


def _build_trades_summary_for_claude(trades, chart_contexts=None):
    """Plain-text dump of trades (closed AND active, in chronological order) for
    the describe prompt. Active trades are marked [OPEN] so Claude can use them
    as evidence of the trader's *current* thinking even though the outcome is
    unknown — useful when the closed-trade sample is thin."""
    items = []
    for t in trades:
        entry, sl, tp = t.get('entry'), t.get('sl'), t.get('tp')
        if entry in (None, 0):
            continue
        bought = (t.get('savedAt') or '')[:10]
        rr     = f"R:R 1:{t['rr']:.2f}" if t.get('rr') else 'R:R n/a'
        size   = f"{t.get('portfolioPct', 0):.1f}% of portfolio" if t.get('portfolioPct') else 'size n/a'
        sl_str = f"${sl:.2f}" if sl is not None else 'n/a'
        tp_str = f"${tp:.2f}" if tp is not None else 'n/a'

        if t.get('closedAt') and t.get('closedPrice') is not None:
            cp      = t['closedPrice']
            pnl_pct = ((cp - entry) / entry) * 100
            outcome = 'WIN' if pnl_pct > 0 else ('LOSS' if pnl_pct < 0 else 'FLAT')
            sold    = (t.get('closedAt') or '')[:10]
            line = (f"- {t.get('ticker', '?')} CLOSED ({bought} → {sold}): "
                    f"entry ${entry:.2f}, SL {sl_str}, TP {tp_str}, "
                    f"closed ${cp:.2f} → {outcome} {pnl_pct:+.2f}%; {rr}; {size}")
            if t.get('autoCloseReason') == 'tp':
                line += " [auto-closed at TP]"
            elif t.get('autoCloseReason') == 'sl':
                line += " [auto-closed at SL]"
            sort_key = t.get('closedAt') or ''
        else:
            line = (f"- {t.get('ticker', '?')} [OPEN since {bought}]: "
                    f"entry ${entry:.2f}, SL {sl_str}, TP {tp_str}; {rr}; {size}")
            sort_key = t.get('savedAt') or ''

        # Splice in chart-derived context (pre-trade trend, MFE/MAE during hold,
        # where entry sat in the recent range) if we managed to fetch it.
        ctx = (chart_contexts or {}).get(id(t)) if chart_contexts else None
        if ctx:
            bits = []
            if ctx.get('pre_trend_20d_pct') is not None:
                bits.append(f"pre-trend {ctx['pre_trend_20d_pct']:+.1f}% (20d)")
            if ctx.get('entry_in_60d_range_pct') is not None:
                bits.append(f"entry @ {ctx['entry_in_60d_range_pct']:.0f}% of 60d range "
                            f"(${ctx.get('pre_60d_low','?')}–${ctx.get('pre_60d_high','?')})")
            if ctx.get('mfe_pct') is not None:
                bits.append(f"MFE {ctx['mfe_pct']:+.1f}%")
            if ctx.get('mae_pct') is not None:
                bits.append(f"MAE {ctx['mae_pct']:+.1f}%")
            if ctx.get('days_held_trading'):
                bits.append(f"{ctx['days_held_trading']} trading days held")
            if bits:
                line += f"\n    chart: {'; '.join(bits)}"

        if t.get('notes'):
            line += f"\n    notes: {str(t['notes'])[:300]}"
        items.append((sort_key, line))

    items.sort(key=lambda x: x[0])
    return "\n".join(line for _, line in items)


@app.route('/api/strategy/describe', methods=['POST'])
@requires_auth
def api_strategy_describe():
    """Tier 1 — Claude reads CLOSED + ACTIVE trades + notes and writes the strategy.
    Active trades are included as evidence of the trader's current thinking,
    marked [OPEN] so Claude doesn't treat unknown outcomes as wins/losses."""
    if not ANTHROPIC_KEY:
        return _json_error(503, 'Set ANTHROPIC_KEY to enable AI features')
    body = request.get_json(silent=True) or {}
    trades = body.get('trades') or []
    closed_count = sum(1 for t in trades if t.get('closedAt'))
    active_count = sum(1 for t in trades if not t.get('closedAt') and t.get('entry') not in (None, 0))
    total = closed_count + active_count
    if total < 3:
        return _json_error(400,
            f'Need at least 3 trades total (open + closed); got {total} '
            f'({closed_count} closed, {active_count} open).')

    # Fetch chart context for every trade in parallel (skipped silently for
    # trades that fail — Yahoo's free chart endpoint only covers ~5y back).
    # Each trade dict is keyed by id() so the summary builder can splice the
    # context into the right line.
    chart_contexts = {}
    valid_trades   = [t for t in trades if t.get('entry') not in (None, 0)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for t, ctx in zip(valid_trades, ex.map(_fetch_trade_chart_context, valid_trades)):
            if ctx:
                chart_contexts[id(t)] = ctx

    trades_text = _build_trades_summary_for_claude(trades, chart_contexts)
    folder_name = (body.get('folderName') or 'Untitled strategy').strip()

    system = (
        "You are an expert trading coach analyzing a trader's actual trades to "
        "identify their strategy. The trades include both CLOSED (with known "
        "outcomes) and OPEN trades (entry/SL/TP only — outcome not yet known). "
        "For each trade you also have CHART CONTEXT derived from the actual "
        "daily candles around that trade: the 20-day price trend BEFORE entry, "
        "where the entry sat in the 60-day pre-trade range (0% = at the low, "
        "100% = at the high), the maximum favourable excursion (MFE — the best "
        "paper gain during the hold), the maximum adverse excursion (MAE — the "
        "worst drawdown during the hold), and the number of trading days held. "
        "Use this chart context to identify WHAT TYPE of setup the trader looks "
        "for: e.g. 'enters near the high of a recent uptrend after a small pullback' "
        "vs 'buys oversold bounces near 60-day lows'.\n\n"
        "You must INFER the pattern from the data and the user's own notes — not "
        "invent one. Use closed trades for outcome-based reasoning (win/loss "
        "patterns, holding periods). Use open trades as evidence of the trader's "
        "CURRENT thinking — what setups they're considering right now — but do "
        "NOT assume their outcomes. Be honest about ambiguity: if the trades "
        "don't reveal a clear pattern, say so.\n\n"
        "Output PLAIN TEXT in this exact structure (use these headers verbatim):\n\n"
        "## Strategy Thesis\n"
        "One paragraph: the core idea / setup the trader appears to look for.\n\n"
        "## Entry Criteria\n"
        "Bulleted (- ) list of specific conditions for entering a trade.\n\n"
        "## Stop Loss Logic\n"
        "How the trader sets SL relative to entry / chart structure.\n\n"
        "## Take Profit Logic\n"
        "How the trader sets TP.\n\n"
        "## Position Sizing\n"
        "Typical % of portfolio per trade (with range observed).\n\n"
        "## Holding Period\n"
        "Typical days held (with range, closed trades only).\n\n"
        "## Universe / Filters\n"
        "Sectors, market caps, or ticker types the trader favours, based on the "
        "actual tickers in the sample.\n\n"
        "## Honest Caveats\n"
        "What you CANNOT tell from the data alone, where your inference is "
        "weakest, and how the open trades agree or disagree with the closed-trade pattern.\n\n"
        "Keep the whole document under 400 words. No markdown headers other than the "
        "## ones listed above. No emoji."
    )

    chart_covered = len(chart_contexts)
    user = (f"Strategy folder: {folder_name}\n"
            f"Closed trades: {closed_count}   Open trades: {active_count}   "
            f"Chart context available for: {chart_covered}\n\n"
            f"Trades (chronological, oldest first; [OPEN] = still in progress; "
            f"'chart:' line shows pre-trade trend + MFE/MAE during hold):\n"
            f"{trades_text}")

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
                'max_tokens': 1500,
                'system':     system,
                'messages':   [{'role': 'user', 'content': user}],
            },
            timeout=60,
        )
        if cr.status_code != 200:
            return _json_error(502, f'Claude API error {cr.status_code}: {cr.text[:200]}')
        text = cr.json()['content'][0]['text'].strip()
        return _json_ok({
            'description':  text,
            'closed_count': closed_count,
            'active_count': active_count,
            'trade_count':  total,
        })
    except Exception as e:
        return _json_error(502, str(e))


import re
_TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.\-]{0,9}$')


@app.route('/api/strategy/find', methods=['POST'])
@requires_auth
def api_strategy_find():
    """Tier 2 — User supplies a watchlist; Claude triages each ticker into
    BUY_NOW / SETTING_UP / NOT_WORTH against the strategy description."""
    if not ANTHROPIC_KEY:
        return _json_error(503, 'Set ANTHROPIC_KEY to enable AI features')
    body = request.get_json(silent=True) or {}
    description = (body.get('description') or '').strip()
    if len(description) < 50:
        return _json_error(400, 'Provide a strategy description (run /api/strategy/describe first).')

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
        return _json_error(400, 'Provide a list of tickers (e.g. ["AAPL","MSFT"] or "AAPL,MSFT,GOOGL").')
    if len(tickers) > 80:
        return _json_error(400, f'Watchlist too large ({len(tickers)} tickers). Limit is 80.')

    # Parallel snapshot fetch.
    snapshots = []
    failed    = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        for ticker, snap in zip(tickers, ex.map(_fetch_ticker_snapshot, tickers)):
            if snap and snap.get('price'):
                snapshots.append(snap)
            else:
                failed.append(ticker)
    if not snapshots:
        return _json_error(502, 'Failed to fetch market data for any ticker in the list.')

    def _fmt(v, suffix='', d=2, sign=False):
        if v is None: return 'n/a'
        return (f"{v:+.{d}f}" if sign else f"{v:.{d}f}") + suffix

    snap_lines = []
    for s in snapshots:
        days_hi   = s.get('days_since_3mo_high')
        dist_50   = s.get('dist_sma50_pct')
        dist_200  = s.get('dist_sma200_pct')
        sma_str   = f"vs SMA50 {_fmt(dist_50, '%', 1, True)}"
        if dist_200 is not None:
            sma_str += f"/SMA200 {_fmt(dist_200, '%', 1, True)}"

        # Volume cluster: today's spike + 5d/20d trend + accumulation/distribution + OBV.
        vol_bits = [f"vol {_fmt(s.get('volume_ratio'), 'x avg', 2)}"]
        if s.get('vol_trend_5_20') is not None:
            vol_bits.append(f"5d/20d {s['vol_trend_5_20']:.2f}x")
        if s.get('up_down_vol_ratio') is not None:
            vol_bits.append(f"up:down {s['up_down_vol_ratio']:.2f}")
        if s.get('obv_trend'):
            vol_bits.append(f"OBV {s['obv_trend']}")
        vol_str = ', '.join(vol_bits)

        patt_str = (f"; patterns: {','.join(s['patterns'])}"
                    if s.get('patterns') else "")

        snap_lines.append(
            f"- {s['ticker']}: ${s['price']:.2f}; "
            f"3mo range ${s['3mo_low']:.2f}-${s['3mo_high']:.2f} "
            f"({s['pct_from_3mo_high']:+.1f}% from 3mo high"
            + (f", high was {days_hi}d ago" if days_hi is not None else '') + "); "
            f"5d {_fmt(s.get('5d_return_pct'), '%', 2, True)}, "
            f"20d {_fmt(s.get('20d_return_pct'), '%', 2, True)}; "
            f"{sma_str}; "
            f"RSI14 {_fmt(s.get('rsi14'), '', 1)}; "
            f"ATR14 {_fmt(s.get('atr14_pct'), '%', 2)}; "
            f"{vol_str}"
            f"{patt_str}"
        )

    system = (
        "You are an expert trader triaging a USER-PROVIDED watchlist against a specific "
        "trading strategy. For EACH ticker you have a chart-derived snapshot. The fields are:\n"
        "  • price, 3mo high/low + days since the 3mo high — recency of strength\n"
        "  • 5d / 20d returns — short-term momentum\n"
        "  • vs SMA50 and vs SMA200 — trend bias and bull/bear regime\n"
        "    (price above both = healthy uptrend; below both = downtrend; mixed = transition)\n"
        "  • RSI14 — overbought >70 / oversold <30; standard mean-reversion gauge\n"
        "  • ATR14 % — recent volatility, use it to size SL distance sensibly\n"
        "  • vol (today vs 20d avg) — single-day participation spike\n"
        "  • 5d/20d — volume trend: >1 means rising participation, <1 fading\n"
        "  • up:down — accumulation / distribution ratio over 20d (>1 = buyers dominate)\n"
        "  • OBV rising/falling/flat — does cumulative volume confirm the price action?\n"
        "  • patterns: COMMA-SEPARATED programmatically-detected flags. Possible values:\n"
        "      bullish_engulfing, bearish_engulfing, hammer, shooting_star,\n"
        "      inside_bar, outside_bar, strong_5d_uptrend, strong_5d_downtrend,\n"
        "      20d_breakout, 20d_breakdown, RSI_overbought, RSI_oversold,\n"
        "      gap_up, gap_down\n"
        "    These are detected from real candles — trust them as facts, not hints.\n\n"
        "USE ALL OF THIS DATA. Match the strategy's actual logic to the actual numbers AND "
        "patterns. Examples of good reasoning:\n"
        "  - Breakout strategy → look for '20d_breakout' or recent days_since_high, "
        "rising vol_trend, OBV rising, up:down > 1.\n"
        "  - Pullback-in-uptrend strategy → price above SMA50 + SMA200, RSI 35-50 (cooled "
        "off but not crashing), 'hammer' or 'bullish_engulfing' is a bonus trigger.\n"
        "  - Mean-reversion strategy → RSI_oversold AND price well below SMA50, OBV not "
        "collapsing, ideally 'hammer' or 'bullish_engulfing' marking a turn.\n"
        "  - Breakdown/short strategy → mirror of breakout (uses 20d_breakdown, OBV falling, etc.).\n\n"
        "For EACH ticker in the snapshots, classify it into exactly one of three buckets RIGHT NOW:\n\n"
        "  BUY_NOW       — Setup is fully formed today. All key entry criteria are met "
        "                  (or very nearly met). The trader could enter today or tomorrow. "
        "                  Must propose concrete entry, SL, and TP prices.\n"
        "  SETTING_UP    — Approaching the setup but not there yet. Could trigger in the "
        "                  next few days/weeks if conditions evolve as expected. Worth "
        "                  watching. Must describe what to watch for that would trigger.\n"
        "  NOT_WORTH     — Doesn't match the strategy currently. Wrong direction, wrong "
        "                  technicals, or no setup forming. Brief reason only.\n\n"
        "Be honest and conservative. For most strategies, the majority of any random "
        "watchlist will be NOT_WORTH. DO NOT invent matches. DO NOT put a ticker in "
        "BUY_NOW just because it looks 'interesting' — the setup must specifically "
        "match the strategy's entry criteria.\n\n"
        "EVERY ticker from the snapshots must appear in exactly one bucket. The three "
        "bucket arrays together must contain all and only the tickers given.\n\n"
        "Output ONLY a JSON object — no markdown, no code fences, no commentary. Schema:\n"
        "{\n"
        '  "buy_now": [\n'
        '    {"ticker": str, "match_score": int 60-100, "reasoning": str (1-2 sentences, max 220 chars),\n'
        '     "suggested_entry": num, "suggested_sl": num, "suggested_tp": num,\n'
        '     "rr": num (= (tp-entry)/(entry-sl)),\n'
        '     "warning": str or null}\n'
        '  ],\n'
        '  "setting_up": [\n'
        '    {"ticker": str, "reasoning": str (1 sentence, max 180 chars),\n'
        '     "what_to_watch": str (1 sentence describing the trigger, max 180 chars),\n'
        '     "estimated_trigger_price": num or null}\n'
        '  ],\n'
        '  "not_worth": [\n'
        '    {"ticker": str, "reasoning": str (1 short sentence, max 120 chars)}\n'
        '  ]\n'
        "}"
    )

    user = (f"STRATEGY:\n{description}\n\n"
            f"USER'S WATCHLIST — CURRENT SNAPSHOTS ({len(snapshots)} tickers):\n"
            + "\n".join(snap_lines)
            + "\n\nTriage every ticker into the three buckets now. Return the JSON object.")

    try:
        cr = HTTP.post(
            'https://api.anthropic.com/v1/messages',
            headers={
                'x-api-key':         ANTHROPIC_KEY,
                'anthropic-version': '2023-06-01',
                'content-type':      'application/json',
            },
            json={
                'model':       'claude-haiku-4-5-20251001',
                'max_tokens':  3000,
                'temperature': 0,
                'system':      system,
                'messages':    [{'role': 'user', 'content': user}],
            },
            timeout=90,
        )
        if cr.status_code != 200:
            return _json_error(502, f'Claude API error {cr.status_code}: {cr.text[:200]}')
        raw = cr.json()['content'][0]['text'].strip()
        if raw.startswith('```'):
            raw = raw.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
        try:
            result = json.loads(raw)
        except json.JSONDecodeError as je:
            return _json_error(502, f'Claude returned invalid JSON: {je}; raw: {raw[:300]}')
        if not isinstance(result, dict):
            return _json_error(502, 'Claude response was not a JSON object.')

        # Attach the live snapshot to every classified ticker so the UI can show it.
        snap_by_ticker = {s['ticker']: s for s in snapshots}
        classified = set()
        for bucket in ('buy_now', 'setting_up', 'not_worth'):
            arr = result.get(bucket) or []
            if not isinstance(arr, list):
                arr = []
                result[bucket] = arr
            for item in arr:
                if isinstance(item, dict) and item.get('ticker') in snap_by_ticker:
                    item['snapshot'] = snap_by_ticker[item['ticker']]
                    classified.add(item['ticker'])
        # Anything Claude dropped → quietly add to not_worth so the user sees it.
        for s in snapshots:
            if s['ticker'] not in classified:
                result.setdefault('not_worth', []).append({
                    'ticker':    s['ticker'],
                    'reasoning': '(model did not classify; treated as no setup)',
                    'snapshot':  s,
                })

        return _json_ok({
            'buy_now':       result.get('buy_now',    []),
            'setting_up':    result.get('setting_up', []),
            'not_worth':     result.get('not_worth',  []),
            'scanned_count': len(snapshots),
            'requested':     len(tickers),
            'failed':        failed,
        })
    except Exception as e:
        return _json_error(502, str(e))


# ── Run ───────────────────────────────────────────────────────
if __name__ == '__main__':
    print(f'\n  StockScope  →  http://localhost:{PORT}\n')
    app.run(host='0.0.0.0', port=PORT, debug=False)
