"""
StockScope — Flask server
  Local:    python stock_server.py
  Production: gunicorn stock_server:app
"""
from flask import Flask, request, redirect, make_response, Response, send_file, session
from functools import wraps
from datetime import datetime, timedelta
import json, os, secrets, threading, requests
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


# ── Run ───────────────────────────────────────────────────────
if __name__ == '__main__':
    print(f'\n  StockScope  →  http://localhost:{PORT}\n')
    app.run(host='0.0.0.0', port=PORT, debug=False)
