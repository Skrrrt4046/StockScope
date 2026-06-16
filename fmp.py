"""
StockScope — Financial Modeling Prep data layer.

This module is the ONLY place that knows the FMP wire format. Everything
else (routes, AI features, strategy code) calls these helpers and receives
responses in the stable shapes the frontend already understands.

Structure inside:
  1. _fmp_get + TTL cache         — the primitive every other call wraps
  2. Convenience fetchers          — _fmp_get_quote, _fmp_get_profile
  3. Normalizer helpers            — _first, _to_ms_per_share, _iso_to_epoch
  4. Translators                   — _fmp_to_* (FMP wire → frontend shapes)
  5. Composite endpoints           — multi-call endpoints with their own
                                     business logic (institutional / earnings)

When you swap FMP for another data provider, this is the only file you need
to rewrite. Keep it that way: no Flask, no Claude, no statistical math here.
"""
import concurrent.futures
import re
import threading, time
from datetime import datetime, timedelta

import cache
from config import FMP, FMP_KEY, HTTP, json_ok, json_error, FMP_SECTORS


# ── TTL cache ─────────────────────────────────────────────────
# Short-TTL response cache so a single ticker search doesn't repeat the same
# FMP call multiple times. The 9 parallel /api/* requests all fire within ~5ms,
# so a 5-second window cleanly de-duplicates them without ever serving stale
# data across separate searches.
_FMP_CACHE      = {}            # { (path, params_tuple) → (timestamp, response) }
_FMP_CACHE_LOCK = threading.Lock()
_FMP_CACHE_TTL  = 5.0           # seconds

# Endpoints that have returned 404 are remembered for the rest of the process.
# A 404 on /stable/<x> means that endpoint doesn't exist on this tier (or was
# renamed), and no amount of retrying with different tickers will fix it. So
# we log ONCE and then short-circuit future calls. Reset on process restart.
_FMP_DEAD_PATHS = set()
_FMP_DEAD_LOCK  = threading.Lock()


def _fmp_get(path, *, _timeout=12, _retries=0, **params):
    """Issue an authenticated FMP GET. Returns parsed JSON, or None on failure.
    Logs non-200 responses to the server console so you can see why a call
    returned empty (most often: wrong endpoint path for your tier, or a 401).
    A 5-second TTL cache de-duplicates the parallel calls a single search fires.
    Endpoints that 404 once are remembered and skipped for the rest of the
    process — prevents log spam when an optional endpoint isn't available.

    `_timeout` (seconds) and `_retries` (extra attempts on a network/timeout
    exception) are per-call knobs for heavy endpoints; the defaults reproduce
    the original behaviour, so every existing caller is unaffected. They're
    keyword-only and underscore-prefixed so they can never collide with an FMP
    query param."""
    if not FMP_KEY:
        print('  [FMP] FMP_KEY not set — endpoint call skipped')
        return None

    # Endpoint already known to 404 → skip without re-hitting the network.
    with _FMP_DEAD_LOCK:
        if path in _FMP_DEAD_PATHS:
            return None

    # Cache lookup. Exclude apikey from the key — it's a constant.
    key = (path, tuple(sorted(params.items())))
    now = time.monotonic()
    with _FMP_CACHE_LOCK:
        entry = _FMP_CACHE.get(key)
        if entry and (now - entry[0]) < _FMP_CACHE_TTL:
            return entry[1]

    # Shared cross-worker rate-limit gate — keeps the WHOLE app under FMP's
    # per-minute quota. No-ops (always allows) when Redis isn't configured. A
    # blocked call returns None, which every caller already handles as "no data".
    if not cache.fmp_call_allowed():
        print(f'  [FMP] per-minute budget reached — skipping {path}')
        return None

    p = dict(params)
    p['apikey'] = FMP_KEY
    # Only network exceptions (chiefly read timeouts) are retried. A non-200
    # status is a definitive answer — 404 means the endpoint is dead, 429 means
    # we're being rate-limited — so retrying it immediately would only hurt.
    result = None
    for attempt in range(_retries + 1):
        try:
            r = HTTP.get(f'{FMP}{path}', params=p, timeout=_timeout)
            if r.status_code != 200:
                body = r.text[:200] if r.text else ''
                print(f'  [FMP] {r.status_code} on {path} params={list(p.keys())}: {body}')
                # Permanently disable this endpoint after a 404 — saves log noise
                # AND saves the round-trip on every future call.
                if r.status_code == 404:
                    with _FMP_DEAD_LOCK:
                        _FMP_DEAD_PATHS.add(path)
                result = None
            else:
                result = r.json()
            break
        except Exception as e:
            suffix = f' - retrying ({attempt + 1}/{_retries})' if attempt < _retries else ''
            print(f'  [FMP] exception on {path}: {e}{suffix}')
            result = None
            # fall through to the next attempt, or exit the loop if out of retries

    # Cache successes AND failures (so a bad endpoint doesn't get hammered
    # across the next 4 parallel calls within the same search). Bound the
    # cache size to ~500 entries to avoid unbounded growth.
    with _FMP_CACHE_LOCK:
        _FMP_CACHE[key] = (now, result)
        if len(_FMP_CACHE) > 500:
            cutoff = now - _FMP_CACHE_TTL
            for k in [k for k, v in _FMP_CACHE.items() if v[0] < cutoff]:
                del _FMP_CACHE[k]
    return result


# ── Convenience fetchers ──────────────────────────────────────
def _fmp_get_quote(ticker):
    """FMP's /stable/ API uses query-string `?symbol=X`, NOT path segments.
    Path-style `/quote/X` returns 404 on all stable endpoints."""
    return _fmp_get('/quote', symbol=ticker)


def _fmp_get_profile(ticker):
    return _fmp_get('/profile', symbol=ticker)


# ── Normalizer helpers ────────────────────────────────────────
def _to_ms_per_share(n):
    """FMP returns shares in absolute count; the frontend expects millions. Convert."""
    if n is None: return None
    try:
        return float(n) / 1_000_000.0
    except Exception:
        return None


def _iso_to_epoch(s):
    """'2024-01-08 10:00:00' or '2024-01-08T10:00:00.000Z' → unix seconds."""
    if not s: return 0
    try:
        s = s.replace('T', ' ').replace('Z', '')
        if '.' in s: s = s.split('.', 1)[0]
        return int(datetime.strptime(s[:19], '%Y-%m-%d %H:%M:%S').timestamp())
    except Exception:
        try:
            return int(datetime.strptime(s[:10], '%Y-%m-%d').timestamp())
        except Exception:
            return 0


def _first(obj):
    """Normalize FMP's inconsistent shape: some endpoints return [{...}],
    others return {...}, others return []. Returns the first dict or None."""
    if isinstance(obj, list):
        return obj[0] if obj else None
    if isinstance(obj, dict):
        return obj
    return None


# ── Translators (FMP → frontend-known shapes) ─────────────────
def _fmp_to_quote(fmp_quote):
    """FMP /quote → the frontend's quote shape {c, d, dp, h, l, o, pc, t}."""
    q = _first(fmp_quote)
    if not q:
        return {'c': 0, 'd': 0, 'dp': 0, 'h': 0, 'l': 0, 'o': 0, 'pc': 0, 't': 0}
    return {
        'c':  q.get('price')             or 0,
        'd':  q.get('change')            or 0,
        'dp': q.get('changesPercentage') or q.get('changePercentage') or 0,
        'h':  q.get('dayHigh')           or 0,
        'l':  q.get('dayLow')            or 0,
        'o':  q.get('open')              or 0,
        'pc': q.get('previousClose')     or 0,
        't':  q.get('timestamp')         or 0,
    }


def _fmp_to_profile(fmp_profile):
    """FMP /profile → the frontend's company-profile shape."""
    p = _first(fmp_profile)
    if not p:
        return {}
    mkt_cap = p.get('mktCap') or p.get('marketCap')
    return {
        'ticker':                p.get('symbol', ''),
        'name':                  p.get('companyName', '') or p.get('name', ''),
        'country':               p.get('country', ''),
        'currency':              p.get('currency', 'USD'),
        'exchange':              p.get('exchangeShortName') or p.get('exchange', ''),
        'industry':              p.get('industry', ''),
        'sector':                p.get('sector', ''),
        'ipo':                   p.get('ipoDate', ''),
        'logo':                  p.get('image', ''),
        'marketCapitalization':  _to_ms_per_share(mkt_cap),
        'weburl':                p.get('website', ''),
        'phone':                 p.get('phone', ''),
        'shareOutstanding':      _to_ms_per_share(p.get('sharesOutstanding')),
        'description':           p.get('description', ''),
        'isEtf':                 p.get('isEtf', False),
        'isFund':                p.get('isFund', False),
    }


def _fmp_to_metrics(ratios_ttm, key_metrics_ttm, quote_list, profile_list):
    """Merge FMP's TTM ratios + key metrics + quote + profile into the
    `{metric: {...}}` dict the frontend already knows how to read."""
    r  = _first(ratios_ttm)     or {}
    k  = _first(key_metrics_ttm) or {}
    q  = _first(quote_list)     or {}
    pr = _first(profile_list)    or {}
    pick = lambda *keys, src=None: next((src.get(x) for x in keys if src.get(x) is not None), None) if src else None

    metric = {
        # P/E and price ratios
        'peTTM':                       pick('peRatioTTM', 'priceEarningsRatioTTM', src=r) or q.get('pe'),
        'peAnnual':                    pick('peRatioTTM', 'priceEarningsRatioTTM', src=r) or q.get('pe'),
        'psTTM':                       pick('priceToSalesRatioTTM', 'priceSalesRatioTTM', src=r),
        'psAnnual':                    pick('priceToSalesRatioTTM', 'priceSalesRatioTTM', src=r),
        'pbAnnual':                    pick('priceToBookRatioTTM', 'priceBookValueRatioTTM', 'pbRatioTTM', src=r),
        'pbQuarterly':                 pick('priceToBookRatioTTM', 'priceBookValueRatioTTM', 'pbRatioTTM', src=r),
        'pegRatioTTM':                 pick('priceEarningsToGrowthRatioTTM', 'pegRatioTTM', src=r),

        # 52-week and price stats (from quote)
        '52WeekHigh':                  q.get('yearHigh'),
        '52WeekLow':                   q.get('yearLow'),
        '52WeekPriceReturnDaily':      None,
        'beta':                        pr.get('beta'),

        # Margins
        'grossMarginTTM':              pick('grossProfitMarginTTM', 'grossMarginTTM', src=r),
        'netProfitMarginTTM':          pick('netProfitMarginTTM', 'netIncomeMarginTTM', src=r),
        'operatingMarginTTM':          pick('operatingProfitMarginTTM', 'operatingMarginTTM', src=r),
        'netMarginTTM':                pick('netProfitMarginTTM', 'netIncomeMarginTTM', src=r),

        # Returns
        'roeTTM':                      pick('returnOnEquityTTM', 'roeTTM', src=r),
        'roaTTM':                      pick('returnOnAssetsTTM', 'roaTTM', src=r),
        'roiTTM':                      pick('returnOnInvestedCapitalTTM', 'returnOnCapitalEmployedTTM', src=r),

        # EPS / dividend
        'epsBasicExclExtraItemsTTM':   q.get('eps'),
        'epsTTM':                      q.get('eps'),
        'dividendYieldIndicatedAnnual': pick('dividendYieldTTM', 'dividendYieldPercentageTTM', src=r),
        'currentDividendYieldTTM':     pick('dividendYieldTTM', 'dividendYieldPercentageTTM', src=r),
        'payoutRatioTTM':              pick('payoutRatioTTM', 'dividendPayoutRatioTTM', src=r),

        # Leverage / liquidity
        'totalDebt/totalEquityAnnual': pick('debtToEquityRatioTTM', 'debtEquityRatioTTM', src=r),
        'currentRatioAnnual':          pick('currentRatioTTM', 'currentRatioAnnual', src=r),
        'quickRatioAnnual':            pick('quickRatioTTM', 'quickRatioAnnual', src=r),

        # Per-share / valuation extras
        'enterpriseValue':             k.get('enterpriseValueTTM'),
        'evToSales':                   k.get('evToSalesTTM'),
        # NB: FMP exposes EV/EBITDA under several aliases depending on tier.
        # Try the most common first, then fall back. NEVER use
        # `evToOperatingCashFlowTTM` here — that's a different metric.
        'evToEbitda':                  k.get('enterpriseValueOverEBITDATTM')
                                        or k.get('evToEbitdaTTM')
                                        or k.get('enterpriseValueMultipleTTM'),
        'freeCashFlowPerShareTTM':     k.get('freeCashFlowPerShareTTM'),
        'bookValuePerShareQuarterly':  k.get('bookValuePerShareTTM'),
        'revenuePerShareTTM':          k.get('revenuePerShareTTM'),
    }
    # Strip None values so the frontend's "—" fallback handles missing keys cleanly.
    return {'metric': {kk: vv for kk, vv in metric.items() if vv is not None},
            'metricType': 'all',
            'series': {}}


def _fmp_to_news(fmp_news_list):
    """FMP /news/stock → the frontend's news-card article array."""
    if not isinstance(fmp_news_list, list):
        return []
    out = []
    for i, item in enumerate(fmp_news_list):
        if not isinstance(item, dict): continue
        out.append({
            'category': 'company',
            'datetime': _iso_to_epoch(item.get('publishedDate') or item.get('publishedAt') or ''),
            'headline': item.get('title') or '',
            'id':       hash(item.get('url') or f'{i}') & 0x7FFFFFFF,
            'image':    item.get('image') or '',
            'related':  item.get('symbol', ''),
            'source':   item.get('site') or item.get('publisher') or '',
            'summary':  item.get('text') or item.get('snippet') or '',
            'url':      item.get('url') or '',
        })
    return out


def _fmp_to_recommendations(fmp_grades):
    """FMP /grades-consensus → the frontend's recommendation array.
    Returns a single-element array (current month) since FMP doesn't expose
    a clean monthly time series for free."""
    g = _first(fmp_grades)
    if not g:
        return []
    return [{
        'buy':         int(g.get('buy')        or g.get('Buy')        or 0),
        'hold':        int(g.get('hold')       or g.get('Hold')       or 0),
        'period':      datetime.utcnow().strftime('%Y-%m-%d'),
        'sell':        int(g.get('sell')       or g.get('Sell')       or 0),
        'strongBuy':   int(g.get('strongBuy')  or g.get('StrongBuy')  or 0),
        'strongSell':  int(g.get('strongSell') or g.get('StrongSell') or 0),
        'symbol':      g.get('symbol', ''),
    }]


