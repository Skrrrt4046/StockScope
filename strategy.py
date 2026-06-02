"""
StockScope — strategy / Find Setups pipeline.

The "look at the chart, decide if this ticker matches the user's strategy"
half of the AI Suggestions feature. Sits between fmp (candles in) and
ai (Claude prompts + claude_call) — this module does the data shaping.

What lives here:
  • _detect_chart_patterns()       — programmatic candlestick flag detection
  • _compute_volume_metrics()      — vol_trend, up/down ratio, OBV slope
  • _fetch_ticker_snapshot()       — one ticker → derived technical snapshot
  • _fetch_trade_chart_context()   — one closed/open trade → MFE/MAE/levels
  • _build_trades_summary_for_claude() — formats trades + chart context for
                                          the strategy-describe prompt
  • triage_setups()                — sends snapshots to Claude with the triage
                                      prompt, sanitises buy_now bucket,
                                      returns the Flask response
  • _run_fmp_screener()            — FMP /company-screener wrapper for
                                      Auto-Scan Market
  • _apply_technical_filters()     — Python-side cut for filters FMP can't
                                      express (RSI, SMA distance, patterns)

What does NOT live here:
  • The system prompts (in ai.py, imported by name)
  • The HTTP boilerplate to Claude (use ai.claude_call)
  • The strategy-describe route's Claude call — it's in routes.py because
    the bulk of that flow is parallel snapshot orchestration, and keeping
    it next to the @app.route decorator makes the request flow scannable.
"""
import json, math
import concurrent.futures
from datetime import datetime, timedelta

from config import FMP, FMP_KEY, HTTP, json_ok, json_error
from fmp import _fmp_fetch_candles_raw
from ai import claude_call, _SYS_STRATEGY_TRIAGE


# ── Chart pattern detection ───────────────────────────────────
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


# ── Ticker snapshot (Find Setups) ─────────────────────────────
def _fetch_ticker_snapshot(ticker):
    """Recent OHLC for one ticker → derived technicals + chart patterns + volume
    metrics for the Find Setups scanner. Pulls 300 days of OHLC via FMP and
    derives every technical indicator the AI prompt needs. Returns None on failure."""
    try:
        # ~300 calendar days so SMA200 (200 trading days) has the data it needs.
        rows = _fmp_fetch_candles_raw(ticker, days=300)
        if len(rows) < 6:
            return None
        zipped = [(r.get('open'), r.get('high'), r.get('low'),
                   r.get('close'), r.get('volume')) for r in rows]
        zipped = [r for r in zipped if all(v is not None for v in r)]
        if len(zipped) < 6:
            return None
        opens   = [r[0] for r in zipped]
        highs   = [r[1] for r in zipped]
        lows    = [r[2] for r in zipped]
        closes  = [r[3] for r in zipped]
        volumes = [r[4] for r in zipped]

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


