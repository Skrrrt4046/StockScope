"""
StockScope — Financial Modeling Prep data layer.

This module is the ONLY place that knows the FMP wire format. Everything
else (routes, AI features, strategy code) calls these helpers and receives
Finnhub/Yahoo-shaped responses the frontend already understands.

Structure inside:
  1. _fmp_get + TTL cache         — the primitive every other call wraps
  2. Convenience fetchers          — _fmp_get_quote, _fmp_get_profile
  3. Normalizer helpers            — _first, _to_ms_per_share, _iso_to_epoch
  4. Translators                   — _fmp_to_finnhub_* / _fmp_to_yahoo_candles
  5. Composite endpoints           — multi-call endpoints with their own
                                     business logic (institutional / earnings)

When you swap FMP for another data provider, this is the only file you need
to rewrite. Keep it that way: no Flask, no Claude, no statistical math here.
"""
import concurrent.futures
import threading, time
from datetime import datetime, timedelta

import cache
from config import FMP, FMP_KEY, HTTP, json_ok, json_error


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
    """FMP returns shares in absolute count; Finnhub uses millions. Convert."""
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
def _fmp_to_finnhub_quote(fmp_quote):
    """FMP /quote → Finnhub /quote shape {c, d, dp, h, l, o, pc, t}."""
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


def _fmp_to_finnhub_profile(fmp_profile):
    """FMP /profile → Finnhub /stock/profile2 shape."""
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
        'finnhubIndustry':       p.get('industry', ''),
        'sector':                p.get('sector', ''),
        'ipo':                   p.get('ipoDate', ''),
        'logo':                  p.get('image', ''),
        'marketCapitalization':  _to_ms_per_share(mkt_cap),
        'weburl':                p.get('website', ''),
        'phone':                 p.get('phone', ''),
        'shareOutstanding':      _to_ms_per_share(p.get('sharesOutstanding')),
        'description':           p.get('description', ''),
        'isEtf':                 p.get('isEtf', False),
    }


def _fmp_to_finnhub_metrics(ratios_ttm, key_metrics_ttm, quote_list, profile_list):
    """Merge FMP's TTM ratios + key metrics + quote + profile into a
    Finnhub-style `{metric: {...}}` dict the frontend already knows how to read."""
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


def _fmp_to_finnhub_news(fmp_news_list):
    """FMP /news/stock → Finnhub /company-news array."""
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


def _fmp_to_finnhub_recommendations(fmp_grades):
    """FMP /grades-consensus → Finnhub recommendation array.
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


def _fmp_to_yahoo_candles(fmp_eod):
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
    return json_ok(_fmp_to_yahoo_candles(raw))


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


def _recommendations_fmp(ticker):
    """Main-page Analyst Consensus: /grades-consensus translated to the Finnhub
    recommendation shape the frontend reads. Cached keyed on the latest grade, so
    it refetches only when a new grade is published (a None fetch isn't cached)."""
    grades = cache.get_or_fetch(f'recommendations:{ticker}:{_latest_grade_tag(ticker)}',
                                _ANALYST_TTL,
                                lambda: _fmp_get('/grades-consensus', symbol=ticker))
    return json_ok(_fmp_to_finnhub_recommendations(grades or []))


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
    institutional-ownership endpoints. The two-bucket shape (`yahoo` /
    `nasdaq`) is purely a naming convention preserved for the frontend's parser:
      • `yahoo` bucket  → aggregate ownership % + Top 10 Buys/Sells holder list
      • `nasdaq` bucket → flat row list used for Institutional Flow share aggregates
    Returns the dict, or None when FMP returned nothing (so the cache wrapper
    `_institutional_fmp` doesn't cache an empty result).
    """
    out = {'yahoo': None, 'nasdaq': None}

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
    # Convert percentage (e.g. 59.28) → fraction (0.5928) for the Yahoo shape.
    # Cap at 1.0 in case a tier reports overlapping fund + institutional positions
    # that aggregate above 100% (a real but display-distorting quirk of 13F data).
    if inst_pct_raw is None:
        inst_pct_norm = None
    elif inst_pct_raw > 1.5:
        inst_pct_norm = min(inst_pct_raw / 100.0, 1.0)
    else:
        inst_pct_norm = min(float(inst_pct_raw), 1.0)

    # Translate FMP holder rows → Yahoo's institutionOwnership shape so the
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

    # Yahoo-shaped breakdown.
    out['yahoo'] = {'quoteSummary': {'result': [{
        'majorHoldersBreakdown': {
            'insidersPercentHeld':            {'raw': 0},
            'institutionsPercentHeld':        {'raw': inst_pct_norm if inst_pct_norm is not None else 0},
            'institutionsFloatPercentHeld':   {'raw': inst_pct_norm if inst_pct_norm is not None else 0},
            'institutionsCount':              {'raw': inst_cnt or 0},
        },
        'institutionOwnership': {'ownershipList': inst_ownership_list},
        'fundOwnership':        {'ownershipList': []},
    }]}}

    # Nasdaq-shaped holder rows from FMP's extract-analytics/holder endpoint.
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
        out['nasdaq'] = {'data': {'holdingsTransactions': {'table': {'rows': rows}}}}

    return out


def _institutional_fmp(ticker):
    """Main-page Institutional Activity section — the most-recent-quarter 13F
    summary + holders. Cached per ticker for 12h (`_INST_RECENT_TTL`, the same
    'recent quarter' tier the View Activity page uses), shared across workers, so
    the FMP quarter-walk doesn't rerun on every page load. No probe: the quarter is
    resolved inside `_institutional_data`; 12h comfortably catches late 13F filings
    and the quarterly roll. A None result (no data) isn't cached, so it's retried."""
    data = cache.get_or_fetch(f'institutional-main:{ticker}', _INST_RECENT_TTL,
                              lambda: _institutional_data(ticker))
    return json_ok(data or {'yahoo': None, 'nasdaq': None})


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


def _fundamentals_fmp(ticker):
    """Comprehensive fundamentals for the View Fundamentals page. Pulls
    every relevant FMP endpoint in parallel and returns the raw shapes so
    the frontend can pick which fields to surface. Endpoints that 404 on
    the user's tier fall back to None — the frontend handles missing
    sections cleanly.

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