def _fmp_to_candles(fmp_eod):
    """FMP /historical-price-eod → the {s,t,o,h,l,c,v} candle shape the chart
    renderers expect. Accepts either {historical:[...]} or [...] list response."""
    if isinstance(fmp_eod, dict):
        rows = fmp_eod.get('historical') or fmp_eod.get('data') or []
    else:
        rows = fmp_eod or []
    if not rows:
        return {'s': 'no_data'}
    # FMP returns newest first; reverse to oldest-first.
    rows = sorted(rows, key=lambda x: x.get('date', ''))
    ts, o, h, l, c, v = [], [], [], [], [], []
    for row in rows:
        d = row.get('date', '')
        if not d: continue
        try:
            ts.append(int(datetime.strptime(d[:10], '%Y-%m-%d').timestamp()))
        except Exception:
            continue
        o.append(row.get('open'))
        h.append(row.get('high'))
        l.append(row.get('low'))
        c.append(row.get('close'))
        v.append(row.get('volume'))
    return {'s': 'ok', 't': ts, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v}


# ── Composite endpoints ───────────────────────────────────────
def _candles_fmp(ticker, range_par='1mo'):
    """FMP /stable/historical-price-eod/full → standard {s,t,o,h,l,c,v} shape."""
    range_days = {
        '1d': 1, '5d': 5, '1mo': 30, '3mo': 90,
        '6mo': 183, '1y': 365, '2y': 730, '5y': 1825,
    }
    delta    = range_days.get(range_par, 183)
    now      = datetime.utcnow()
    to_str   = now.strftime('%Y-%m-%d')
    from_str = (now - timedelta(days=delta)).strftime('%Y-%m-%d')
    raw = (_fmp_get('/historical-price-eod/full', symbol=ticker, **{'from': from_str, 'to': to_str})
           or _fmp_get('/historical-price-eod/full', symbol=ticker)
           or _fmp_get('/historical-price-eod/light', symbol=ticker, **{'from': from_str, 'to': to_str}))
    return json_ok(_fmp_to_candles(raw))


def _fmp_fetch_candles_raw(ticker, days):
    """Internal helper used by snapshot fetching, trade chart context, and
    benchmark logic. Returns a list of dicts ordered OLDEST → NEWEST:
        [{date, open, high, low, close, volume}, ...]
    Empty list on failure."""
    now      = datetime.utcnow()
    to_str   = now.strftime('%Y-%m-%d')
    from_str = (now - timedelta(days=days)).strftime('%Y-%m-%d')
    raw = (_fmp_get('/historical-price-eod/full', symbol=ticker, **{'from': from_str, 'to': to_str})
           or _fmp_get('/historical-price-eod/full', symbol=ticker)
           or _fmp_get('/historical-price-eod/light', symbol=ticker, **{'from': from_str, 'to': to_str}))
    if not raw:
        return []
    rows = raw.get('historical') if isinstance(raw, dict) else raw
    if not rows:
        return []
    return sorted(rows, key=lambda x: x.get('date', ''))


def _earnings_history_build(ticker):
    """Build the last ~6 months of earnings reports for a ticker — actuals +
    estimates + surprise %. Cross-references FMP's earnings-historical endpoint
    with the earnings-calendar to align fiscal quarters with their actual report
    dates. Returns the list of report dicts, or None on failure (so the cache
    wrapper `_earnings_history_data` doesn't cache a failure). Don't call this
    directly — use `_earnings_history_data`, which caches the result.
    """
    try:
        today    = datetime.utcnow()
        to_date  = today.strftime('%Y-%m-%d')
        cal_from = (today - timedelta(days=365)).strftime('%Y-%m-%d')

        # FMP /earnings-historical → period/quarter/year/actual/estimate/surprisePercent
        raw = _fmp_get('/earnings', symbol=ticker, limit=12) \
              or _fmp_get('/earnings-historical', symbol=ticker, limit=12) \
              or _fmp_get('/historical/earning_calendar', symbol=ticker, limit=12) \
              or []
        hist = []
        for item in raw:
            if not isinstance(item, dict): continue
            actual = item.get('epsActual') if item.get('epsActual') is not None else item.get('actual')
            est    = item.get('epsEstimated') if item.get('epsEstimated') is not None else item.get('estimate')
            period = item.get('date') or item.get('period') or ''
            year, quarter = None, None
            if period and len(period) >= 7:
                try:
                    year    = int(period[:4])
                    month   = int(period[5:7])
                    quarter = (month - 1) // 3 + 1
                except Exception:
                    pass
            surprise_pct = item.get('surprisePercent') or item.get('surprisePercentage')
            if surprise_pct is None and actual is not None and est not in (None, 0):
                try: surprise_pct = (actual - est) / abs(est) * 100
                except Exception: surprise_pct = None
            hist.append({
                'period':          period,
                'quarter':         quarter,
                'year':            year,
                'actual':          actual,
                'estimate':        est,
                'surprisePercent': surprise_pct,
            })

        cal_raw = _fmp_get('/earnings-calendar', **{'from': cal_from, 'to': to_date, 'symbol': ticker}) or []
        cal = []
        for item in cal_raw:
            if not isinstance(item, dict): continue
            d = item.get('date') or ''
            if d and item.get('symbol', '').upper() == ticker.upper():
                period = item.get('fiscalDateEnding') or d
                year, quarter = None, None
                if period and len(period) >= 7:
                    try:
                        year    = int(period[:4])
                        month   = int(period[5:7])
                        quarter = (month - 1) // 3 + 1
                    except Exception:
                        pass
                cal.append({'date': d, 'quarter': quarter, 'year': year})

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

        return results
    except Exception as e:
        print(f'  [earnings-history] {e}')
        return None


def _earnings_history_data(ticker):
    """Cached entry point for the earnings-report list. Cached per ticker, reset at
    the end of each US/Eastern day — reports change only when a new quarter is
    reported, so a daily refresh is plenty (a new report shows within a day). Both
    the chart markers and the news summary read this, so they share one fetch.
    Always returns a list (never None)."""
    data = cache.get_or_fetch(f'earnings-history:{ticker}',
                              cache.seconds_until_eod_eastern(),
                              lambda: _earnings_history_build(ticker))
    return data or []


def _earnings_history(ticker):
    """Flask route adapter — wraps `_earnings_history_data` in a JSON response."""
    return json_ok(_earnings_history_data(ticker))


def _next_earnings_fmp(ticker):
    """Next scheduled earnings date for ONE ticker — powers the home page's
    'Earnings This Week' ticker-lookup box. The soonest report whose actuals
    aren't in yet (epsActual null), from /earnings — which, unlike
    /earnings-calendar, honours the symbol param (the calendar endpoint ignores
    it and returns a global feed). Cached per ticker, reset at end of each
    US/Eastern day (the schedule changes at most daily, like earnings history).
    Returns {symbol, date, epsEstimated, revenueEstimated}, or date=None when
    nothing upcoming is scheduled."""
    def build():
        rows = _fmp_get('/earnings', symbol=ticker, limit=24)
        if not isinstance(rows, list):
            return None                       # failed fetch — don't cache, retry
        today = datetime.utcnow().strftime('%Y-%m-%d')
        upcoming = sorted(
            (r for r in rows if isinstance(r, dict) and r.get('date')
             and r['date'] >= today and r.get('epsActual') is None),
            key=lambda r: r['date'])
        if not upcoming:
            return {'symbol': ticker, 'date': None}
        n = upcoming[0]
        return {'symbol': ticker, 'date': n['date'],
                'epsEstimated': n.get('epsEstimated'),
                'revenueEstimated': n.get('revenueEstimated')}
    data = cache.get_or_fetch(f'next-earnings:{ticker}',
                              cache.seconds_until_eod_eastern(), build)
    return json_ok(data or {'symbol': ticker, 'date': None})


def _recommendations_fmp(ticker):
    """Main-page Analyst Consensus: /grades-consensus translated to the
    recommendation shape the frontend reads. Cached keyed on the latest grade, so
    it refetches only when a new grade is published (a None fetch isn't cached)."""
    grades = cache.get_or_fetch(f'recommendations:{ticker}:{_latest_grade_tag(ticker)}',
                                _ANALYST_TTL,
                                lambda: _fmp_get('/grades-consensus', symbol=ticker))
    return json_ok(_fmp_to_recommendations(grades or []))


def _targets_fmp(ticker):
    """FMP /price-target-consensus → target dict the frontend renders. Cached keyed
    on the latest price target, so it refetches only when a new price target is
    published. Pass-through translator otherwise — map FMP field names to the names
    the frontend reads (targetConsensus vs targetMean, etc.)."""
    def _produce():
        obj = _first(_fmp_get('/price-target-consensus', symbol=ticker))
        if not obj:
            return None
        return {
            'targetMean':       obj.get('targetConsensus')   or obj.get('targetMean'),
            'targetHigh':       obj.get('targetHigh'),
            'targetLow':        obj.get('targetLow'),
            'targetMedian':     obj.get('targetMedian'),
            'numberOfAnalysts': obj.get('numberOfAnalysts')  or obj.get('analystCount'),
        }
    data = cache.get_or_fetch(f'targets:{ticker}:{_latest_pt_tag(ticker)}',
                              _ANALYST_TTL, _produce)
    return json_ok(data or {})


# Recent grades / price targets are cached keyed on the latest item (see
# _analyst_activity_fmp): a new grade or target rolls the key and forces a fresh
# fetch, which is immutable until then — hence a long TTL. ~180d safely exceeds
# any realistic gap between analyst updates.
_ANALYST_TTL = 180 * 24 * 3600


def _latest_grade_tag(ticker):
    """Identity tag for the most recent analyst grade — rolls when a new grade is
    published. Folded into cache keys so grade-derived data (main-page consensus,
    Recent Grades, Rating History) refetches exactly when a new grade appears.
    A tiny limit=1 probe, deduped by _fmp_get's 5s burst cache."""
    g = _first(_fmp_get('/grades', symbol=ticker, limit=1)) or {}
    return (f"{g.get('date','')}|"
            f"{g.get('gradingCompany') or g.get('analystCompany') or ''}|"
            f"{g.get('newGrade','')}")


def _latest_pt_tag(ticker):
    """Identity tag for the most recent price target — rolls when a new target is
    published. Companion to _latest_grade_tag for price-target-derived data."""
    t = _first(_fmp_get('/price-target-news', symbol=ticker, limit=1)) or {}
    return (f"{t.get('publishedDate') or t.get('newsPublishedDate') or ''}|"
            f"{t.get('analystName','')}|{t.get('priceTarget','')}")


def _analyst_activity_fmp(ticker):
    """Aggregate everything FMP exposes about analyst activity into one payload
    for the standalone Analyst Activity page. Pure pass-through translation —
    each FMP analyst endpoint maps to one key with field names normalised to
    the inconsistent aliases FMP uses across tiers. No derivation, no verdicts.

      • consensus          → /grades-consensus      (current buy/hold/sell tally)
      • priceTarget        → /price-target-consensus (high/low/mean/median)
      • priceTargetSummary → /price-target-summary   (counts + avg by period)
      • grades             → /grades                 (recent up/downgrade actions)
      • priceTargets       → /price-target-news       (recent per-analyst targets)
      • historical         → /grades-historical       (consensus time series)
    """
    # Cache tags (latest grade, latest price target). A new grade rolls grades_tag;
    # a new target rolls pt_tag. Every cached analyst section below keys off one or
    # both, so it refetches exactly when a relevant new item is published.
    grades_tag = _latest_grade_tag(ticker)
    pt_tag     = _latest_pt_tag(ticker)

    # Consensus (rating tally) — rolls on a new grade OR a new price target, so it
    # keys on both tags. (A None/empty fetch isn't cached, so it's retried.)
    def _fetch_consensus():
        row = _first(_fmp_get('/grades-consensus', symbol=ticker))
        return row if row else None
    consensus = cache.get_or_fetch(f'analyst:{ticker}:consensus:{grades_tag}|{pt_tag}',
                                   _ANALYST_TTL, _fetch_consensus) or {}

    # Price-target consensus block (the Avg/Range/Median/# Analysts tiles) — cached
    # keyed on the latest price target, so it rolls at the same time as Recent Price
    # Targets and the Price Target Summary (all three share pt_tag).
    def _fetch_pt_consensus():
        row = _first(_fmp_get('/price-target-consensus', symbol=ticker))
        return row if row else None
    pt = cache.get_or_fetch(f'analyst:{ticker}:ptconsensus:{pt_tag}',
                            _ANALYST_TTL, _fetch_pt_consensus) or {}

    # Price Target Summary — rolls whenever a new price target is released.
    def _fetch_summary():
        row = _first(_fmp_get('/price-target-summary', symbol=ticker))
        return row if row else None
    summary = cache.get_or_fetch(f'analyst:{ticker}:summary:{pt_tag}',
                                 _ANALYST_TTL, _fetch_summary) or {}

    # Recent Grades — cached until a new grade is published; refetched ENTIRELY
    # when grades_tag rolls (newest grade added, oldest beyond the 40-row limit
    # dropped). Stable and shared across workers in between.
    def _fetch_grades():
        out = []
        for item in (_fmp_get('/grades', symbol=ticker) or [])[:40]:
            if not isinstance(item, dict):
                continue
            out.append({
                'date':          item.get('date', ''),
                'company':       item.get('gradingCompany') or item.get('analystCompany') or '',
                'action':        item.get('action', ''),
                'previousGrade': item.get('previousGrade', ''),
                'newGrade':      item.get('newGrade', ''),
            })
        return out

    grades = cache.get_or_fetch(f'analyst:{ticker}:grades:{grades_tag}',
                                _ANALYST_TTL, _fetch_grades) or []

    # Recent Price Targets — rolled when a new target is released (pt_tag).
    def _fetch_targets():
        out = []
        for item in (_fmp_get('/price-target-news', symbol=ticker, limit=75) or [])[:75]:
            if not isinstance(item, dict):
                continue
            out.append({
                'date':            item.get('publishedDate') or item.get('newsPublishedDate') or '',
                'analystName':     item.get('analystName', ''),
                'analystCompany':  item.get('analystCompany', ''),
                'priceTarget':     item.get('priceTarget'),
                'priceWhenPosted': item.get('priceWhenPosted'),
                'newsTitle':       item.get('newsTitle', ''),
                'newsPublisher':   item.get('newsPublisher', ''),
                'newsURL':         item.get('newsURL', ''),
            })
        return out

    price_targets = cache.get_or_fetch(f'analyst:{ticker}:targets:{pt_tag}',
                                       _ANALYST_TTL, _fetch_targets) or []

    # Rating History (consensus time series) — rolls together with Recent Grades:
    # keyed on the SAME grades_tag, so a new grade refetches this too (a new grade
    # is exactly what moves the consensus history). No extra probe — it reuses the
    # grades probe's tag.
    def _fetch_history():
        out = []
        for item in (_fmp_get('/grades-historical', symbol=ticker, limit=12) or [])[:12]:
            if not isinstance(item, dict):
                continue
            out.append({
                'date':       item.get('date', ''),
                'strongBuy':  item.get('analystRatingsStrongBuy')  or item.get('strongBuy')  or 0,
                'buy':        item.get('analystRatingsBuy')        or item.get('buy')        or 0,
                'hold':       item.get('analystRatingsHold')       or item.get('hold')       or 0,
                'sell':       item.get('analystRatingsSell')       or item.get('sell')       or 0,
                'strongSell': item.get('analystRatingsStrongSell') or item.get('strongSell') or 0,
            })
        return out

    historical = cache.get_or_fetch(f'analyst:{ticker}:history:{grades_tag}',
                                    _ANALYST_TTL, _fetch_history) or []

    return json_ok({
        'symbol': ticker,
        'consensus': {
            'strongBuy':  int(consensus.get('strongBuy')  or 0),
            'buy':        int(consensus.get('buy')        or 0),
            'hold':       int(consensus.get('hold')       or 0),
            'sell':       int(consensus.get('sell')       or 0),
            'strongSell': int(consensus.get('strongSell') or 0),
            'consensus':  consensus.get('consensus') or '',
        },
        'priceTarget': {
            'targetMean':       pt.get('targetConsensus') or pt.get('targetMean'),
            'targetHigh':       pt.get('targetHigh'),
            'targetLow':        pt.get('targetLow'),
            'targetMedian':     pt.get('targetMedian'),
            'numberOfAnalysts': pt.get('numberOfAnalysts') or pt.get('analystCount'),
        },
        'priceTargetSummary': {
            'lastMonthCount':          summary.get('lastMonthCount')          or summary.get('lastMonth'),
            'lastMonthAvgPriceTarget': summary.get('lastMonthAvgPriceTarget'),
            'lastQuarterCount':          summary.get('lastQuarterCount')          or summary.get('lastQuarter'),
            'lastQuarterAvgPriceTarget': summary.get('lastQuarterAvgPriceTarget'),
            'lastYearCount':          summary.get('lastYearCount')          or summary.get('lastYear'),
            'lastYearAvgPriceTarget': summary.get('lastYearAvgPriceTarget'),
            'allTimeCount':          summary.get('allTimeCount')          or summary.get('allTime'),
            'allTimeAvgPriceTarget': summary.get('allTimeAvgPriceTarget'),
        },
        'grades':        grades,
        'priceTargets':  price_targets,
        'historical':    historical,
    })