# ── Per-trade chart context (Strategy describe) ──────────────
def _fetch_trade_chart_context(trade):
    """Fetch daily candles around the trade window and derive chart context:
    pre-trade trend, where entry sat in the recent range, and during the hold:
    max favourable excursion (best paper gain), max adverse excursion (worst
    drawdown), actual trading days held. Returns None on any failure (most
    commonly: trade is older than FMP's history window, or network error)."""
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
        if (now - fetch_start).days > 1800:           # older than ~5y
            return None

        # Use FMP candles; build pre/in-trade bar lists from date strings.
        days_back = max(int((now - fetch_start).total_seconds() / 86400) + 5, 100)
        rows = _fmp_fetch_candles_raw(ticker, days=days_back)
        if not rows:
            return None
        start_ts, end_ts = start_dt.timestamp(), end_dt.timestamp()
        pre_bars, in_bars = [], []
        for r in rows:
            d = r.get('date', '')
            if not d or r.get('close') is None: continue
            try:
                t = datetime.strptime(d[:10], '%Y-%m-%d').timestamp()
            except Exception:
                continue
            bar = {'ts': t, 'h': r.get('high'), 'l': r.get('low'), 'c': r.get('close')}
            if t < start_ts:
                pre_bars.append(bar)
            elif t <= end_ts:
                in_bars.append(bar)

        sl = trade.get('sl')
        tp = trade.get('tp')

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
                # Where each price level sits in the 60-day pre-trade range.
                # 0% = at the 60d low, 100% = at the 60d high, <0 = below low,
                # >100 = above high (extension target). Tells Claude precisely
                # how the trader anchors entries / stops / targets to structure.
                ctx['entry_in_60d_range_pct'] = round((entry - lo) / (hi - lo) * 100, 0)
                if sl is not None:
                    ctx['sl_in_60d_range_pct'] = round((sl - lo) / (hi - lo) * 100, 0)
                if tp is not None:
                    ctx['tp_in_60d_range_pct'] = round((tp - lo) / (hi - lo) * 100, 0)
                ctx['pre_60d_high'] = round(hi, 2)
                ctx['pre_60d_low']  = round(lo, 2)

            # 20-day swing reference: where SL sits vs the most recent swing
            # low, and TP vs the swing high. Captures "stop just below the
            # swing low" / "TP at the prior breakout high" style placement.
            recent20 = pre_bars[-20:]
            if len(recent20) >= 5:
                swing_lo = min(b['l'] for b in recent20 if b['l'] is not None)
                swing_hi = max(b['h'] for b in recent20 if b['h'] is not None)
                if sl is not None and swing_lo > 0:
                    ctx['sl_vs_20d_swing_low_pct'] = round((sl / swing_lo - 1) * 100, 1)
                if tp is not None and swing_hi > 0:
                    ctx['tp_vs_20d_swing_high_pct'] = round((tp / swing_hi - 1) * 100, 1)
                ctx['swing_20d_low']  = round(swing_lo, 2)
                ctx['swing_20d_high'] = round(swing_hi, 2)

            # ATR(14) AT THE TIME OF ENTRY → measures SL/TP distance in volatility
            # units. Tells Claude whether stops are tight (1×ATR) or wide (3×ATR)
            # and whether targets are conservative (1.5×) or extended (5×+).
            if len(pre_bars) >= 16:
                trs = []
                for i in range(-14, 0):
                    h_i = pre_bars[i]['h']
                    l_i = pre_bars[i]['l']
                    pc  = pre_bars[i - 1]['c']
                    if h_i is None or l_i is None or pc is None: continue
                    trs.append(max(h_i - l_i, abs(h_i - pc), abs(l_i - pc)))
                if trs:
                    atr = sum(trs) / len(trs)
                    if atr > 0:
                        if sl is not None:
                            ctx['sl_distance_atr'] = round(abs(entry - sl) / atr, 1)
                        if tp is not None:
                            ctx['tp_distance_atr'] = round(abs(tp - entry) / atr, 1)
                        ctx['atr14_at_entry_pct'] = round(atr / entry * 100, 2)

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

        # Splice in chart-derived context (pre-trade trend, level placement,
        # MFE/MAE during hold, etc.) if we managed to fetch it.
        ctx = (chart_contexts or {}).get(id(t)) if chart_contexts else None
        if ctx:
            bits = []
            if ctx.get('pre_trend_20d_pct') is not None:
                bits.append(f"pre-trend {ctx['pre_trend_20d_pct']:+.1f}% (20d)")
            if ctx.get('entry_in_60d_range_pct') is not None:
                bits.append(f"entry @ {ctx['entry_in_60d_range_pct']:.0f}% of 60d range "
                            f"(${ctx.get('pre_60d_low','?')}–${ctx.get('pre_60d_high','?')})")
            # --- Level placement: where SL/TP sit in the same 60-day range
            #     AND relative to the most recent 20-day swing low/high. ---
            if ctx.get('sl_in_60d_range_pct') is not None:
                sl_bits = [f"SL @ {ctx['sl_in_60d_range_pct']:.0f}% of 60d range"]
                if ctx.get('sl_vs_20d_swing_low_pct') is not None:
                    sl_bits.append(f"{ctx['sl_vs_20d_swing_low_pct']:+.1f}% vs 20d swing-low")
                if ctx.get('sl_distance_atr') is not None:
                    sl_bits.append(f"{ctx['sl_distance_atr']:.1f}× ATR")
                bits.append(', '.join(sl_bits))
            if ctx.get('tp_in_60d_range_pct') is not None:
                tp_bits = [f"TP @ {ctx['tp_in_60d_range_pct']:.0f}% of 60d range"]
                if ctx.get('tp_vs_20d_swing_high_pct') is not None:
                    tp_bits.append(f"{ctx['tp_vs_20d_swing_high_pct']:+.1f}% vs 20d swing-high")
                if ctx.get('tp_distance_atr') is not None:
                    tp_bits.append(f"{ctx['tp_distance_atr']:.1f}× ATR")
                bits.append(', '.join(tp_bits))
            if ctx.get('atr14_at_entry_pct') is not None:
                bits.append(f"ATR14 at entry {ctx['atr14_at_entry_pct']:.2f}%")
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


