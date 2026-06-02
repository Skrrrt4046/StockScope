"""
StockScope — strategy analysis (the Trade_Analysis.py port).

Pure statistical evaluator for a stream of LIVE / walk-forward closed trades.
Computes:
  • Core stats (win-rate, expectancy, profit factor, SQN, …)
  • Equity / risk (CAGR, max-DD, Calmar, Ulcer, Sharpe, Sortino)
  • Edge significance (t-test, bootstrap CI, PSR, DSR)
  • Drop-N robustness, stability/decay, per-ticker concentration
  • Monte Carlo (IID, block, stationary, shuffle) with risk-of-ruin probabilities
  • SPY (or other) buy-and-hold benchmark, fetched via the FMP candles helper
  • A deterministic heuristic verdict over the above

What lives where:
  • compute_metrics()  — top-level orchestrator the /api/analyze route calls
  • save_snapshot()    — appends a full snapshot to analysis_history.json,
                          per-folder cap = ANALYSIS_HISTORY_CAP_PER_FOLDER
  • compact_snapshot() — projection used by the History list view
  • json_safe()        — NaN/Inf → None + numpy scalar coercion for JSON

No Flask, no Claude in this module. The route layer wraps the result with
ai.analysis_summary() before returning it. Keep the math here pure.
"""
import json, math, os, threading
from datetime import datetime, timedelta

import numpy as np
from scipy import stats as scipy_stats

from fmp import _fmp_fetch_candles_raw


# ── Tunables ──────────────────────────────────────────────────
EULER_GAMMA              = 0.5772156649015329
ANALYSIS_HISTORY_FILE    = os.path.join(os.path.dirname(__file__), 'analysis_history.json')
ANALYSIS_RUIN_THRESHOLD  = 0.50    # 50% drawdown = "ruin"
ANALYSIS_MC_ITERATIONS   = 3000
ANALYSIS_BLOCK_SIZE      = 5
ANALYSIS_DROP_N          = 5
ANALYSIS_BOOTSTRAP_N     = 5000
ANALYSIS_RF_ANNUAL_PCT   = 4.5
ANALYSIS_SEED            = 42
ANALYSIS_HISTORY_CAP_PER_FOLDER = 10


# ── Cancellation set ──────────────────────────────────────────
# Request IDs the client has flagged as cancelled (user clicked Back during
# analysis). Checked in save_snapshot so a snapshot from an abandoned run
# never lands in history. Cleared opportunistically to stay bounded.
_CANCELLED_REQUESTS = set()
_CANCEL_LOCK = threading.Lock()


def mark_cancelled(request_id):
    """Tell save_snapshot to drop the in-flight snapshot for this request."""
    if not request_id:
        return
    with _CANCEL_LOCK:
        _CANCELLED_REQUESTS.add(request_id)
        # Keep the set bounded — it's a "best effort" coordination channel,
        # not a durable queue. Older IDs that never came back are pure waste.
        if len(_CANCELLED_REQUESTS) > 200:
            _CANCELLED_REQUESTS.clear()
            _CANCELLED_REQUESTS.add(request_id)


# ── JSON-safe coercion ────────────────────────────────────────
def json_safe(obj):
    """Recursively replace NaN/Inf with None so the result serialises cleanly.
    Also coerces numpy scalars and ndarrays to native Python types."""
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [json_safe(v) for v in obj.tolist()]
    if isinstance(obj, (np.floating,)):
        return json_safe(float(obj))
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return obj


# ── Trades → returns ──────────────────────────────────────────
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


# ── Primitive metric helpers ──────────────────────────────────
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


# ── Core stat blocks ──────────────────────────────────────────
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


# ── Benchmark (reuses the shared FMP candles helper) ─────────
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

    try:
        rows = _fmp_fetch_candles_raw(ticker, days=delta)
        if not rows:
            return None
        s_ts, e_ts = start_dt.timestamp(), end_dt.timestamp()
        pairs = []
        for r in rows:
            d = r.get('date', '')
            c = r.get('close')
            if not d or c is None: continue
            try:
                t = datetime.strptime(d[:10], '%Y-%m-%d').timestamp()
            except Exception:
                continue
            if s_ts <= t <= e_ts:
                pairs.append((t, c))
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


# ── Top-level orchestrator ────────────────────────────────────
def compute_metrics(closed_trades, num_trials, benchmark_ticker, folder_name):
    """Run the full analysis pipeline over a list of closed trades. Returns
    the metrics dict (without `ai_summary` — the route layer adds that)."""
    np.random.seed(ANALYSIS_SEED)

    returns  = _trades_to_account_returns(closed_trades)
    cadence  = _detect_cadence(closed_trades)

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

    conc = _concentration(closed_trades)

    saved_dates  = sorted([t['savedAt']  for t in closed_trades if t.get('savedAt')])
    closed_dates = sorted([t['closedAt'] for t in closed_trades if t.get('closedAt')])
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
    return metrics


# ── History persistence ───────────────────────────────────────
def save_snapshot(folder_name, metrics, request_id=None):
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
            **json_safe(metrics),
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


def compact_snapshot(s):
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