def _institutional_data(ticker):
    """Build the institutional response the frontend renderer expects from FMP's
    institutional-ownership endpoints. Two buckets:
      • `ownership` bucket → aggregate ownership % + Top 10 Buys/Sells holder list
      • `holders` bucket   → flat row list used for Institutional Flow share aggregates
    Returns the dict, or None when FMP returned nothing (so the cache wrapper
    `_institutional_fmp` doesn't cache an empty result).
    """
    out = {'ownership': None, 'holders': None}

    # FMP's `symbol-positions-summary` requires both year AND quarter. 13F
    # filings lag ~45 days after quarter end, so the most-recent reliable
    # period is "the quarter BEFORE the current one". Try that, then walk
    # one quarter back twice in case filings aren't in yet.
    def _prior_quarters(n=3):
        """Yield (year, quarter) tuples starting from the most recent
        completed quarter, walking backward."""
        today  = datetime.utcnow()
        curr_q = (today.month - 1) // 3 + 1
        y, q = (today.year, curr_q - 1) if curr_q > 1 else (today.year - 1, 4)
        for _ in range(n):
            yield y, q
            if q == 1: y, q = y - 1, 4
            else:      q -= 1

    summary = None
    for y, q in _prior_quarters():
        summary = _fmp_get('/institutional-ownership/symbol-positions-summary',
                           symbol=ticker, year=y, quarter=q)
        if summary:
            break

    # Per-symbol holders list with deltas vs the prior quarter. FMP calls this
    # the "Filings Extract With Analytics By Holder API". Walk back through
    # quarters the same way as the summary to find one with data.
    holders = None
    for y, q in _prior_quarters():
        holders = _fmp_get('/institutional-ownership/extract-analytics/holder',
                           symbol=ticker, year=y, quarter=q, page=0, limit=100)
        if holders:
            break

    # Nothing from either endpoint → return None so the cache wrapper treats it as
    # a failed/empty fetch (retried next call) instead of caching an empty blob.
    if not summary and not holders:
        return None

    # Pull institutional ownership % and holder count.
    # IMPORTANT field semantics (per FMP docs):
    #   • `ownershipPercent`  = percentage (59.2821 means 59.28%) — the % we want
    #   • `investorsHolding`  = number of institutions holding the stock (4805) — the count
    # Don't confuse them: an earlier version mistakenly used investorsHolding as
    # the percentage, which produced "4805%" displays.
    summary_obj = _first(summary) or {}
    inst_pct_raw = (summary_obj.get('ownershipPercent')
                    or summary_obj.get('institutionalOwnershipPercent')
                    or summary_obj.get('institutionalOwnership'))
    inst_cnt = (summary_obj.get('investorsHolding')
                or summary_obj.get('institutionalHoldersCount')
                or summary_obj.get('numberOfInstitutionsHolding'))
    # Convert percentage (e.g. 59.28) → fraction (0.5928) for the breakdown shape.
    # Cap at 1.0 in case a tier reports overlapping fund + institutional positions
    # that aggregate above 100% (a real but display-distorting quirk of 13F data).
    if inst_pct_raw is None:
        inst_pct_norm = None
    elif inst_pct_raw > 1.5:
        inst_pct_norm = min(inst_pct_raw / 100.0, 1.0)
    else:
        inst_pct_norm = min(float(inst_pct_raw), 1.0)

    # Translate FMP holder rows → the institutionOwnership shape so the
    # Top 10 Buys / Sells panel can render. The frontend computes per-holder
    # share changes from `position.raw * pctChange.raw / (1 + pctChange.raw)`,
    # so we need to provide both fields in fractional form (0.05 = +5%).
    inst_ownership_list = []
    if isinstance(holders, list):
        for h in holders[:100]:
            if not isinstance(h, dict): continue
            pos = int(h.get('sharesNumber') or 0)
            if not pos: continue
            # FMP gives percentage points (e.g. -0.2831 = -0.28%); convert to fraction.
            pct_chg_raw = h.get('changeInSharesNumberPercentage')
            pct_chg = (pct_chg_raw / 100.0) if pct_chg_raw is not None else 0.0
            pct_held_raw = h.get('ownership')
            pct_held = (pct_held_raw / 100.0) if pct_held_raw is not None else 0.0
            inst_ownership_list.append({
                'organization':  h.get('investorName') or h.get('name', ''),
                'position':      {'raw': pos},
                'pctHeld':       {'raw': pct_held},
                'pctChange':     {'raw': pct_chg},
                'reportDate':    {'fmt': h.get('filingDate') or h.get('date', '')},
            })

    # Aggregate ownership breakdown.
    out['ownership'] = {'quoteSummary': {'result': [{
        'majorHoldersBreakdown': {
            'insidersPercentHeld':            {'raw': 0},
            'institutionsPercentHeld':        {'raw': inst_pct_norm if inst_pct_norm is not None else 0},
            'institutionsFloatPercentHeld':   {'raw': inst_pct_norm if inst_pct_norm is not None else 0},
            'institutionsCount':              {'raw': inst_cnt or 0},
        },
        'institutionOwnership': {'ownershipList': inst_ownership_list},
        'fundOwnership':        {'ownershipList': []},
    }]}}

    # Flat holder rows from FMP's extract-analytics/holder endpoint.
    if isinstance(holders, list) and holders:
        rows = []
        for h in holders[:100]:
            if not isinstance(h, dict): continue
            rows.append({
                'ownerName':     h.get('investorName') or h.get('name', ''),
                'sharesHeld':    int(h.get('sharesNumber')         or 0),
                'sharesChange':  int(h.get('changeInSharesNumber') or 0),
                'date':          h.get('filingDate') or h.get('date') or '',
                'marketValue':   h.get('marketValue') or 0,
                # Bonus fields FMP provides — useful if you want to surface them later.
                'changeInSharesPercent': h.get('changeInSharesNumberPercentage'),
                'ownershipPercent':      h.get('ownership'),
                'isNew':                 h.get('isNew', False),
                'isSoldOut':             h.get('isSoldOut', False),
            })
        out['holders'] = {'data': {'holdingsTransactions': {'table': {'rows': rows}}}}

    return out


def _institutional_fmp(ticker):
    """Main-page Institutional Activity section — the most-recent-quarter 13F
    summary + holders. Cached per ticker for 12h (`_INST_RECENT_TTL`, the same
    'recent quarter' tier the View Activity page uses), shared across workers, so
    the FMP quarter-walk doesn't rerun on every page load. No probe: the quarter is
    resolved inside `_institutional_data`; 12h comfortably catches late 13F filings
    and the quarterly roll. A None result (no data) isn't cached, so it's retried.
    (Key is versioned `:v2` — the bucket names changed from yahoo/nasdaq to
    ownership/holders, so pre-rename cached blobs must not be served.)"""
    data = cache.get_or_fetch(f'institutional-main:v2:{ticker}', _INST_RECENT_TTL,
                              lambda: _institutional_data(ticker))
    return json_ok(data or {'ownership': None, 'holders': None})


# Cache TTLs for the institutional-activity per-quarter data. Closed 13F
# quarters never change, so they're cached effectively forever; only the newest
# couple of quarters still receive late filings and need periodic refresh.
_INST_RECENT_QUARTERS = 2
_INST_RECENT_TTL      = 12 * 3600          # 12h — fallback when the probe is unavailable
_INST_IMMUTABLE_TTL   = 90 * 24 * 3600     # 90d — frozen once the filing-state tag is set


def _inst_quarter_tag(ticker, year, quarter):
    """Change-signal for a 13F quarter that's still receiving filings: the filer
    count + total shares/invested from the positions-summary. When a new
    institution files (or amends), this rolls — so the holder list refetches on
    the very next load instead of waiting for a blind TTL. Tiny single-row probe
    (5s burst-cached). Returns 'na' if the summary isn't available, so the caller
    can fall back to the time-based refresh."""
    s = _first(_fmp_get('/institutional-ownership/symbol-positions-summary',
                        symbol=ticker, year=year, quarter=quarter)) or {}
    count = (s.get('investorsHolding') or s.get('institutionalHoldersCount')
             or s.get('numberOfInstitutionsHolding'))
    size  = s.get('numberOf13Fshares') or s.get('totalInvested')
    if count is None and size is None:
        return 'na'
    return f'{count}|{size}'