# ── Triage (Find Setups + Auto-Scan share this) ───────────────
def triage_setups(description, snapshots, requested=None, failed=None,
                  source_label='watchlist'):
    """Shared Claude triage + response shaping used by both /find (watchlist) and
    /find-auto (market screener). `source_label` only changes a single word in
    the user prompt so Claude's framing matches the data source."""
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

    label_upper = source_label.upper()
    user = (f"STRATEGY:\n{description}\n\n"
            f"{label_upper} — CURRENT SNAPSHOTS ({len(snapshots)} tickers):\n"
            + "\n".join(snap_lines)
            + "\n\nTriage every ticker into the three buckets now. Return the JSON object.")

    # max_tokens budget reasoning:
    #   • The prompt caps reasoning at 220/180/120 chars per bucket.
    #   • An 80-ticker watchlist worst-case = 80 × ~280 chars (with metadata
    #     and JSON structure) ≈ 22,400 chars ≈ ~6,000 tokens.
    #   • 8,000 gives a ~33% safety margin so we don't slice mid-string.
    #   Haiku 4.5's max output is well above 8K, so no model-side cap hit.
    raw, err = claude_call(_SYS_STRATEGY_TRIAGE, user,
                           max_tokens=8000, temperature=0, timeout=120)
    if err:
        return json_error(502, err)
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as je:
        # A truncated response is the most common JSON failure here — tail of
        # the message gets cut mid-string when output is over budget. Surface
        # a hint so the user knows to retry with a smaller watchlist if it
        # ever recurs after the 8K bump.
        hint = (' (response looks truncated — try a smaller watchlist)'
                if not raw.rstrip().endswith('}') else '')
        return json_error(502, f'Claude returned invalid JSON: {je}{hint}; raw: {raw[:300]}')
    if not isinstance(result, dict):
        return json_error(502, 'Claude response was not a JSON object.')

    # Attach the live snapshot to every classified ticker so the UI can show it.
    snap_by_ticker = {s['ticker']: s for s in snapshots}
    for bucket in ('buy_now', 'setting_up', 'not_worth'):
        arr = result.get(bucket) or []
        if not isinstance(arr, list):
            arr = []
            result[bucket] = arr
        for item in arr:
            if isinstance(item, dict) and item.get('ticker') in snap_by_ticker:
                item['snapshot'] = snap_by_ticker[item['ticker']]

    # ── Sanitize the buy_now bucket. ──
    # Claude sometimes puts "don't actually trade this" entries in buy_now
    # with null prices and a contradicting warning. The user then sees an
    # empty card. Demote any such entry to not_worth, carrying the warning
    # text across as the reason so the user still sees the AI's reasoning.
    CONTRADICT_KEYWORDS = (
        'do not chase', "don't chase", 'do not trade', "don't trade",
        'not met', 'already extended', 'too extended', 'avoid', 'skip',
        'not a buy', 'not buy', 'wait for', 'criteria not',
    )
    kept_buy_now = []
    for item in result.get('buy_now') or []:
        if not isinstance(item, dict):
            continue
        entry = item.get('suggested_entry')
        sl    = item.get('suggested_sl')
        tp    = item.get('suggested_tp')
        warn  = (item.get('warning') or '').lower()
        prices_ok = all(
            isinstance(v, (int, float)) and math.isfinite(float(v)) and v > 0
            for v in (entry, sl, tp)
        )
        # Long-side sanity: must be SL < entry < TP. Reject obviously bad triples.
        ordering_ok = prices_ok and (sl < entry < tp)
        contradicts = any(kw in warn for kw in CONTRADICT_KEYWORDS)

        if prices_ok and ordering_ok and not contradicts:
            # ── Recompute R:R from the price triple. ──
            # LLMs are unreliable at exact float arithmetic; trust the
            # numbers but never trust the math done on them. This also
            # guarantees consistency with the displayed entry/SL/TP.
            risk   = float(entry) - float(sl)
            reward = float(tp) - float(entry)
            item['rr'] = round(reward / risk, 2) if risk > 0 else None
            kept_buy_now.append(item)
        else:
            # Move to not_worth with a concise reason explaining what happened.
            reason_parts = []
            if not prices_ok:
                reason_parts.append('AI did not provide valid entry/SL/TP')
            elif not ordering_ok:
                reason_parts.append('AI returned invalid price ordering '
                                    '(must be SL < entry < TP)')
            if contradicts:
                reason_parts.append(item.get('warning') or item.get('reasoning') or 'avoid')
            if not reason_parts:
                reason_parts.append(item.get('reasoning') or 'AI flagged but did not commit')
            result.setdefault('not_worth', []).append({
                'ticker':    item.get('ticker'),
                'reasoning': '; '.join(reason_parts)[:200],
                'snapshot':  item.get('snapshot'),
            })
    result['buy_now'] = kept_buy_now

    # Anything Claude dropped entirely → quietly add to not_worth so the
    # user always sees every ticker they submitted.
    classified = set()
    for bucket in ('buy_now', 'setting_up', 'not_worth'):
        for item in result.get(bucket) or []:
            if isinstance(item, dict) and item.get('ticker'):
                classified.add(item['ticker'])
    for s in snapshots:
        if s['ticker'] not in classified:
            result.setdefault('not_worth', []).append({
                'ticker':    s['ticker'],
                'reasoning': '(model did not classify; treated as no setup)',
                'snapshot':  s,
            })

    return json_ok({
        'buy_now':       result.get('buy_now',    []),
        'setting_up':    result.get('setting_up', []),
        'not_worth':     result.get('not_worth',  []),
        'scanned_count': len(snapshots),
        'requested':     requested if requested is not None else len(snapshots),
        'failed':        failed or [],
    })


# ── FMP screener (Auto-Scan Market) ───────────────────────────
def _run_fmp_screener(filters, hard_limit=200):
    """Run FMP's /stock-screener for one or more sectors and return the merged list."""
    if not FMP_KEY:
        return [], 'FMP_KEY not configured'
    if not isinstance(filters, dict):
        return [], 'filters must be an object'

    base = {
        'apikey':             FMP_KEY,
        'country':            'US',
        'isActivelyTrading':  'true',
        'isFund':             'false',
    }
    # Translate our filter keys → FMP query params.
    if filters.get('min_market_cap') is not None: base['marketCapMoreThan']  = int(filters['min_market_cap'])
    if filters.get('max_market_cap') is not None: base['marketCapLowerThan'] = int(filters['max_market_cap'])
    if filters.get('min_price')      is not None: base['priceMoreThan']      = float(filters['min_price'])
    if filters.get('max_price')      is not None: base['priceLowerThan']     = float(filters['max_price'])
    if filters.get('min_avg_volume') is not None: base['volumeMoreThan']     = int(filters['min_avg_volume'])
    if filters.get('exchange'):                   base['exchange']           = filters['exchange']
    if filters.get('exclude_etfs', True):         base['isEtf']              = 'false'

    sectors = filters.get('sectors') or []
    per_sector_limit = min(hard_limit, 100)
    base['limit'] = per_sector_limit

    # /stable/ migration: the screener was renamed from "stock-screener" to
    # "company-screener". Parameter names are the same.
    url = f'{FMP}/company-screener'
    try:
        if sectors and len(sectors) > 1:
            # FMP accepts only one sector per call → parallel fetch per sector, dedupe.
            results, seen = [], set()
            def fetch_one(s):
                p = dict(base)
                p['sector'] = s
                try:
                    r = HTTP.get(url, params=p, timeout=15)
                    return r.json() if r.status_code == 200 else []
                except Exception:
                    return []
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
                for sector_results in ex.map(fetch_one, sectors):
                    for item in (sector_results or []):
                        sym = item.get('symbol')
                        if sym and sym not in seen:
                            seen.add(sym)
                            results.append(item)
            return results[:hard_limit], None
        elif sectors:
            base['sector'] = sectors[0]
            r = HTTP.get(url, params=base, timeout=20)
            if r.status_code != 200:
                return [], f'FMP HTTP {r.status_code}'
            return (r.json() or [])[:hard_limit], None
        else:
            r = HTTP.get(url, params=base, timeout=20)
            if r.status_code != 200:
                return [], f'FMP HTTP {r.status_code}'
            return (r.json() or [])[:hard_limit], None
    except Exception as e:
        return [], str(e)