def _institutional_activity_stream(ticker, num_quarters=40):
    """Data layer for the standalone Institutional Activity page (reached from
    the View Activity button), as a GENERATOR so the loader can show TRUE
    per-quarter progress on a cold cache build. Walks back up to `num_quarters`
    completed 13F quarters of FMP's extract-analytics/holder endpoint, then pivots
    the per-quarter holder rows into per-holder time series.

    Yields, in order:
      • `{'progress': {'loaded': i, 'total': n}}` — once before the first fetch
        (loaded 0) and once after EACH quarter resolves. On a cold load these
        arrive one heavy fetch apart (so the bar steps per period); on a warm
        load they burst out near-instantly (so the bar just accelerates).
      • `{'data': <payload>}` — always LAST. The payload surfaces:
          – `quarters`            — period axis (oldest → newest) for the charts
          – `recentTransactions`  — the most recent quarter's holder changes
          – `holders`             — one entry per institution (keyed by CIK), each
                                    carrying its latest snapshot, a full `history`
                                    array (oldest → newest), and an `isMajor` flag
                                    (ownership > 5%).
          – `unavailableQuarters` — quarters whose fetch FAILED (vs. legit-empty).

    The progress travels on the response stream itself, so this needs no Redis
    and works identically in single-threaded dev and multi-worker prod.

    Ownership figures stay in percentage points (8.5 == 8.5%), matching FMP's
    `ownership` / `changeInSharesNumberPercentage` fields, so the frontend can
    render them without rescaling.
    """
    # Most-recent completed quarter, walking backward. 13F filings lag ~45 days
    # after quarter end, so we start one quarter back — same logic the simpler
    # `_institutional_fmp` uses for its single-quarter snapshot.
    def _prior_quarters(n):
        today  = datetime.utcnow()
        curr_q = (today.month - 1) // 3 + 1
        y, q = (today.year, curr_q - 1) if curr_q > 1 else (today.year - 1, 4)
        for _ in range(n):
            yield y, q
            if q == 1: y, q = y - 1, 4
            else:      q -= 1

    periods = list(_prior_quarters(num_quarters))   # newest → oldest

    # Fetch each quarter through the shared Redis cache (cache.get_or_fetch).
    # A closed 13F quarter is IMMUTABLE, so once fetched it's cached ~forever and
    # never costs an FMP call again — across every user and every worker.
    #
    # The newest 2 quarters still receive late filings, so they're PROBE-KEYED on
    # the filing state (institution count + size): a new filing rolls the tag, so
    # the holder list refetches on the very next load and the user sees new data
    # immediately — no waiting for a blind TTL. If the probe is unavailable we
    # fall back to the 12h refresh, so it's never worse than before. With Redis
    # warm and no new filings, a page load costs only the 2 tiny probes.
    #
    # Calls stay SEQUENTIAL: extract-analytics/holder is heavy, and firing 4-8
    # at once inflates FMP's per-call latency ~10x from server-side contention
    # (measured), which is what pushed the slowest straggler past the read
    # timeout. Serial requests don't contend; the 2 retries mop up the rare
    # stuck quarter so every period loads instead of being silently dropped.
    # Emit the total up front (loaded 0) so the loader shows "0 of N" before the
    # first heavy fetch; each iteration then yields one tick as its rows resolve.
    yield {'progress': {'loaded': 0, 'total': len(periods)}}

    # Fetch symbol-positions-summary for every period through the shared Redis
    # cache. Used for BOTH the Historical Put/Call chart (totalPuts/totalCalls per
    # quarter) AND the Overview tiles (totalShares + putCallRatio of the newest
    # non-empty quarter). These are tiny probes (one small endpoint per quarter);
    # closed quarters are cached immutably, the 2 recent quarters use the 12h
    # _INST_RECENT_TTL (same tiers as the holder snapshots). Runs BEFORE the heavy
    # holder loop so the data is ready when we build the quarters list.
    summary_by_period = {}
    for i, (y, q) in enumerate(periods):
        s_key = (f'instsum:{ticker}:{y}Q{q}'
                 if i >= _INST_RECENT_QUARTERS
                 else f'instsum:{ticker}:{y}Q{q}:recent')
        s_ttl = _INST_IMMUTABLE_TTL if i >= _INST_RECENT_QUARTERS else _INST_RECENT_TTL
        s = cache.get_or_fetch(
            s_key, s_ttl,
            lambda y=y, q=q: _fmp_get('/institutional-ownership/symbol-positions-summary',
                                      symbol=ticker, year=y, quarter=q))
        summary_by_period[(y, q)] = _first(s) or {} if s else {}

    # Overview tiles read the newest non-empty quarter's summary (periods are
    # newest → oldest). Derived from the cached map above — no extra fetch.
    _summary_obj = next((summary_by_period[p] for p in periods if summary_by_period.get(p)), {})

    results = {}
    failed_periods = []     # quarters whose holder fetch FAILED (not legit-empty)
    for i, period in enumerate(periods):
        y, q = period
        is_recent = i < _INST_RECENT_QUARTERS
        if is_recent:
            tag = _inst_quarter_tag(ticker, y, q)
            if tag == 'na':                                  # probe unavailable → 12h fallback
                key, ttl = f'instholder:{ticker}:{y}Q{q}', _INST_RECENT_TTL
            else:                                            # rolls on a new/amended filing
                key, ttl = f'instholder:{ticker}:{y}Q{q}:{tag}', _INST_IMMUTABLE_TTL
        else:                                                # closed quarter → frozen
            key, ttl = f'instholder:{ticker}:{y}Q{q}', _INST_IMMUTABLE_TTL
        raw = cache.get_or_fetch(
            key, ttl,
            lambda y=y, q=q: _fmp_get('/institutional-ownership/extract-analytics/holder',
                                      symbol=ticker, year=y, quarter=q, page=0, limit=100,
                                      _retries=2))
        # `get_or_fetch` returns None ONLY when the producer (_fmp_get) failed —
        # a timeout, non-200, or the per-minute budget gate. A legit-empty quarter
        # (200 + []) comes back as [] and gets cached. So `raw is None` cleanly
        # separates "fetch failed → show a gap" from "no holders filed that
        # quarter" (which is normal for pre-coverage quarters, not a gap).
        failed = raw is None
        rows = raw if isinstance(raw, list) else []

        # Last-good fallback for the volatile RECENT quarters. Their probe-keyed
        # cache key rolls on every new/amended 13F filing (and can flap to the
        # untagged key on a transient probe miss), each time forcing a COLD
        # re-fetch of the heavy holder endpoint. If that re-fetch transiently
        # fails (read timeout, 429, or the shared per-minute FMP budget), the
        # quarter would otherwise vanish from the response — the newest quarter
        # "blinking" in and out between page loads. So we keep a stable
        # per-quarter 'last good' snapshot under a fixed key: refresh it on every
        # NON-EMPTY result, and fall back to it when a fetch comes back empty, so
        # the quarter persists once it has ever loaded (failures never clobber
        # it). Closed quarters are already frozen, so they need none of this.
        if is_recent:
            last_key = f'instholder:{ticker}:{y}Q{q}:last'
            if rows:
                cache.put(last_key, rows, _INST_IMMUTABLE_TTL)
            else:
                recovered = cache.peek(last_key) or []
                if recovered:
                    rows   = recovered
                    failed = False      # served the stable last-good copy → no gap

        results[period] = rows
        if failed:
            failed_periods.append((y, q))
        yield {'progress': {'loaded': i + 1, 'total': len(periods)}}

    _QEND = {1: '03-31', 2: '06-30', 3: '09-30', 4: '12-31'}
    def _qlabel(y, q): return f'Q{q} {y}'
    def _qdate(y, q, row_date):
        # Prefer the row's reported period-end date; fall back to the calendar
        # quarter-end so the time-series chart always has a valid x value.
        d = (row_date or '')[:10]
        return d if len(d) == 10 else f'{y}-{_QEND[q]}'

    quarters       = []
    holders_by_cik = {}
    # Walk newest → oldest so each holder's "latest snapshot" is set on first hit.
    for period in periods:
        y, q = period
        rows = results.get(period) or []
        if not rows:
            continue
        s_obj = summary_by_period.get((y, q)) or {}
        quarters.append({'year': y, 'quarter': q, 'label': _qlabel(y, q),
                         'date':       _qdate(y, q, (_first(rows) or {}).get('date')),
                         'totalPuts':  s_obj.get('totalPuts'),
                         'totalCalls': s_obj.get('totalCalls')})
        for h in rows:
            if not isinstance(h, dict):
                continue
            cik  = str(h.get('cik') or h.get('investorName') or '').strip()
            name = h.get('investorName') or h.get('name') or ''
            if not cik or not name:
                continue
            shares     = int(h.get('sharesNumber')       or 0)
            chg_shares = int(h.get('changeInSharesNumber') or 0)
            ownership  = h.get('ownership')                          # percentage points
            chg_pct    = h.get('changeInSharesNumberPercentage')
            value      = h.get('marketValue') or 0
            row_date   = _qdate(y, q, h.get('date'))
            is_new     = bool(h.get('isNew'))
            is_sold    = bool(h.get('isSoldOut'))
            entry = {
                'period': _qlabel(y, q), 'date': row_date,
                'shares': shares, 'ownership': ownership,
                'sharesChange': chg_shares, 'changePct': chg_pct,
                'value': value, 'isNew': is_new, 'isSoldOut': is_sold,
            }
            rec = holders_by_cik.get(cik)
            if rec is None:
                rec = holders_by_cik[cik] = {
                    'cik': cik, 'name': name,
                    # Latest snapshot — captured the first time we see the CIK,
                    # which (because we iterate newest → oldest) is the newest quarter.
                    'shares': shares, 'ownership': ownership,
                    'sharesChange': chg_shares, 'changePct': chg_pct,
                    'value': value, 'date': row_date,
                    'isNew': is_new, 'isSoldOut': is_sold,
                    'isMajor': (ownership is not None and ownership > 5.0),
                    'history': [],
                }
            rec['history'].append(entry)

    # The charts and tables read oldest → newest.
    quarters.reverse()
    for rec in holders_by_cik.values():
        rec['history'].reverse()

    holders = sorted(holders_by_cik.values(),
                     key=lambda r: (r.get('ownership') or 0), reverse=True)

    # Recent transactions = the latest quarter's rows that actually moved.
    recent = []
    if quarters:
        latest_label = quarters[-1]['label']
        for rec in holders:
            h0 = next((e for e in rec['history'] if e['period'] == latest_label), None)
            if not h0:
                continue
            if   h0['isSoldOut']:               ttype = 'exit'
            elif h0['isNew']:                   ttype = 'new'
            elif (h0['sharesChange'] or 0) > 0: ttype = 'buy'
            elif (h0['sharesChange'] or 0) < 0: ttype = 'sell'
            else:                               continue   # unchanged → not a transaction
            recent.append({
                'name': rec['name'], 'cik': rec['cik'],
                'shares': h0['shares'], 'sharesChange': h0['sharesChange'],
                'changePct': h0['changePct'], 'ownership': h0['ownership'],
                'value': h0['value'], 'date': h0['date'], 'type': ttype,
            })
        recent.sort(key=lambda r: abs(r.get('sharesChange') or 0), reverse=True)

    # Quarters whose holder fetch FAILED (vs. legitimately empty) — surfaced so
    # the frontend can break the line into a visible gap and show a "data
    # unavailable, reload" notice, instead of silently closing ranks. Oldest →
    # newest, matching `quarters`. The date is the calendar quarter-end (we have
    # no reported period-end for a quarter that never loaded), which places the
    # gap at the right spot on the chart's time axis.
    unavailable = [{'year': y, 'quarter': q, 'label': _qlabel(y, q),
                    'date': _qdate(y, q, None)}
                   for (y, q) in reversed(failed_periods)]

    yield {'data': {
        'ticker':              ticker,
        'asOf':                quarters[-1]['date'] if quarters else '',
        'quarters':            quarters,
        'recentTransactions':  recent,
        'holders':             holders,
        'unavailableQuarters': unavailable,
        'totalShares':         _summary_obj.get('numberOf13Fshares'),
        'putCallRatio':        _summary_obj.get('putCallRatio'),
    }}


def _institutional_activity_fmp(ticker, num_quarters=40):
    """Non-streaming wrapper around `_institutional_activity_stream`: drains the
    generator (ignoring the progress ticks) and returns the final payload as a
    plain JSON Response. Kept so the data is reachable without the streaming
    machinery (e.g. for any non-streaming caller)."""
    payload = {}
    for msg in _institutional_activity_stream(ticker, num_quarters):
        if 'data' in msg:
            payload = msg['data']
    return json_ok(payload)


# Statement data for a single reported period is immutable, so it's cached long;
# a new filing rolls the period-tag in the cache key (see _fundamentals_fmp) and
# forces a complete fresh fetch. 180d comfortably exceeds the ~90d reporting
# cadence, so the current period never expires before the next filing replaces it.
_FUNDAMENTALS_TTL = 180 * 24 * 3600


def _fundamentals_fmp(ticker, max_annual=None, max_quarter=None):
    """Comprehensive fundamentals for the View Fundamentals page. Pulls
    every relevant FMP endpoint in parallel and returns the raw shapes so
    the frontend can pick which fields to surface. Endpoints that 404 on
    the user's tier fall back to None — the frontend handles missing
    sections cleanly.

    `max_annual` / `max_quarter`, when set, truncate the statement lists to
    that many most-recent periods (FMP returns newest-first). Plan-agnostic
    here — the routes adapter passes the free-plan limits; pro passes neither.

    Each parallel call still goes through `_fmp_get`, so the TTL cache
    de-duplicates anything (profile, ratios-ttm, key-metrics-ttm) that the
    main research page already fetched within the last 5 seconds.
    """
    # (key in response, FMP path, query params). Order doesn't matter — all
    # fire in parallel; the order here is just for code readability.
    paths = [
        ('profile',           '/profile',                   {'symbol': ticker}),
        ('income_annual',     '/income-statement',          {'symbol': ticker, 'period': 'annual',  'limit': 40}),
        ('income_quarter',    '/income-statement',          {'symbol': ticker, 'period': 'quarter', 'limit': 120}),
        ('balance_annual',    '/balance-sheet-statement',   {'symbol': ticker, 'period': 'annual',  'limit': 40}),
        ('balance_quarter',   '/balance-sheet-statement',   {'symbol': ticker, 'period': 'quarter', 'limit': 120}),
        ('cashflow_annual',   '/cash-flow-statement',       {'symbol': ticker, 'period': 'annual',  'limit': 40}),
        ('cashflow_quarter',  '/cash-flow-statement',       {'symbol': ticker, 'period': 'quarter', 'limit': 120}),
        ('key_metrics_ttm',   '/key-metrics-ttm',           {'symbol': ticker}),
        ('ratios_ttm',        '/ratios-ttm',                {'symbol': ticker}),
        ('financial_growth',  '/financial-growth',          {'symbol': ticker, 'period': 'annual', 'limit': 40}),
        ('enterprise_values', '/enterprise-values',         {'symbol': ticker, 'limit': 5}),
        ('dividends',         '/dividends',                 {'symbol': ticker, 'limit': 20}),
        ('splits',            '/splits',                    {'symbol': ticker, 'limit': 10}),
        ('executives',        '/key-executives',            {'symbol': ticker}),
        # /insider-trading/latest IGNORES the symbol param (it's a global feed);
        # /insider-trading/search is the per-symbol endpoint. The frontend
        # filters this to open-market purchases/sales and shows the most recent.
        ('insider_trading',   '/insider-trading/search',    {'symbol': ticker, 'page': 0, 'limit': 100}),
    ]

    # The financial statements + YoY growth change only when a new quarterly or
    # annual report is filed, so they're cached per REPORTED PERIOD rather than on
    # a timer. We probe the latest income-statement period date and fold it into
    # each statement's cache key: while the date is unchanged the statements are
    # served straight from cache; when a new period is filed the date rolls, every
    # statement key changes, the cache misses, and each statement is refetched
    # ENTIRELY from FMP (the old period's cached data is never reused or merged).
    # The probe goes through _fmp_get directly, so only its 5s burst-cache applies
    # — a genuinely new period is detected promptly, not on a daily delay.
    _PERIOD_KEYED = {
        'income_annual',  'income_quarter',
        'balance_annual', 'balance_quarter',
        'cashflow_annual', 'cashflow_quarter',
        'financial_growth',
    }
    # Insider filings, dividends, splits, and the executive roster change
    # irregularly but not intraday, so a plain end-of-Eastern-day refresh is the
    # right granularity. (profile + the TTM metric blocks are intentionally left
    # live below so they're always fresh.)
    _DAILY_KEYED = {'insider_trading', 'executives', 'splits', 'dividends'}

    probe      = _first(_fmp_get('/income-statement', symbol=ticker, period='quarter', limit=1))
    period_tag = (probe or {}).get('date') or 'na'
    daily_ttl  = cache.seconds_until_eod_eastern()

    out = {}
    # Wrap _fmp_get in a per-call lambda so we capture path/params correctly at
    # submission time (avoids the classic late-binding-in-loop bug). Period-keyed
    # statements and daily-keyed lists route through cache.get_or_fetch; the rest
    # (profile, key-metrics-ttm, ratios-ttm, enterprise-values) hit FMP live every
    # time so they're always fresh.
    def _call(key, path, params):
        producer = lambda: _fmp_get(path, **params)
        if key in _PERIOD_KEYED:
            return cache.get_or_fetch(f'fundamentals:{ticker}:{key}:{period_tag}',
                                      _FUNDAMENTALS_TTL, producer)
        if key in _DAILY_KEYED:
            return cache.get_or_fetch(f'fundamentals:{ticker}:{key}', daily_ttl, producer)
        return producer()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futures = {key: ex.submit(_call, key, path, params) for key, path, params in paths}
        for key, fut in futures.items():
            try:
                out[key] = fut.result()
            except Exception as e:
                print(f'  [fundamentals/{ticker}] {key} failed: {e}')
                out[key] = None

    # Full data is fetched + cached above; the truncation is a per-request view
    # (so free and pro share one cache). Lists are newest-first, so [:n] keeps
    # the most recent n periods.
    if max_annual is not None:
        for k in ('income_annual', 'balance_annual', 'cashflow_annual', 'financial_growth'):
            if isinstance(out.get(k), list):
                out[k] = out[k][:max_annual]
    if max_quarter is not None:
        for k in ('income_quarter', 'balance_quarter', 'cashflow_quarter'):
            if isinstance(out.get(k), list):
                out[k] = out[k][:max_quarter]

    return json_ok(out)


# /insider-trading/search returns at most 100 rows/page, so 10 pages = up to
# 1000 raw filings scanned per ticker before we filter down to open-market trades.
_INSIDER_MAX_PAGES = 10


def _is_open_market_insider_txn(row):
    """True only for genuine open-market purchases (SEC code P) and sales (S).
    The transaction code is the first letter of `transactionType` (e.g.
    'P-Purchase', 'S-Sale', 'A-Award', 'M-Exercise', 'F-Tax', 'G-Gift'). Awards,
    option exercises, tax-withholding, gifts, etc. are excluded. Mirrors the
    frontend `_insiderTxnKind`."""
    t = (row.get('transactionType') or '').strip().lower()
    return t.startswith('p-') or t.startswith('s-') or 'purchase' in t or 'sale' in t


def _insider_activity_data(ticker):
    """Uncached producer for the Insider Activity page. Paginates
    /insider-trading/search for ONE symbol (the /latest endpoint ignores the
    symbol param entirely — it's a global feed), scanning up to
    _INSIDER_MAX_PAGES × 100 raw filings, then returns ONLY the open-market
    purchases and sales, newest first.

    Returns None (a cache-skipping "failure") only when the very first page
    fails outright; an empty result for a ticker with no qualifying trades is a
    valid [] and gets cached normally."""
    rows = []
    for page in range(_INSIDER_MAX_PAGES):
        batch = _fmp_get('/insider-trading/search', symbol=ticker, page=page, limit=100)
        if batch is None:
            if page == 0:
                return None        # hard failure on first page → don't cache
            break                  # a later page failed → keep what we have
        if not batch:
            break                  # empty page → no more data
        rows.extend(batch)
        if len(batch) < 100:
            break                  # short page → last page reached
    trades = [r for r in rows if _is_open_market_insider_txn(r)]
    trades.sort(key=lambda r: (r.get('transactionDate') or r.get('filingDate') or ''),
                reverse=True)
    return trades


def _insider_activity_fmp(ticker):
    """Full open-market insider purchase/sale history for the dedicated Insider
    Activity page. Filtered (P/S only) and sorted newest-first server-side, then
    cached to end-of-Eastern-day (same cadence as the fundamentals bundle's
    insider_trading slice)."""
    daily_ttl = cache.seconds_until_eod_eastern()
    data = cache.get_or_fetch(
        f'insider_activity:{ticker}',
        daily_ttl,
        lambda: _insider_activity_data(ticker),
    )
    return json_ok({'insider_trading': data or []})


def _earnings_transcript_data(ticker):
    """Return {date, period, year, content} for the latest earnings-call
    transcript, or None when the ticker has no transcript on this tier.

    Internal helper — callers that need a Flask response use
    `_earnings_transcript_fmp`; callers that need to enrich the payload
    (e.g. adding a Claude summary) call this directly.
    """
    dates = _fmp_get('/earning-call-transcript-dates', symbol=ticker) or []
    if not dates:
        return None

    # FMP returns newest-first, but sort defensively so a reordered response
    # can't surface a stale call.
    def _recency(d):
        return (d.get('fiscalYear') or d.get('year') or 0, d.get('quarter') or 0)

    latest  = max(dates, key=_recency)
    year    = latest.get('fiscalYear') or latest.get('year')
    quarter = latest.get('quarter')
    if not (year and quarter):
        return None

    row     = _first(_fmp_get('/earning-call-transcript',
                               symbol=ticker, year=year, quarter=quarter)) or {}
    content = (row.get('content') or '').strip()
    if not content:
        return None

    return {
        'date':    row.get('date') or latest.get('date'),
        'period':  row.get('period') or f'Q{quarter}',
        'year':    row.get('year') or year,
        'content': content,
    }


def _earnings_transcript_fmp(ticker):
    """Flask wrapper around `_earnings_transcript_data`. Returns
    `{transcript: {...}}` or `{transcript: None}` as a JSON response."""
    return json_ok({'transcript': _earnings_transcript_data(ticker)})


# ── Universal search (stocks / ETFs / mutual funds / institutions) ──
# The search bar matches more than stock tickers now. Symbol-type results come
# from FMP's /search-symbol + /search-name; institutions come from a name→CIK
# index built out of the 13F latest-filings feed (FMP has no institution name
# search on this tier, but every active manager files within ~45 days of each
# quarter end, so one quarter's worth of the feed enumerates virtually all of
# them).

# /etf-list is a single ~14k-row call whose content barely changes — cache it in
# Redis for 3 days, plus a process-local daily memo so a no-Redis dev setup
# doesn't refetch it on every keystroke. (The memo follows the per-feature
# module-level-dict convention, like _FMP_CACHE.)
_ETF_SET_TTL       = 3 * 24 * 3600
_ETF_SET_MEMO      = {'ts': 0.0, 'set': None}
_ETF_SET_MEMO_TTL  = 24 * 3600

# US mutual funds are 5-letter symbols ending in X (NASDAQ convention). FMP has
# no fund list endpoint on this tier, so classification falls back to this; a
# miss is harmless because the page loader re-checks profile.isFund anyway.
_FUND_SYMBOL_RE = re.compile(r'^[A-Z]{4}X$')


def _etf_symbol_set():
    """Set of every ETF symbol, used to tag search results as 'etf'."""
    now  = time.monotonic()
    memo = _ETF_SET_MEMO
    if memo['set'] is not None and now - memo['ts'] < _ETF_SET_MEMO_TTL:
        return memo['set']
    rows = cache.get_or_fetch('etf-symbol-list', _ETF_SET_TTL,
                              lambda: _fmp_get('/etf-list', _timeout=20))
    s = {r.get('symbol') for r in (rows or [])
         if isinstance(r, dict) and r.get('symbol')}
    if s:
        memo['set'], memo['ts'] = s, now
    return s


_INST_INDEX_TTL      = 3 * 24 * 3600
_INST_INDEX_MEMO     = {'ts': 0.0, 'list': None}
_INST_INDEX_MEMO_TTL = 24 * 3600
_INST_INDEX_PAGES    = 20          # × 1000 rows ≈ one quarter of 13F filings