def _apply_technical_filters(snapshots, filters):
    """Cut the post-fetch snapshot list by technicals FMP can't express
    (RSI, SMA distance, pattern flags, volume ratio, range proximity)."""
    f = filters or {}
    out = []
    for s in snapshots:
        # RSI band
        rsi = s.get('rsi14')
        if f.get('min_rsi14') is not None and (rsi is None or rsi < f['min_rsi14']): continue
        if f.get('max_rsi14') is not None and (rsi is None or rsi > f['max_rsi14']): continue

        # SMA50 distance band
        d50 = s.get('dist_sma50_pct')
        if f.get('min_vs_sma50_pct') is not None and (d50 is None or d50 < f['min_vs_sma50_pct']): continue
        if f.get('max_vs_sma50_pct') is not None and (d50 is None or d50 > f['max_vs_sma50_pct']): continue

        # 20-day return band
        r20 = s.get('20d_return_pct')
        if f.get('min_20d_return_pct') is not None and (r20 is None or r20 < f['min_20d_return_pct']): continue
        if f.get('max_20d_return_pct') is not None and (r20 is None or r20 > f['max_20d_return_pct']): continue

        # Volume ratio
        vr = s.get('volume_ratio')
        if f.get('min_volume_ratio') is not None and (vr is None or vr < f['min_volume_ratio']): continue

        # Range proximity (within 5%)
        if f.get('must_be_near_3mo_high'):
            d = s.get('pct_from_3mo_high')
            if d is None or d < -5: continue
        if f.get('must_be_near_3mo_low'):
            d = s.get('pct_from_3mo_low')
            if d is None or d > 5: continue

        # Required patterns: at least one must be present.
        req = f.get('required_patterns') or []
        if req:
            present = set(s.get('patterns') or [])
            if not any(p in present for p in req):
                continue

        out.append(s)
    return out