def _institution_index_build():
    """Build the {cik, name} index from the latest-filings feed, newest first,
    deduped by CIK. Only 13F-HR (holdings report) filers are indexed: 13F-NT
    "notice" filers (e.g. the foreign BlackRock subsidiaries) report their
    holdings under a parent entity, so FMP's per-CIK analytics endpoints have
    nothing for them and their institution page would always come up empty.
    Returns None when the very first page fails (so the cache wrapper retries
    instead of caching an empty index).

    The pages are fetched in PARALLEL (a cold build is otherwise ~20 sequential
    fetches ≈ 20s, which the first /api/search blocks on); results are then
    walked in page order so the page-0-failure and short-page stop conditions
    behave exactly as the old sequential loop did. 20 calls is well under the
    shared per-minute FMP budget, and the build runs rarely (3-day cache)."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=_INST_INDEX_PAGES) as ex:
        batches = list(ex.map(
            lambda p: _fmp_get('/institutional-ownership/latest',
                               page=p, limit=1000, _timeout=20, _retries=1),
            range(_INST_INDEX_PAGES)))
    seen = {}
    for page, batch in enumerate(batches):
        if batch is None:
            if page == 0:
                return None
            break                       # later page failed → keep what we have
        if not batch:
            break
        for row in batch:
            if not isinstance(row, dict):
                continue
            if (row.get('formType') or '').upper().startswith('13F-NT'):
                continue                # notice filing — no holdings of its own
            cik  = (row.get('cik') or '').strip()
            name = (row.get('name') or '').strip()
            if not cik or not name or cik in seen:
                continue
            seen[cik] = {'cik': cik, 'name': name,
                         'filingDate': (row.get('filingDate') or '')[:10]}
        if len(batch) < 1000:
            break
    return sorted(seen.values(), key=lambda r: r['name'])


def _institution_index():
    """Cached entry point for the institution name index (Redis 3d + a
    process-local daily memo, same two-tier pattern as _etf_symbol_set)."""
    now  = time.monotonic()
    memo = _INST_INDEX_MEMO
    if memo['list'] is not None and now - memo['ts'] < _INST_INDEX_MEMO_TTL:
        return memo['list']
    # Key versioned (:hr) so indexes cached before the 13F-NT filter shipped
    # don't keep serving dead notice-filer entries for up to 3 days.
    rows = cache.get_or_fetch('inst-name-index:hr', _INST_INDEX_TTL,
                              _institution_index_build) or []
    if rows:
        memo['list'], memo['ts'] = rows, now
    return rows


_INST_OK_TTL = 3 * 24 * 3600


def _institution_has_data(cik):
    """True when FMP's per-CIK 13F analytics actually cover this filer. A small
    slice (~1%) of the filers in the latest-filings feed have no processed data
    on ANY institutional endpoint (e.g. operating companies like Chevron filing
    13F for treasury holdings) — their institution page can never load, so the
    search dropdown hides them. The verdict is a tiny /dates probe cached 3
    days; a FAILED probe (None) is not cached and the filer is kept (fail open
    — never let a transient FMP error empty the Institutions group)."""
    def probe():
        d = _fmp_get('/institutional-ownership/dates', cik=cik)
        return None if d is None else bool(d)
    return cache.get_or_fetch(f'instok:{cik}', _INST_OK_TTL, probe) is not False


def _search_institutions(query, limit=8):
    """Case-insensitive substring match over the institution index; earlier
    match position ranks first (prefix matches beat mid-name matches). Hits are
    then verified loadable via _institution_has_data (parallel, cached)."""
    q = query.strip().upper()
    if len(q) < 2:
        return []
    hits = []
    for r in _institution_index():
        pos = r['name'].upper().find(q)
        if pos >= 0:
            hits.append((pos, r))
    hits.sort(key=lambda t: (t[0], t[1]['name']))
    # Probe a few extra so a hidden dead filer doesn't shrink the group below
    # `limit` when more real matches exist.
    candidates = [r for _, r in hits[:limit + 4]]
    if not candidates:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        keep = list(ex.map(lambda r: _institution_has_data(r['cik']), candidates))
    return [r for r, k in zip(candidates, keep) if k][:limit]


# ── Sector name matching (universal search + /api/sector validation) ──
# The 11 GICS sectors (config.FMP_SECTORS) are searchable like any other asset.
# Common shorthands map to the canonical FMP name so "tech" / "financials" /
# "biotech" still resolve. Keys are lowercase; values must be in FMP_SECTORS.
_SECTOR_ALIASES = {
    'tech': 'Technology', 'it': 'Technology', 'information technology': 'Technology',
    'health': 'Healthcare', 'health care': 'Healthcare', 'biotech': 'Healthcare',
    'pharma': 'Healthcare', 'medical': 'Healthcare',
    'financial': 'Financial Services', 'financials': 'Financial Services',
    'finance': 'Financial Services', 'banks': 'Financial Services',
    'consumer discretionary': 'Consumer Cyclical', 'discretionary': 'Consumer Cyclical',
    'consumer staples': 'Consumer Defensive', 'staples': 'Consumer Defensive',
    'industrial': 'Industrials', 'oil': 'Energy', 'gas': 'Energy',
    'utility': 'Utilities', 'realestate': 'Real Estate', 'reit': 'Real Estate',
    'reits': 'Real Estate', 'communications': 'Communication Services',
    'communication': 'Communication Services', 'telecom': 'Communication Services',
    'media': 'Communication Services', 'materials': 'Basic Materials',
    'mining': 'Basic Materials', 'commodities': 'Basic Materials',
}


def canonical_sector(name):
    """Resolve free text to one of the 11 canonical FMP sectors, or None.
    Matches the exact sector name, a known alias, or a unique prefix
    (case-insensitive). Used by /api/sector to validate the ?name= param and by
    the search bar to classify a typed query."""
    s = (name or '').strip().lower()
    if not s:
        return None
    for sec in FMP_SECTORS:
        if sec.lower() == s:
            return sec
    if s in _SECTOR_ALIASES:
        return _SECTOR_ALIASES[s]
    prefixed = [sec for sec in FMP_SECTORS if sec.lower().startswith(s)]
    return prefixed[0] if len(prefixed) == 1 else None


def _search_sectors(query):
    """Sectors whose name (any word) or a known alias starts with the query —
    shaped for the search dropdown's 'Sectors' group. Word-PREFIX, not substring-
    anywhere, so "te" surfaces Technology, not Real Estate / Basic Materials."""
    s = (query or '').strip().lower()
    if len(s) < 2:
        return []
    hits = []
    for sec in FMP_SECTORS:
        if any(w.startswith(s) for w in sec.lower().split()):
            hits.append(sec)
    # Pull in alias matches (e.g. "tech", "financials", "biotech") not caught
    # by the sector name itself.
    for alias, sec in _SECTOR_ALIASES.items():
        if alias.startswith(s) and sec not in hits:
            hits.append(sec)
    return [{'name': sec, 'type': 'sector'} for sec in hits[:4]]


def _search_fmp(query):
    """GET /api/search?q= — unified search bar backend. Returns
      • securities   — stocks / ETFs / mutual funds from FMP symbol+name search,
                       deduped and tagged with `type` ('stock' | 'etf' | 'fund')
      • institutions — 13F managers from the name index, tagged 'institution'
      • sectors      — matching GICS sectors, tagged 'sector'
    The `type` tag drives the dropdown grouping only; the page loader re-checks
    profile.isEtf / profile.isFund on selection, so a mistag self-corrects."""
    q = (query or '').strip()
    if not q:
        return json_ok({'securities': [], 'institutions': [], 'sectors': []})

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        f_sym  = ex.submit(_fmp_get, '/search-symbol', query=q, limit=10)
        f_name = ex.submit(_fmp_get, '/search-name',   query=q, limit=10)
        f_etfs = ex.submit(_etf_symbol_set)
        f_inst = ex.submit(_search_institutions, q)

    etf_set = set()
    institutions = []
    try:
        etf_set = f_etfs.result()
    except Exception as e:
        print(f'  [search] etf set failed: {e}')
    try:
        institutions = f_inst.result()
    except Exception as e:
        print(f'  [search] institution search failed: {e}')

    securities, seen = [], set()
    qu = q.upper()
    for fut in (f_sym, f_name):          # symbol matches rank above name matches
        try:
            rows = fut.result() or []
        except Exception:
            rows = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            sym = (r.get('symbol') or '').strip().upper()
            exch = (r.get('exchange') or r.get('exchangeShortName') or '').upper()
            # Tradeable listings only — crypto/forex pairs would render a
            # broken research page.
            if not sym or sym in seen or exch in ('CRYPTO', 'FOREX', 'COMMODITY'):
                continue
            seen.add(sym)
            kind = ('etf'  if sym in etf_set else
                    'fund' if _FUND_SYMBOL_RE.match(sym) else 'stock')
            securities.append({
                'symbol':   sym,
                'name':     r.get('name') or '',
                'exchange': exch,
                'type':     kind,
            })
    # FMP's own ordering buries obvious hits (e.g. AAPL ranks 7th for "appl"),
    # so re-rank: exact symbol match, then symbol-prefix matches, then the rest
    # — each bucket keeping FMP's relative order (sort is stable).
    securities.sort(key=lambda s: 0 if s['symbol'] == qu else
                                  1 if s['symbol'].startswith(qu) else 2)
    securities = securities[:15]

    # Validate the suggestions against the quote feed in ONE batch call and drop
    # symbols with no usable price. FMP's search index includes listings its
    # quote feed can't serve (e.g. some XETRA mirrors return a quote row with
    # null prices), and a clicked suggestion that then fails its quote check
    # shows a "Could not load data" page. Mirrors the frontend's quoteOk test
    # (price OR previousClose non-zero). Fails OPEN: if the batch call itself
    # errors, keep the unvalidated list rather than emptying the dropdown.
    if securities:
        batch = _fmp_get('/batch-quote',
                         symbols=','.join(s['symbol'] for s in securities))
        if isinstance(batch, list) and batch:
            quotable = {b.get('symbol') for b in batch if isinstance(b, dict)
                        and (b.get('price') or b.get('previousClose'))}
            securities = [s for s in securities if s['symbol'] in quotable]

    return json_ok({'securities': securities,
                    'institutions': [dict(r, type='institution') for r in institutions],
                    'sectors': _search_sectors(q)})


# ── ETF / mutual fund overview ────────────────────────────────
# One endpoint serves both asset types: FMP's /etf/* endpoints accept mutual
# fund symbols too (verified — /etf/info and /etf/holdings both answer for
# VFIAX). Quote, candles, and news stay on the existing live endpoints; this
# bundles the slow-moving descriptive data, cached to end of the Eastern day.

def _fund_nport_holdings(symbol):
    """Holdings from the fund's latest N-PORT disclosure, shaped like the
    /etf/holdings translation in _fund_overview_data. Sorted largest-first.
    None on a failed fetch (don't cache), [] when the fund has no disclosures."""
    dates = _fmp_get('/funds/disclosure-dates', symbol=symbol)
    if dates is None:
        return None
    metas = [d for d in dates if isinstance(d, dict) and d.get('year') and d.get('quarter')]
    if not metas:
        return []
    metas.sort(key=lambda d: (d['year'], d['quarter']), reverse=True)
    rows = _fmp_get('/funds/disclosure', symbol=symbol,
                    year=metas[0]['year'], quarter=metas[0]['quarter'], _timeout=20)
    if rows is None:
        return None
    rows  = [r for r in rows if isinstance(r, dict) and (r.get('valUsd') or 0) > 0]
    total = sum(r.get('valUsd') or 0 for r in rows)
    rows.sort(key=lambda r: r.get('valUsd') or 0, reverse=True)
    return [{
        'symbol':      (r.get('symbol') or '').strip(),
        'name':        r.get('name') or r.get('title') or '',
        'weight':      (r['valUsd'] / total * 100) if total else None,
        'shares':      r.get('balance'),
        'marketValue': r.get('valUsd'),
    } for r in rows]


def _fund_overview_data(symbol):
    """Uncached producer: /etf/info (+ its embedded sector list) + top holdings
    + country weightings, composed into one payload. Mutual funds that the
    /etf/* endpoints don't cover (e.g. Fidelity index funds) fall back to their
    N-PORT disclosure for holdings. None when FMP knows nothing at all about
    the symbol (so the failure isn't cached)."""
    info      = _first(_fmp_get('/etf/info', symbol=symbol)) or {}
    holdings  = _fmp_get('/etf/holdings', symbol=symbol) or []
    countries = _fmp_get('/etf/country-weightings', symbol=symbol) or []

    if not info and not holdings:
        nport = _fund_nport_holdings(symbol)
        if nport is None and not countries:
            return None
        return {
            'info': {'symbol': symbol, 'holdingsCount': len(nport or []) or None},
            'sectors': [], 'countries': [],
            'topHoldings': (nport or [])[:25],
            'allHoldings': (nport or []),     # full list for the View-All page
        }

    holdings_sorted = sorted((h for h in holdings if isinstance(h, dict)),
                             key=lambda h: h.get('weightPercentage') or 0, reverse=True)

    def _pct(v):
        """Country weights arrive as '97.76%' strings; sectors as floats."""
        if v is None:
            return None
        try:
            return float(str(v).rstrip('%'))
        except Exception:
            return None

    _shaped = [{
        'symbol':      (h.get('asset') or '').strip(),
        'name':        h.get('name') or '',
        'weight':      h.get('weightPercentage'),
        'shares':      h.get('sharesNumber'),
        'marketValue': h.get('marketValue'),
    } for h in holdings_sorted]

    return {
        'info': {
            'symbol':        info.get('symbol') or symbol,
            'name':          info.get('name') or '',
            'description':   info.get('description') or '',
            'assetClass':    info.get('assetClass') or '',
            'company':       info.get('etfCompany') or '',
            'expenseRatio':  info.get('expenseRatio'),
            'aum':           info.get('assetsUnderManagement'),
            'avgVolume':     info.get('avgVolume'),
            'inceptionDate': info.get('inceptionDate') or '',
            'nav':           info.get('nav'),
            'navCurrency':   info.get('navCurrency') or 'USD',
            'domicile':      info.get('domicile') or '',
            'website':       info.get('website') or '',
            'isin':          info.get('isin') or '',
            # FMP's /etf/info holdingsCount is unreliable (e.g. VFV.TO reports 7
            # for a 505-holding fund, XEQT.TO reports 5 for 8,514), so trust the
            # actual holdings list and only fall back to FMP's field when it's
            # LARGER (a sign /etf/holdings was truncated upstream).
            'holdingsCount': max(len(holdings), info.get('holdingsCount') or 0) or None,
        },
        'sectors': [{'sector': s.get('industry') or '', 'weight': _pct(s.get('exposure'))}
                    for s in (info.get('sectorsList') or []) if isinstance(s, dict)],
        'countries': [{'country': c.get('country') or '', 'weight': _pct(c.get('weightPercentage'))}
                      for c in countries if isinstance(c, dict)],
        'topHoldings': _shaped[:25],
        'allHoldings': _shaped,               # full list for the View-All page
    }


def _fund_overview_fmp(symbol, include_all_holdings=True):
    """ETF / mutual fund overview for the dedicated fund page. Cached per symbol,
    reset at the end of each US/Eastern day (holdings/AUM update daily at most).

    `include_all_holdings=False` strips the full `allHoldings` list (the View-All
    page is Pro-only) — set by the routes adapter for free accounts, both to
    enforce the gate server-side and to save bandwidth."""
    data = cache.get_or_fetch(f'fundinfo:{symbol}',
                              cache.seconds_until_eod_eastern(),
                              lambda: _fund_overview_data(symbol)) or {}
    if not include_all_holdings and isinstance(data, dict) and 'allHoldings' in data:
        data = {**data}              # shallow copy so we don't mutate the cached object
        data.pop('allHoldings', None)
    return json_ok(data)


def _fund_history_monthly(symbol):
    """Fetch all EOD close prices and downsample to last-trading-day-of-month.
    Returns [{date, price}, ...] sorted oldest-first, or None on a fetch failure
    so the cache layer retries on the next request."""
    raw = (_fmp_get('/historical-price-eod/full', symbol=symbol)
           or _fmp_get('/historical-price-eod/light', symbol=symbol))
    if raw is None:
        return None          # failed fetch — don't cache, retry next call
    rows = (raw.get('historical') or raw.get('data') or []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    # Keep only valid rows, sort oldest → newest
    clean = sorted(
        (r for r in rows if isinstance(r, dict) and r.get('date') and r.get('close') is not None),
        key=lambda r: r['date']
    )
    # Last trading day of each month (YYYY-MM key deduped)
    monthly = {}
    for r in clean:
        monthly[r['date'][:7]] = {'date': r['date'][:10], 'price': float(r['close'])}
    return [monthly[ym] for ym in sorted(monthly)]   # [] if no data, which is cached fine


def _fund_history_fmp(symbol):
    """Full monthly close price history for an ETF/fund since inception.
    Cached per symbol, reset at end of each US/Eastern day."""
    data = cache.get_or_fetch(f'fundhist:{symbol}',
                              cache.seconds_until_eod_eastern(),
                              lambda: _fund_history_monthly(symbol))
    return json_ok(data or [])


# ── Institution (13F manager) page ────────────────────────────
# Keyed by SEC CIK, not ticker. Composes the holder-performance summary (whole
# quarterly history → headline stats + AUM chart), the industry breakdown, and
# the full 13F portfolio extract diffed against the prior quarter for per-
# position share changes.

_QUARTER_END = {1: '03-31', 2: '06-30', 3: '09-30', 4: '12-31'}


def _institution_latest_quarter(cik):
    """(year, quarter) of the manager's most recent 13F filing, from the tiny
    /dates probe. (None, None) when the CIK is unknown."""
    rows = [d for d in (_fmp_get('/institutional-ownership/dates', cik=cik) or [])
            if isinstance(d, dict) and d.get('year') and d.get('quarter')]
    if not rows:
        return None, None
    rows.sort(key=lambda d: (d['year'], d['quarter']), reverse=True)
    return rows[0]['year'], rows[0]['quarter']


# Successor → predecessor CIK for managers that re-registered under a new SEC
# entity, orphaning their filing history on the old CIK (e.g. BlackRock's 2024
# reorg: the new entity's 13Fs start 2024Q3; 2006–2024Q2 live on the old CIK).
# FMP has no endpoint linking the two, so known successions are mapped here.
# The predecessor only extends the AUM-history chart — headline stats, holdings,
# and diffs all stay strictly on the requested (successor) entity.
_CIK_PREDECESSORS = {2012383: '0001364742'}   # BlackRock, Inc.


def _holder_perf_rows(cik):
    """All holder-performance-summary rows for a CIK, deduped by date, newest
    first. `limit=1000` is REQUIRED: without it the endpoint returns only its
    default recent page (~7 quarters). We still walk a few pages and dedupe by
    date as a safety net — some responses repeat the same quarters across pages
    (a sliding window), and the dupes would otherwise pile up and wreck the
    chart's index-spaced time axis."""
    seen = set()
    rows = []
    for _pg in range(10):
        batch = _fmp_get('/institutional-ownership/holder-performance-summary',
                         cik=cik, page=_pg, limit=1000)
        if not batch:
            break
        for r in batch:
            if not isinstance(r, dict):
                continue
            d = (r.get('date') or '')[:10]
            if d and d not in seen:
                seen.add(d)
                rows.append(r)
    rows.sort(key=lambda r: r.get('date') or '', reverse=True)
    return rows


def _institution_build(cik, year, quarter):
    """Uncached producer for the institution page payload."""
    perf_rows = _holder_perf_rows(cik)

    # Stitch a predecessor entity's older history onto the AUM chart so it
    # spans the manager's real lifetime across an SEC re-registration. Only
    # quarters strictly before the successor's first filing are taken.
    hist_rows = perf_rows
    try:
        pred_cik = _CIK_PREDECESSORS.get(int(cik))
    except (TypeError, ValueError):
        pred_cik = None
    if pred_cik and perf_rows:
        first = (perf_rows[-1].get('date') or '')[:10]
        older = [r for r in _holder_perf_rows(pred_cik)
                 if (r.get('date') or '')[:10] < first]
        hist_rows = perf_rows + older    # both newest-first; older all precede
    # Headline stats from the row matching the 13F quarter we're showing; the
    # performance feed can run one quarter ahead of the extract.
    q_end = f'{year}-{_QUARTER_END[quarter]}'
    perf  = next((r for r in perf_rows if (r.get('date') or '')[:10] == q_end),
                 perf_rows[0] if perf_rows else {})
    # Chart cutoff: only the last 15 years of quarterly history, measured back
    # from the newest filing date (hist_rows is sorted newest-first).
    _newest = (hist_rows[0].get('date') or '')[:10] if hist_rows else ''
    _aum_cutoff = f'{int(_newest[:4]) - 15}{_newest[4:]}' if _newest[:4].isdigit() else ''

    breakdown = _fmp_get('/institutional-ownership/holder-industry-breakdown',
                         cik=cik, year=year, quarter=quarter) or []
    industries = sorted(({'industry': b.get('industryTitle') or '',
                          'weight':   b.get('weight'),
                          'changeInWeight': b.get('changeInWeight')}
                         for b in breakdown if isinstance(b, dict)),
                        key=lambda b: b.get('weight') or 0, reverse=True)

    # Full current-quarter portfolio + prior quarter for share-change diffs.
    # These are the heavy calls (a mega-manager files thousands of positions).
    curr = _fmp_get('/institutional-ownership/extract',
                    cik=cik, year=year, quarter=quarter, _timeout=25, _retries=1)
    if curr is None and not perf_rows:
        return None                      # nothing at all → don't cache
    py, pq = (year - 1, 4) if quarter == 1 else (year, quarter - 1)
    prev = _fmp_get('/institutional-ownership/extract',
                    cik=cik, year=py, quarter=pq, _timeout=25, _retries=1) or []

    # Aggregate by (cusip, put/call/share) — a filing can repeat a CUSIP across
    # share classes and option legs, and puts must not net against shares.
    def _agg(rows):
        agg = {}
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            k = (r.get('securityCusip') or r.get('symbol') or r.get('nameOfIssuer') or '',
                 (r.get('putCallShare') or '').strip().lower())
            e = agg.setdefault(k, {'symbol': (r.get('symbol') or '').strip(),
                                   'name':   r.get('nameOfIssuer') or '',
                                   'putCallShare': (r.get('putCallShare') or '').strip(),
                                   'shares': 0, 'value': 0})
            e['shares'] += r.get('shares') or 0
            e['value']  += r.get('value')  or 0
        return agg

    cur_map  = _agg(curr)
    prev_map = _agg(prev)
    total_value = sum(e['value'] for e in cur_map.values())

    holdings = []
    for k, e in cur_map.items():
        p = prev_map.get(k)
        e['weight']       = (e['value'] / total_value * 100) if total_value else None
        e['sharesChange'] = (e['shares'] - p['shares']) if p else (e['shares'] if prev else None)
        e['isNew']        = bool(prev) and p is None
        holdings.append(e)
    holdings.sort(key=lambda e: e['value'], reverse=True)

    return {
        'cik':            cik,
        'name':           perf.get('investorName') or '',
        'year':           year,
        'quarter':        quarter,
        'asOf':           (perf.get('date') or q_end)[:10],
        'summary': {
            'portfolioSize':          perf.get('portfolioSize'),
            'securitiesAdded':        perf.get('securitiesAdded'),
            'securitiesRemoved':      perf.get('securitiesRemoved'),
            'marketValue':            perf.get('marketValue'),
            'previousMarketValue':    perf.get('previousMarketValue'),
            'changeInMarketValuePct': perf.get('changeInMarketValuePercentage'),
            'averageHoldingPeriod':   perf.get('averageHoldingPeriod'),
            'turnover':               perf.get('turnover'),
            'perf1yPct':              perf.get('performancePercentage1year'),
            'perf3yPct':              perf.get('performancePercentage3year'),
            'perf5yPct':              perf.get('performancePercentage5year'),
            'perf1yVsSp500Pct':       perf.get('performance1yearRelativeToSP500Percentage'),
        },
        'aumHistory': [{'date': (r.get('date') or '')[:10], 'marketValue': r.get('marketValue')}
                       for r in reversed(hist_rows)
                       if r.get('date') and (r.get('date') or '')[:10] >= _aum_cutoff],
        'industries':     industries[:20],
        'holdings':       holdings,
        'positionsCount': len(cur_map),
        'totalValue':     total_value,
    }


def _institution_fmp(cik):
    """Institution page payload, cached per (CIK, latest 13F quarter) for 12h —
    the quarter rolls the key via the tiny /dates probe, and 12h catches
    late/amended filings within the quarter (same cadence as the other recent-
    quarter 13F caches)."""
    cik = ''.join(ch for ch in str(cik) if ch.isdigit())
    if not cik:
        return json_error(400, 'Invalid CIK.')
    cik = cik.zfill(10)
    year, quarter = _institution_latest_quarter(cik)
    if not year:
        return json_ok({})               # unknown CIK / no 13F filings
    data = cache.get_or_fetch(f'instpage:{cik}:{year}Q{quarter}', _INST_RECENT_TTL,
                              lambda: _institution_build(cik, year, quarter))
    return json_ok(data or {})


# ── Market overview (home dashboard) ──────────────────────────
# Market-wide data for the home page: index quotes, sector performance, top
# movers, general headlines, and the week's earnings + economic calendars.
# Every piece is identical for every user, so each lives in the shared cache
# (cache.py): the live sections on short TTLs, the calendar bundle reset at the
# end of the Eastern day. The plain `market_*()` helpers return data (ai.py's
# market_summary composes the same cached pieces into its Claude prompt); the
# two `_market_*_fmp` adapters wrap them in Flask responses for routes.py.

_MKT_INDEXES = [
    # (FMP symbol, display label). ^TNX is the CBOE 10-year Treasury yield
    # index; FMP quotes it as the yield in percent directly (4.46 = 4.46%),
    # so it only needs the '%' unit tag, no rescaling (verified by probe).
    ('^GSPC', 'S&P 500'),
    ('^IXIC', 'Nasdaq'),
    ('^DJI',  'Dow Jones'),
    ('^RUT',  'Russell 2000'),
    ('^VIX',  'VIX'),
    ('^TNX',  '10-Yr Yield'),
]
_MKT_LIVE_TTL        = 120     # indexes / movers / sectors — quote-grade data
_MKT_NEWS_TTL        = 120     # general market headlines
_MKT_MOVER_LIMIT     = 8       # rows per movers tab
_MKT_EARNINGS_LIMIT  = 30      # most-valuable US reporters kept for the week
# Movers universe. FMP's raw /biggest-gainers lists are the absolute top-50 by
# % change across the WHOLE market — structurally all microcaps + leveraged
# ETFs, with no large/mid cap ever in them — so filtering them can't surface
# quality movers. Instead we R A N K our own junk-free universe by today's
# move: every actively-traded US common stock at/above the cap floor, ETFs and
# funds excluded (via the screener). ~2,600 names at $1B spans large, mid, and
# small caps — the "S&P 1500 spirit" (FMP serves no S&P 400/600/1500 list, so a
# market-cap screen is the closest broad universe). Gainers/losers also require
# a tradable day dollar-volume so a thin micro-mover can't top the list.
_MKT_MOVER_UNIVERSE_MIN_CAP = 1_000_000_000   # >= $1B market cap (no penny/ETF)
_MKT_MOVER_MIN_DOLLAR_VOL   = 10_000_000      # gainers/losers: >= $10M traded
_MKT_MOVER_BATCH            = 500             # symbols per /batch-quote chunk
                                             # (~6 chunks → one parallel wave)


def _market_indexes_build():
    """One /batch-quote for the index strip. None on a failed fetch (or when
    no symbol resolved) so the cache layer retries instead of pinning a gap."""
    rows = _fmp_get('/batch-quote', symbols=','.join(s for s, _ in _MKT_INDEXES))
    if rows is None:
        return None
    by_sym = {r.get('symbol'): r for r in rows if isinstance(r, dict)}
    out = []
    for sym, label in _MKT_INDEXES:
        q = by_sym.get(sym)
        if not q or q.get('price') is None:
            continue
        price  = float(q['price'])
        change = float(q.get('change') or 0)
        unit   = '%' if sym == '^TNX' else ''
        out.append({
            'symbol':    sym,
            'label':     label,
            'price':     price,
            'change':    change,
            'changePct': q.get('changePercentage'),
            'unit':      unit,
        })
    return out or None


def market_indexes():
    return cache.get_or_fetch('mkt:indexes', _MKT_LIVE_TTL,
                              _market_indexes_build) or []


def _market_mover_universe():
    """Symbols of every actively-traded US common stock at/above the cap floor,
    ETFs and funds excluded — the junk-free universe the movers tabs rank. One
    /company-screener call, cached to end of the Eastern day (membership drifts
    slowly). None on failure so it isn't cached. Source has no per-day change,
    which is why _market_movers_build quotes the universe for the actual move."""
    def build():
        rows = _fmp_get('/company-screener',
                        marketCapMoreThan=_MKT_MOVER_UNIVERSE_MIN_CAP,
                        exchange='NASDAQ,NYSE,AMEX',
                        isEtf='false', isFund='false',
                        isActivelyTrading='true', limit=10000, _timeout=20)
        if rows is None:
            return None
        syms = sorted({r['symbol'] for r in rows
                       if isinstance(r, dict) and r.get('symbol')})
        return syms or None
    return cache.get_or_fetch('mkt:mover-universe',
                              cache.seconds_until_eod_eastern(), build)


def _market_movers_build():
    """Top gainers / losers / most-active, ranked from our own junk-free
    universe (see _market_mover_universe) rather than FMP's penny-dominated
    raw lists. The universe is quoted in parallel chunks for today's change %
    and volume, then:
      • gainers / losers — ranked by change %, restricted to names trading at
        least _MKT_MOVER_MIN_DOLLAR_VOL in dollars today (so a thin micro-mover
        can't top the list).
      • most-active — ranked by day dollar-volume (price × volume).
    Returns all three lists, or None on failure (so nothing is cached and the
    next load retries) — never a partial bundle that would pin an empty tab."""
    universe = _market_mover_universe()
    if not universe:
        return None

    chunks = [universe[i:i + _MKT_MOVER_BATCH]
              for i in range(0, len(universe), _MKT_MOVER_BATCH)]
    quotes = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(chunks))) as ex:
        for batch in ex.map(lambda c: _fmp_get('/batch-quote',
                                               symbols=','.join(c), _timeout=20),
                            chunks):
            for b in (batch or []):
                if isinstance(b, dict) and b.get('symbol') and b.get('price') is not None:
                    quotes[b['symbol']] = b
    if not quotes:
        return None

    rows = list(quotes.values())

    def shape(b):
        return {'symbol':    b['symbol'],
                'name':      b.get('name') or '',
                'price':     b.get('price'),
                'changePct': b.get('changePercentage')}

    def dvol(b):
        return (b.get('price') or 0) * (b.get('volume') or 0)

    movers = [b for b in rows if b.get('changePercentage') is not None]
    liquid = [b for b in movers if dvol(b) >= _MKT_MOVER_MIN_DOLLAR_VOL]
    gainers = sorted(liquid, key=lambda b: b['changePercentage'], reverse=True)
    losers  = sorted(liquid, key=lambda b: b['changePercentage'])
    actives = sorted(rows, key=dvol, reverse=True)
    return {
        'gainers': [shape(b) for b in gainers[:_MKT_MOVER_LIMIT]],
        'losers':  [shape(b) for b in losers[:_MKT_MOVER_LIMIT]],
        'actives': [shape(b) for b in actives[:_MKT_MOVER_LIMIT]],
    }


# Process-local memo over the Redis entry (same two-tier pattern as the calendar
# bundle): the build now quotes the whole universe (~11 FMP calls), so without
# Redis a no-memo path would re-run it on every home-page load.
_MKT_MOVERS_MEMO     = {'ts': 0.0, 'data': None}
_MKT_MOVERS_MEMO_TTL = _MKT_LIVE_TTL


def market_movers():
    now  = time.monotonic()
    memo = _MKT_MOVERS_MEMO
    if memo['data'] is not None and now - memo['ts'] < _MKT_MOVERS_MEMO_TTL:
        return memo['data']
    data = cache.get_or_fetch('mkt:movers', _MKT_LIVE_TTL, _market_movers_build)
    if data:
        memo['data'], memo['ts'] = data, now
    return data or {'gainers': [], 'losers': [], 'actives': []}


def _market_sectors_build():
    """Sector performance for the most recent trading day. The snapshot
    endpoint needs an explicit date and answers [] for weekends/holidays, so
    walk back from today until a session answers. Rows arrive one per sector
    PER EXCHANGE; average them into a single per-sector figure."""
    rows, used = None, ''
    today = cache.eastern_today()
    for back in range(6):
        d = (today - timedelta(days=back)).strftime('%Y-%m-%d')
        rows = _fmp_get('/sector-performance-snapshot', date=d)
        if rows:
            used = d
            break
    if not rows:
        return None
    agg = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        sec, ch = r.get('sector'), r.get('averageChange')
        if not sec or ch is None:
            continue
        agg.setdefault(sec, []).append(float(ch))
    if not agg:
        return None
    sectors = [{'sector': s, 'changePct': sum(v) / len(v)}
               for s, v in agg.items()]
    sectors.sort(key=lambda s: s['changePct'], reverse=True)
    return {'date': used, 'sectors': sectors}


def market_sectors():
    return cache.get_or_fetch('mkt:sectors', _MKT_LIVE_TTL,
                              _market_sectors_build) or {}


def _market_news_build():
    """Latest general market headlines, deduped by title (the wire feed often
    carries the same story from two syndicators), shaped for the frontend's
    existing news-card renderer."""
    raw = _fmp_get('/news/general-latest', limit=40)
    if raw is None:
        return None
    seen, out = set(), []
    for a in _fmp_to_news(raw):
        t = (a.get('headline') or '').strip().lower()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(a)
        if len(out) >= 20:
            break
    return out


def market_news():
    return cache.get_or_fetch('mkt:news', _MKT_NEWS_TTL, _market_news_build) or []