# ── Watchlist → screener filters (Auto-Scan Market) ───────────
# Derives an FMP screener filter spec from the user's watchlist by finding
# the technical characteristics a MAJORITY of the watchlist shares.
#
# Pipeline that consumes this:
#   1. User's watchlist tickers → _fetch_ticker_snapshot per ticker
#   2. THIS FUNCTION → filter spec
#   3. _run_fmp_screener(filters) → broad universe of candidates
#   4. _apply_technical_filters(snapshots, filters) → cut by RSI/SMA/etc.
#   5. triage_setups(description, survivors) → final BUY_NOW/SETTING_UP buckets
#
# The strategy description still drives step 5 (the per-ticker triage).
# This step just narrows the universe of tickers Claude has to consider,
# using *what the user actually likes* (their watchlist) rather than what
# Claude inferred from their trade journal.
def _derive_filters_from_snapshots(snapshots, majority_threshold=0.5):
    """Aggregate a watchlist's technical snapshots into a screener filter spec.

    For each filterable field (price, RSI, SMA50 distance, volume, range
    proximity, candle patterns) we compute the watchlist's typical range or
    majority preference and translate it into an FMP screener parameter.

    The output is a dict consumed by `_run_fmp_screener` (server-side, FMP
    parameters) AND `_apply_technical_filters` (Python-side, post-fetch).
    """
    n = len(snapshots)
    if n == 0:
        return {}

    # Helpers — `band` returns a padded [low, high] from the 20th–80th
    # percentile of valid values, so a single outlier on either side doesn't
    # collapse the band to nothing. `majority` returns True when ≥ the
    # configured share of the watchlist matches a predicate.
    def percentile(sorted_vals, pct):
        if not sorted_vals: return None
        idx = max(0, min(len(sorted_vals) - 1, int(pct * (len(sorted_vals) - 1))))
        return sorted_vals[idx]
    def band(field, pad, lo_floor=None, hi_ceiling=None):
        vals = sorted(s[field] for s in snapshots if s.get(field) is not None)
        if len(vals) < n * majority_threshold:
            return None, None
        lo = percentile(vals, 0.20) - pad
        hi = percentile(vals, 0.80) + pad
        if lo_floor   is not None: lo = max(lo_floor,   lo)
        if hi_ceiling is not None: hi = min(hi_ceiling, hi)
        return lo, hi
    def majority(predicate):
        return sum(1 for s in snapshots if predicate(s)) >= n * majority_threshold

    filters = {
        'exclude_etfs': True,
        # Cap the deep-analysis batch — same default as the old description-
        # driven flow. User can tighten / widen by hand if needed.
        'max_results': 60,
    }

    # ── Price range ──
    # Pad outward (50% below low, 50% above high) so we surface adjacent
    # cheaper / pricier alternatives, not just exact-match prices.
    prices = sorted(s['price'] for s in snapshots if s.get('price'))
    if prices:
        lo_p = percentile(prices, 0.10) * 0.5
        hi_p = percentile(prices, 0.90) * 1.5
        filters['min_price'] = max(1.0, round(lo_p, 2))
        filters['max_price'] = round(hi_p, 2)
    else:
        filters['min_price'] = 5

    # ── Liquidity floor ──
    # At least half the watchlist's median 20-day average volume — keeps the
    # screener from surfacing untradeable junk while still allowing slightly
    # less-liquid alternatives.
    vols = sorted(s.get('avg_volume_20d') or 0 for s in snapshots)
    if vols:
        median_vol = vols[len(vols) // 2]
        filters['min_avg_volume'] = max(500_000, int(median_vol * 0.5))

    # ── SMA50 distance band ──
    # "Where in the trend does the watchlist sit?" If mostly above SMA50,
    # candidates should also be above. ±10pp padding tolerates spread.
    lo, hi = band('dist_sma50_pct', pad=10)
    if lo is not None:
        filters['min_vs_sma50_pct'] = round(lo, 1)
        filters['max_vs_sma50_pct'] = round(hi, 1)

    # ── RSI band ──
    # Same percentile + padding logic. Clamps to 0..100.
    lo, hi = band('rsi14', pad=10, lo_floor=0, hi_ceiling=100)
    if lo is not None:
        filters['min_rsi14'] = round(lo)
        filters['max_rsi14'] = round(hi)

    # ── 20-day return band ──
    # Captures recent momentum direction (positive vs negative momentum bias).
    lo, hi = band('20d_return_pct', pad=5)
    if lo is not None:
        filters['min_20d_return_pct'] = round(lo, 1)
        filters['max_20d_return_pct'] = round(hi, 1)

    # ── Range proximity preference ──
    # If majority are near 3mo HIGH → user likes breakouts → required
    # If majority are near 3mo LOW  → user likes mean-reversion → required
    # If split, neither flag is set so the screener doesn't over-constrain.
    near_high = majority(lambda s: (s.get('pct_from_3mo_high') is not None
                                    and s['pct_from_3mo_high'] >= -10))
    near_low  = majority(lambda s: (s.get('pct_from_3mo_low')  is not None
                                    and s['pct_from_3mo_low']  <= 10))
    if   near_high: filters['must_be_near_3mo_high'] = True
    elif near_low:  filters['must_be_near_3mo_low']  = True

    # ── Volume-participation floor ──
    # If majority show today-vs-20d-avg ratio ≥ 1.0, require participation.
    if majority(lambda s: (s.get('volume_ratio') is not None
                           and s['volume_ratio'] >= 1.0)):
        filters['min_volume_ratio'] = 1.0

    # ── Required candle patterns ──
    # Any pattern that appears in a majority of the watchlist becomes a hard
    # requirement on candidates. With a small (< 4-ticker) watchlist this can
    # be over-aggressive — that's a user-education issue, not a code issue.
    pattern_counts = {}
    for s in snapshots:
        for p in (s.get('patterns') or []):
            pattern_counts[p] = pattern_counts.get(p, 0) + 1
    common = [p for p, c in pattern_counts.items() if c >= n * majority_threshold]
    if common:
        filters['required_patterns'] = common

    return filters