def _market_overview_fmp():
    """GET /api/market/overview — the home-page bundle. The four cached pieces
    are fetched in parallel (each is its own cache key, so a cold piece doesn't
    serialise behind the others)."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        f_idx = ex.submit(market_indexes)
        f_sec = ex.submit(market_sectors)
        f_mov = ex.submit(market_movers)
        f_nws = ex.submit(market_news)
    def safe(fut, fallback):
        try:
            return fut.result()
        except Exception as e:
            print(f'  [market] overview piece failed: {e}')
            return fallback
    return json_ok({
        'indexes': safe(f_idx, []),
        'sectors': safe(f_sec, {}),
        'movers':  safe(f_mov, {'gainers': [], 'losers': [], 'actives': []}),
        'news':    safe(f_nws, []),
    })


# ── Sector overview page ──────────────────────────────────────
# The /api/sector page bundle: today's performance + rank, valuation (PE) +
# rank, a ~30-session performance trend, the sector's biggest companies, its
# best/worst movers today, and an industry breakdown. All market-wide (identical
# across users), so the whole bundle is shared-cached per sector.
_SECTOR_TTL          = 600              # 10 min — quote-grade, shared across users
_SECTOR_CAP_FLOOR    = 2_000_000_000    # constituents: >= $2B (drop micro-caps)
_SECTOR_QUOTE_TOP    = 60               # how many of the largest names to quote


def _sector_pe_build():
    """Per-sector trailing P/E for the most recent trading day, averaged across
    exchanges (same shape/date-walk as _market_sectors_build). None on failure."""
    rows, used = None, ''
    today = cache.eastern_today()
    for back in range(6):
        d = (today - timedelta(days=back)).strftime('%Y-%m-%d')
        rows = _fmp_get('/sector-pe-snapshot', date=d)
        if rows:
            used = d
            break
    if not rows:
        return None
    agg = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        sec, pe = r.get('sector'), r.get('pe')
        if not sec or pe is None or float(pe) <= 0:
            continue
        agg.setdefault(sec, []).append(float(pe))
    if not agg:
        return None
    sectors = [{'sector': s, 'pe': sum(v) / len(v)} for s, v in agg.items()]
    return {'date': used, 'sectors': sectors}


def _sector_pe_snapshot():
    return cache.get_or_fetch('mkt:sector-pe', _MKT_LIVE_TTL, _sector_pe_build) or {}


# The SPDR sector ETF for each GICS sector — the cap-weighted index every user
# pictures as "the sector". Used for the multi-year performance trend.
_SECTOR_ETF = {
    'Technology': 'XLK', 'Healthcare': 'XLV', 'Financial Services': 'XLF',
    'Consumer Cyclical': 'XLY', 'Consumer Defensive': 'XLP', 'Industrials': 'XLI',
    'Energy': 'XLE', 'Utilities': 'XLU', 'Real Estate': 'XLRE',
    'Communication Services': 'XLC', 'Basic Materials': 'XLB',
}


def _sector_history(sector):
    """Daily price series for the sector's SPDR ETF (XLK for Technology, …) over
    the trailing 5 years, oldest → newest, as `{date, price}`. The frontend
    rebases this to a cumulative-return line and slices it into 1M/3M/6M/1Y/5Y
    views, so one fetch serves every range.

    Deliberately the ETF price, NOT the /historical-sector-performance feed:
    that's an EQUAL-weighted average of every member's daily move, so over multi-
    year spans it's dominated by the long tail of small-cap losers and badly
    understates the cap-weighted index (e.g. it shows Technology DOWN ~50% over
    5y while XLK is up ~160%). The ETF price is the index users actually mean.
    [] on no data or for a sector with no mapped ETF."""
    etf = _SECTOR_ETF.get(sector)
    if not etf:
        return []
    frm = (datetime.utcnow() - timedelta(days=5 * 365)).strftime('%Y-%m-%d')
    to  = datetime.utcnow().strftime('%Y-%m-%d')
    rows = _fmp_get('/historical-price-eod/light', symbol=etf,
                    **{'from': frm, 'to': to}, _timeout=20)
    if not rows:
        return []
    pts = [r for r in rows if isinstance(r, dict) and r.get('price') and r.get('date')]
    pts.sort(key=lambda r: r['date'])
    if len(pts) < 2:
        return []
    return [{'date': r['date'][:10], 'price': r['price']} for r in pts]


def _sector_constituents(sector):
    """The sector's listed companies (≥ $2B cap), with today's quote merged onto
    the largest names. Returns (largest, gainers, losers, industries, count)."""
    rows = _fmp_get('/company-screener', sector=sector,
                    marketCapMoreThan=_SECTOR_CAP_FLOOR,
                    exchange='NASDAQ,NYSE,AMEX', isEtf='false', isFund='false',
                    isActivelyTrading='true', limit=1000, _timeout=20)
    if not rows:
        return [], [], [], [], 0
    rows = [r for r in rows if isinstance(r, dict) and r.get('symbol')]
    rows.sort(key=lambda r: r.get('marketCap') or 0, reverse=True)

    # Industry breakdown over the WHOLE sector, not just the quoted slice.
    ind_agg = {}
    for r in rows:
        ind = (r.get('industry') or '').strip()
        if ind:
            ind_agg[ind] = ind_agg.get(ind, 0) + 1
    industries = sorted(({'industry': k, 'count': v} for k, v in ind_agg.items()),
                        key=lambda x: x['count'], reverse=True)

    # Quote the largest names in one batch call → merge price + today's move.
    top = rows[:_SECTOR_QUOTE_TOP]
    quotes = {}
    q = _fmp_get('/batch-quote', symbols=','.join(r['symbol'] for r in top), _timeout=20)
    for b in (q or []):
        if isinstance(b, dict) and b.get('symbol'):
            quotes[b['symbol']] = b

    def shape(r):
        b = quotes.get(r['symbol'], {})
        return {
            'symbol':    r['symbol'],
            'name':      r.get('companyName') or b.get('name') or '',
            'marketCap': r.get('marketCap'),
            'industry':  r.get('industry') or '',
            'price':     b.get('price'),
            'changePct': b.get('changePercentage'),
        }

    shaped  = [shape(r) for r in top]
    largest = shaped[:15]
    movable = [c for c in shaped if c['changePct'] is not None]
    gainers = sorted(movable, key=lambda c: c['changePct'], reverse=True)[:8]
    losers  = sorted(movable, key=lambda c: c['changePct'])[:8]
    return largest, gainers, losers, industries[:12], len(rows)


def _sector_overview_data(sector):
    """Uncached producer for the sector page. None only when EVERYTHING fails
    (so the failure isn't cached); a partial bundle (e.g. history missing) still
    returns so the page renders what it has."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        f_perf = ex.submit(market_sectors)        # all-sector perf snapshot (shared cache)
        f_pe   = ex.submit(_sector_pe_snapshot)   # all-sector PE snapshot (shared cache)
        f_hist = ex.submit(_sector_history, sector)
        f_cons = ex.submit(_sector_constituents, sector)

    def safe(fut, fallback):
        try:
            return fut.result()
        except Exception as e:
            print(f'  [sector] {sector} piece failed: {e}')
            return fallback

    perf = safe(f_perf, {})
    pe   = safe(f_pe, {})
    hist = safe(f_hist, [])
    largest, gainers, losers, industries, count = safe(f_cons, ([], [], [], [], 0))

    # Rank this sector among all sectors (1 = best performer / most expensive).
    def rank(snapshot, key):
        secs = (snapshot or {}).get('sectors') or []
        ordered = sorted(secs, key=lambda x: x.get(key) or 0, reverse=True)
        mine = next((x for x in ordered if x.get('sector') == sector), None)
        if not mine:
            return None, None, None
        idx = next(i for i, x in enumerate(ordered) if x.get('sector') == sector)
        return mine.get(key), idx + 1, len(ordered)

    change_pct, perf_rank, perf_total = rank(perf, 'changePct')
    pe_val,     pe_rank,   pe_total   = rank(pe, 'pe')

    if (change_pct is None and pe_val is None and not hist
            and not largest and count == 0):
        return None

    return {
        'sector':     sector,
        'asOf':       (perf or {}).get('date') or (pe or {}).get('date') or '',
        'changePct':  change_pct,
        'perfRank':   perf_rank,
        'perfTotal':  perf_total,
        'pe':         pe_val,
        'peRank':     pe_rank,
        'peTotal':    pe_total,
        'allSectors': (perf or {}).get('sectors') or [],
        'history':    hist,
        'constituents': {
            'count':   count,
            'largest': largest,
            'gainers': gainers,
            'losers':  losers,
        },
        'industries': industries,
    }


def _sector_overview_fmp(sector):
    """GET /api/sector?name= — cached per sector (10 min). Returns {} on failure
    so the route answers 200 with an empty body the frontend can flag."""
    return cache.get_or_fetch(f'sector:{sector}', _SECTOR_TTL,
                              lambda: _sector_overview_data(sector)) or {}


# US-listed ticker shape (letters + optional class suffix, e.g. BRK-B). The
# raw earnings calendar is global — this keeps '1383.T' / 'SAP.DE' style
# foreign listings out before the market-cap ranking pass.
_MKT_US_SYMBOL_RE = re.compile(r'^[A-Z]{1,5}(?:-[A-Z])?$')

# Process-local daily memo over the Redis entry, same two-tier pattern as
# _etf_symbol_set: the calendar build costs ~7 FMP calls + an 800-row sift,
# and without Redis it would otherwise re-run on every visit to the home page.
_MKT_CAL_MEMO     = {'ts': 0.0, 'data': None}
_MKT_CAL_MEMO_TTL = 6 * 3600


def _market_calendar_build():
    """The week ahead: notable US earnings + high-impact US economic events,
    today through +6 days. Earnings notability = market cap, resolved via
    chunked /batch-quote calls over the US-listed candidates (the calendar
    itself carries no cap or name)."""
    frm = datetime.utcnow().strftime('%Y-%m-%d')
    to  = (datetime.utcnow() + timedelta(days=6)).strftime('%Y-%m-%d')
    earn = _fmp_get('/earnings-calendar', **{'from': frm, 'to': to}, _timeout=20)
    econ = _fmp_get('/economic-calendar', **{'from': frm, 'to': to}, _timeout=20)
    if earn is None and econ is None:
        return None

    candidates, seen = [], set()
    for e in earn or []:
        if not isinstance(e, dict):
            continue
        sym = (e.get('symbol') or '').strip().upper()
        d   = (e.get('date') or '')[:10]
        if not d or sym in seen or not _MKT_US_SYMBOL_RE.match(sym):
            continue
        seen.add(sym)
        candidates.append({'symbol': sym, 'date': d,
                           'epsEstimated': e.get('epsEstimated'),
                           'time': e.get('time') or ''})
    caps = {}
    syms = [c['symbol'] for c in candidates][:600]
    for i in range(0, len(syms), 150):
        batch = _fmp_get('/batch-quote', symbols=','.join(syms[i:i + 150])) or []
        for b in batch:
            if isinstance(b, dict) and b.get('symbol'):
                caps[b['symbol']] = (b.get('marketCap') or 0,
                                     b.get('name') or '',
                                     (b.get('exchange') or '').upper())
    for c in candidates:
        cap, name, exch = caps.get(c['symbol'], (0, '', ''))
        c['marketCap'], c['name'], c['exchange'] = cap, name, exch
    # Major exchanges only — the symbol-shape filter above still lets OTC ADRs
    # through (HCMLY-style 5-letter pink-sheet listings), and those aren't the
    # "notable earnings" a US dashboard should surface.
    ranked = sorted((c for c in candidates if c['marketCap'] > 0
                     and c['exchange'] in ('NASDAQ', 'NYSE', 'AMEX')),
                    key=lambda c: -c['marketCap'])[:_MKT_EARNINGS_LIMIT]
    earnings = sorted(ranked, key=lambda c: (c['date'], -c['marketCap']))

    # US events only. High impact is the cut; pad with Medium when the week is
    # sparse (recess weeks) so the card never renders nearly empty.
    events = [r for r in econ or []
              if isinstance(r, dict) and r.get('country') == 'US' and r.get('event')]
    high = [r for r in events if r.get('impact') == 'High']
    keep = high if len(high) >= 5 else \
        [r for r in events if r.get('impact') in ('High', 'Medium')]
    keep.sort(key=lambda r: r.get('date') or '')
    # The feed double-lists some events under a generic alias at the same
    # timestamp ("Press Conference" next to "Fed Press Conference") — drop a
    # row when a same-timestamp neighbour's name contains it.
    keep = [r for r in keep
            if not any(o is not r and o.get('date') == r.get('date')
                       and r['event'].lower() in o['event'].lower()
                       and len(o['event']) > len(r['event'])
                       for o in keep)]
    economic = [{'date':     r.get('date') or '',
                 'event':    r.get('event') or '',
                 'impact':   r.get('impact') or '',
                 'previous': r.get('previous'),
                 'estimate': r.get('estimate'),
                 'unit':     r.get('unit') or ''}
                for r in keep[:18]]

    return {'from': frm, 'to': to, 'earnings': earnings, 'economic': economic}


def market_calendar():
    """Cached calendar bundle: Redis to end of the Eastern day + the process-
    local memo above for no-Redis dev boxes."""
    now  = time.monotonic()
    memo = _MKT_CAL_MEMO
    if memo['data'] is not None and now - memo['ts'] < _MKT_CAL_MEMO_TTL:
        return memo['data']
    data = cache.get_or_fetch('mkt:calendar', cache.seconds_until_eod_eastern(),
                              _market_calendar_build)
    if data:
        memo['data'], memo['ts'] = data, now
    return data


def _market_calendar_fmp():
    """GET /api/market/calendar."""
    return json_ok(market_calendar() or {'earnings': [], 'economic': []})


# ── Startup warm-up ───────────────────────────────────────────
# A few caches are expensive to build cold and would make the FIRST request
# that needs them block:
#   • the search bar's two classification indexes — _institution_index() fetches
#     20 sequential 13F pages (~20s), and a /api/search request blocks on it.
#     Left cold, the first search after a worker starts takes ~20s — long enough
#     that the user types, sees no dropdown, and gives up.
#   • the home-page mover universe — the /company-screener call returning ~2,600
#     names is ~10s. It's cached to end of the Eastern day, so only the FIRST
#     dashboard load each day would otherwise eat it.
# Pre-build all of them in a daemon thread at startup so they're warm before any
# user hits them. Cheap when warm (Redis hit / process memo); skipped without an
# FMP key. Never lets a failure crash the worker.

def _warm_startup_caches():
    for label, fn in (('search etf index',     _etf_symbol_set),
                      ('search inst index',    _institution_index),
                      ('home mover universe',  _market_mover_universe)):
        try:
            fn()
        except Exception as e:
            print(f'  [warmup] {label} failed: {e}')


if FMP_KEY:
    threading.Thread(target=_warm_startup_caches, name='cache-warmup',
                     daemon=True).start()
