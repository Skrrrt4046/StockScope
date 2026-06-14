"""
StockScope — Claude (Anthropic API) wrapper.

This module owns every outbound call to api.anthropic.com. It centralizes:
  • The nine system prompts (_SYS_*) that drive every AI feature
  • A single claude_call() helper so the HTTP boilerplate exists in one place
  • Self-contained feature functions for news summary, events extraction,
    statistical-analysis summary, screener-filter generation, company
    descriptions, transcript summaries, and the home-page market brief
  • _build_metrics_brief() — the prompt-builder for the analysis summary

What does NOT live here:
  • The strategy-describe and strategy-triage orchestration (they live in
    routes.py and strategy.py respectively, because the bulk of those flows
    is data shaping). They import the prompts + claude_call from here.

Swap models, add retry logic, log token usage → one file to change.
"""
import json
from datetime import datetime, timedelta

import cache
from config import ANTHROPIC_KEY, HTTP, FMP_SECTORS, json_ok, json_error
from fmp import (
    _fmp_get, _fmp_to_news, _earnings_history_data,
    market_indexes, market_sectors, market_movers, market_news, market_calendar,
)


# ─────────────────────────────────────────────────────────────
# Claude HTTP helper
# ─────────────────────────────────────────────────────────────
# Single chokepoint for every Anthropic call. Returns (raw_text, None) on
# success or (None, error_msg) on failure. Callers decide how to handle the
# error (Flask 502 vs inline placeholder string vs None).
_CLAUDE_URL    = 'https://api.anthropic.com/v1/messages'
_CLAUDE_MODEL  = 'claude-haiku-4-5-20251001'
_CLAUDE_HEADERS = {
    'anthropic-version': '2023-06-01',
    'content-type':      'application/json',
}


def claude_call(system, user, max_tokens, *, temperature=None, timeout=30):
    """Call Claude with a system prompt + user message. Returns (text, None)
    on success, (None, "error message") on failure. Strips ```fences``` from
    the response so callers can json.loads(text) directly when the prompt
    asks for JSON output."""
    if not ANTHROPIC_KEY:
        return None, 'ANTHROPIC_KEY not configured'

    payload = {
        'model':      _CLAUDE_MODEL,
        'max_tokens': max_tokens,
        'system':     system,
        'messages':   [{'role': 'user', 'content': user}],
    }
    if temperature is not None:
        payload['temperature'] = temperature

    try:
        cr = HTTP.post(
            _CLAUDE_URL,
            headers={**_CLAUDE_HEADERS, 'x-api-key': ANTHROPIC_KEY},
            json=payload,
            timeout=timeout,
        )
        if cr.status_code != 200:
            return None, f'Claude API error {cr.status_code}: {cr.text[:200]}'
        text = cr.json()['content'][0]['text'].strip()
        # Strip ```json fences``` so JSON-mode callers can parse directly.
        if text.startswith('```'):
            text = text.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
        return text, None
    except Exception as e:
        return None, str(e)


# ─────────────────────────────────────────────────────────────
# Feature 1 — News summary
# ─────────────────────────────────────────────────────────────
_SYS_SUMMARIZE_NEWS = (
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


def summarize_news(ticker, from_date, to_date):
    """Fetch news headlines in [from_date, to_date], ask Claude to extract the
    2-4 events that meaningfully moved the price. Returns a Flask response."""
    if not ANTHROPIC_KEY:
        return json_error(503, 'Set ANTHROPIC_KEY to enable AI summaries')
    try:
        raw = (_fmp_get('/news/stock', symbols=ticker, **{'from': from_date, 'to': to_date}, limit=50)
               or _fmp_get('/news/stock', symbols=ticker, limit=50) or [])
        articles = _fmp_to_news(raw)
    except Exception as e:
        return json_error(502, f'Failed to fetch news: {e}')

    # Restrict to the requested window — the fallback fetch has no date filter,
    # so articles from outside the period must be dropped before returning them.
    if from_date or to_date:
        try:
            from_ts = datetime.strptime(from_date, '%Y-%m-%d').timestamp() if from_date else 0
            to_ts   = datetime.strptime(to_date,   '%Y-%m-%d').timestamp() if to_date   else float('inf')
            to_ts  += 86400  # include the full end day
            articles = [a for a in articles if from_ts <= a.get('datetime', 0) <= to_ts]
        except ValueError:
            pass

    # Fetch earnings reports whose report date falls within the range. Reuse the
    # same source as the chart markers (`_earnings_history_data`) so a window
    # selected around a visible earnings marker always captures that earnings —
    # its 'date' is the report date the chart draws, not the raw fiscal period.
    earnings_lines = []
    try:
        for item in _earnings_history_data(ticker):
            d = item.get('date', '')
            if not d: continue
            if from_date and d < from_date: continue
            if to_date and d > to_date: continue
            actual   = item.get('actual')
            estimate = item.get('estimate')
            if actual is None: continue   # not yet reported
            surprise = item.get('surprise')
            if surprise is None and estimate not in (None, 0):
                try: surprise = (actual - estimate) / abs(estimate) * 100
                except Exception: pass
            line = f'[{d}] Earnings report: EPS ${actual:.2f}'
            if estimate is not None:
                line += f' vs est ${estimate:.2f}'
            if surprise is not None:
                beat = 'beat' if surprise > 0 else ('missed' if surprise < 0 else 'met')
                line += f' ({surprise:+.1f}% — {beat} estimates)'
            earnings_lines.append(line)
    except Exception:
        pass

    no_news_line = f'No news found for {ticker} between {from_date} and {to_date}.'
    has_content  = bool(articles) or bool(earnings_lines)
    if not has_content:
        # `noContent` lets the route skip metering an empty analysis (a quiet
        # period that surfaced no news or earnings shouldn't burn a free use).
        return json_ok({'summary': no_news_line, 'articles': [], 'noContent': True})

    lines = []
    for a in articles[:40]:
        dt = datetime.utcfromtimestamp(a.get('datetime', 0)).strftime('%Y-%m-%d')
        lines.append(f'- [{dt}] {a.get("headline", "")} ({a.get("source", "")})')

    earnings_section = (
        'EARNINGS REPORTS IN THIS PERIOD:\n' + '\n'.join(f'- {l}' for l in earnings_lines)
        if earnings_lines else 'EARNINGS REPORTS IN THIS PERIOD:\nNone'
    )

    prompt = (
        f'TICKER: {ticker}\n'
        f'PERIOD: {from_date} to {to_date}\n\n'
        'CANDIDATE HEADLINES (some may be off-topic — ignore those silently):\n'
        + ('\n'.join(lines) if lines else '(none)') +
        f'\n\n{earnings_section}\n\n'
        f'TASK: From the candidate headlines and any earnings reports above, identify the key '
        f'events for {ticker} in this period. For headlines, keep only those clearly about '
        f'{ticker} (the company itself, its products, its leadership, its filings, its earnings, '
        'or its direct parent/subsidiary) — discard headlines about other tickers, generic sector '
        'commentary, market wraps, or unrelated companies. Always include earnings reports as a '
        'bullet if any are listed above.\n\n'
        'OUTPUT (A) — if at least one headline or earnings report is present:\n'
        'Emit 2–4 markdown bullets, one per key event that meaningfully moved the price. '
        'Format each exactly:\n'
        '- [+] **Event title (date):** One sentence on what happened and how it likely moved the stock.\n'
        '[+] = price-up event, [-] = price-down event, [~] = neutral/mixed. '
        'No intro line, no closing line, no commentary outside the bullets.\n\n'
        'OUTPUT (B) — if ZERO headlines survive filtering AND no earnings reports:\n'
        f'Emit this single line verbatim and nothing else:\n{no_news_line}'
    )

    text, err = claude_call(_SYS_SUMMARIZE_NEWS, prompt, max_tokens=350, timeout=30)
    if err:
        return json_error(502, err)
    return json_ok({'summary': text, 'articles': articles[:20]})


# ─────────────────────────────────────────────────────────────
# Feature 2 — Upcoming events
# ─────────────────────────────────────────────────────────────
_SYS_EVENTS_EXTRACT = (
    'You are a financial event extractor. '
    'Output ONLY a valid JSON array — no markdown, no code fences, no explanation. '
    'Each element has exactly two string keys: "date" (YYYY-MM-DD) and "event" (≤60 chars). '
    'If nothing is found output the empty array [].'
)

def upcoming_events(ticker):
    """Combine confirmed earnings/dividend calendar entries with recent news,
    ask Claude to list catalysts in the next 90 days. Returns a Flask response.

    The result is cached in the shared Redis store (cache.get_or_fetch) so a
    refresh within the same Eastern day doesn't re-charge tokens; the entry
    resets at the end of each US/Eastern day."""
    if not ANTHROPIC_KEY:
        return json_error(503, 'Set ANTHROPIC_KEY to enable Upcoming Events')

    today     = datetime.utcnow()
    from_date = today.strftime('%Y-%m-%d')
    to_date   = (today + timedelta(days=90)).strftime('%Y-%m-%d')

    def _produce():
        """Do the FMP + Claude work. Returns the events list (possibly empty —
        a valid 'no catalysts' answer) on success, or None on failure so the
        failure isn't cached and the next request retries."""
        earnings_lines = []
        # FMP earnings calendar (next 90 days, filtered to this ticker).
        try:
            cal = _fmp_get('/earnings-calendar', **{'from': from_date, 'to': to_date}) or []
            for e in cal:
                if not isinstance(e, dict): continue
                if e.get('symbol', '').upper() != ticker.upper(): continue
                d  = e.get('date', '')
                if not d or not (from_date <= d <= to_date): continue
                # Derive quarter / year from fiscalDateEnding if present.
                fisc = e.get('fiscalDateEnding') or d
                try:
                    y = int(fisc[:4]); m = int(fisc[5:7]); q = (m - 1) // 3 + 1
                except Exception:
                    y, q = '', ''
                time_hint = e.get('time') or ''   # FMP gives 'amc'/'bmo' in `time`
                when = ('Before Market Open' if time_hint == 'bmo'
                        else 'After Market Close' if time_hint == 'amc' else '')
                earnings_lines.append(
                    f"- CONFIRMED {d}: Q{q} {y} Earnings"
                    + (f' ({when})' if when else ''))
        except Exception as ex:
            print(f'  [events fmp earnings] {ex}')

        # FMP dividends calendar — ex-dividend + payment dates inside window.
        try:
            divs = _fmp_get('/dividends-calendar', **{'from': from_date, 'to': to_date}) or []
            for d in divs:
                if not isinstance(d, dict): continue
                if d.get('symbol', '').upper() != ticker.upper(): continue
                ex_d  = d.get('date') or d.get('exDate') or ''
                pay_d = d.get('paymentDate') or ''
                if ex_d and from_date <= ex_d <= to_date:
                    earnings_lines.append(f'- CONFIRMED {ex_d}: Ex-Dividend Date')
                if pay_d and from_date <= pay_d <= to_date:
                    earnings_lines.append(f'- CONFIRMED {pay_d}: Dividend Payment Date')
        except Exception as ex:
            print(f'  [events fmp dividends] {ex}')

        # Recent news headlines (last 60d) for inferring future catalysts.
        news_lines = []
        try:
            news_from = (today - timedelta(days=60)).strftime('%Y-%m-%d')
            raw = _fmp_get('/news/stock', symbols=ticker, **{'from': news_from, 'to': from_date}, limit=25) or []
            articles = _fmp_to_news(raw)[:25]
            for a in articles:
                dt = datetime.utcfromtimestamp(a.get('datetime', 0)).strftime('%Y-%m-%d')
                news_lines.append(f'- [{dt}] {a.get("headline", "")}')
        except Exception as ex:
            print(f'  [events news] {ex}')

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

        text, err = claude_call(_SYS_EVENTS_EXTRACT, prompt, max_tokens=600, temperature=0, timeout=30)
        if err:
            print(f'  [events] Claude error: {err}')
            return None
        try:
            events = json.loads(text)
        except json.JSONDecodeError as ex:
            print(f'  [events] Claude returned invalid JSON: {ex}')
            return None

        # Filter out past events. Despite the prompt asking for next-90-day
        # events only, Claude occasionally includes recently-passed catalysts
        # (an earnings date from last week, etc.). The UI labels this section
        # "Upcoming Events" — anything with date < today shouldn't appear.
        # `from_date` is today (UTC) in YYYY-MM-DD form, matching the date
        # strings Claude emits, so lexical string comparison is correct here.
        events = [e for e in events
                  if isinstance(e, dict)
                  and isinstance(e.get('date'), str)
                  and e['date'] >= from_date]
        # Re-sort by date ascending in case Claude didn't.
        events.sort(key=lambda e: e.get('date', ''))
        return events

    # Shared cross-worker cache, reset at the end of the Eastern day.
    events = cache.get_or_fetch(f'events:{ticker.upper()}',
                                cache.seconds_until_eod_eastern(), _produce)
    if events is None:
        return json_error(502, 'Failed to load upcoming events')
    return json_ok({'events': events})


# ─────────────────────────────────────────────────────────────
# Feature 3 — Strategy analysis prose summary
# ─────────────────────────────────────────────────────────────
# Takes the dict produced by analyze.compute_metrics() and turns it into
# a decision-oriented bullet-point write-up for the trader. Returns plain
# text or None if Claude is unavailable / errors (analyze never blocks
# on the AI summary — it's a nice-to-have).
_SYS_ANALYSIS_SUMMARY = (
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


def _build_metrics_brief(m, trades):
    """Render the metrics dict + user notes into a single text block the
    analysis-summary prompt consumes. Kept here because its sole consumer
    is analysis_summary() — moving it to analyze.py would create an
    analyze → ai → analyze import cycle."""
    import math
    from analyze import ANALYSIS_RUIN_THRESHOLD  # local import — analyze does not import ai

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


def analysis_summary(metrics, trades):
    """Return Claude's prose write-up of the analysis. Never raises — returns
    None if ANTHROPIC_KEY is missing, or a "(AI summary unavailable: …)"
    placeholder string on API failure. The analyzer treats this as optional."""
    if not ANTHROPIC_KEY:
        return None
    brief = _build_metrics_brief(metrics, trades)
    text, err = claude_call(
        _SYS_ANALYSIS_SUMMARY,
        f'Strategy metrics:\n\n{brief}',
        max_tokens=1200,
        timeout=45,
    )
    if err:
        return f"(AI summary unavailable: {err.split(':')[0]})"
    return text


# ─────────────────────────────────────────────────────────────
# Feature 4 — Strategy describe (prompt only)
# ─────────────────────────────────────────────────────────────
# The /api/strategy/describe handler in routes.py builds the user prompt
# (it has all the trade data + chart contexts on hand) and calls
# claude_call(_SYS_STRATEGY_DESCRIBE, user_text, max_tokens=1500).
_SYS_STRATEGY_DESCRIBE = (
    "You are an expert trading coach analyzing a trader's actual trades to "
    "identify their strategy. The trades include both CLOSED (with known "
    "outcomes) and OPEN trades (entry/SL/TP only — outcome not yet known). "
    "For each trade you also have CHART CONTEXT derived from the actual "
    "daily candles around that trade. Each 'chart:' line may contain:\n"
    "  • pre-trend (20d): % change in the 20 trading days BEFORE entry\n"
    "  • entry @ X% of 60d range: where the entry sat in the 60-day pre-trade "
    "range (0% = at the low, 100% = at the high). The two $ values show the\n"
    "    actual 60-day low and high anchoring that percentage.\n"
    "  • SL @ X% of 60d range, ±Y% vs 20d swing-low, Z× ATR:\n"
    "      — same range scale for SL (negative % = SL placed below the 60-day low)\n"
    "      — '±Y% vs 20d swing-low' shows whether SL sits inside, at, or below the\n"
    "         most recent 20-day swing low (negative = below). Tells you whether\n"
    "         this trader places stops 'just below structure' vs 'wide of the noise'.\n"
    "      — 'Z× ATR' is the SL distance from entry expressed in units of recent\n"
    "         volatility (ATR14 at entry). 0.5-1.5× = tight stop, 2-3× = normal,\n"
    "         4×+ = very wide. Critical for understanding how this trader sizes risk.\n"
    "  • TP @ X% of 60d range, ±Y% vs 20d swing-high, Z× ATR:\n"
    "      — mirror of SL. >100% range means TP placed beyond the 60-day high\n"
    "         (breakout/extension target). '+Y% vs 20d swing-high' >0 = target above\n"
    "         the recent peak. ATR multiple tells you reward sizing.\n"
    "  • ATR14 at entry: the volatility regime when this trade was opened\n"
    "  • MFE / MAE during hold: peak gain / worst drawdown while holding\n"
    "  • trading days held: actual market days the position was open\n\n"
    "Use this chart context to identify WHAT TYPE of setup AND HOW THE TRADER "
    "STRUCTURES RISK. Examples of distinctions you should now be able to make:\n"
    "  — 'enters near 60d highs in uptrends, with SL just below 20d swing-low "
    "(tight ~1× ATR stop), TP at 1.5-2× ATR extension'\n"
    "  — 'buys oversold pullbacks (entry near 20-30% of 60d range) with WIDE "
    "stops (3× ATR) and TP at the prior 60d high'\n"
    "  — 'breakout strategy: entries >95% of 60d range, TP set 1× ATR above the "
    "20d swing high, SL at the breakout level'\n\n"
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
    "How the trader sets SL: distance from entry (typical ATR multiple range), "
    "placement relative to chart structure (above/below the 20-day swing low, "
    "inside/outside the 60-day range), and any variation across trades.\n\n"
    "## Take Profit Logic\n"
    "How the trader sets TP: ATR-multiple of reward, placement relative to the "
    "20-day swing high or 60-day range (at/beyond prior highs, at fixed R:R, "
    "at extension targets), and consistency across trades.\n\n"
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


# ─────────────────────────────────────────────────────────────
# Feature 5 — Strategy triage / Find Setups (prompt only)
# ─────────────────────────────────────────────────────────────
# strategy._triage_snapshots_and_respond builds the user prompt from the
# computed snapshots and calls claude_call(_SYS_STRATEGY_TRIAGE, user, …).
_SYS_STRATEGY_TRIAGE = (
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
    "                  Must propose concrete entry, SL, and TP prices — ALL THREE "
    "                  numbers required, no nulls. If you find yourself wanting to "
    "                  warn 'don't chase' / 'do not trade' / 'already extended' / "
    "                  'criteria not met' — that means the answer is NOT_WORTH, NOT "
    "                  buy_now with a warning. The `warning` field is for minor "
    "                  caveats on an otherwise-valid setup (e.g., 'earnings in 5 days')."
    "                  It is NEVER for contradicting the bucket.\n"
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


# ─────────────────────────────────────────────────────────────
# Feature 6 — Screener filter generation (Auto-Scan Market)
# ─────────────────────────────────────────────────────────────
_SYS_STRATEGY_FILTERS = (
    "You are translating a trader's strategy description into a stock-screener "
    "filter spec. Output ONLY a JSON object — no commentary, no code fences. "
    "Omit any key you're unsure about (omitting is far better than guessing wrong).\n\n"
    "Possible keys (all optional):\n"
    "  sectors: array of strings, each EXACTLY from this list: " + ', '.join(FMP_SECTORS) + "\n"
    "  exchange: 'NASDAQ' or 'NYSE' or 'AMEX' (omit to include all)\n"
    "  min_price: number USD\n"
    "  max_price: number USD\n"
    "  min_avg_volume: integer (shares)\n"
    "  min_market_cap: integer USD (e.g. 1000000000 for $1B)\n"
    "  max_market_cap: integer USD\n"
    "  exclude_etfs: boolean (default true)\n"
    "  min_rsi14: number 0-100\n"
    "  max_rsi14: number 0-100\n"
    "  min_vs_sma50_pct: number (0 = must be above SMA50)\n"
    "  max_vs_sma50_pct: number\n"
    "  min_20d_return_pct: number\n"
    "  max_20d_return_pct: number\n"
    "  min_volume_ratio: number (today vs 20d avg)\n"
    "  must_be_near_3mo_high: boolean (within 5% of 3mo high)\n"
    "  must_be_near_3mo_low: boolean (within 5% of 3mo low)\n"
    "  required_patterns: array of strings, any of: "
    "['20d_breakout','20d_breakdown','bullish_engulfing','bearish_engulfing',"
    "'hammer','shooting_star','RSI_oversold','RSI_overbought',"
    "'strong_5d_uptrend','strong_5d_downtrend','gap_up','gap_down']\n"
    "  max_results: integer 20-100 (default 60)\n\n"
    "Guidance for mapping common strategies:\n"
    "  - Breakout         → must_be_near_3mo_high OR required_patterns=['20d_breakout']; "
    "min_vs_sma50_pct≥0; min_volume_ratio≥1.0\n"
    "  - Pullback-in-uptrend → min_vs_sma50_pct≥0; min_rsi14=35; max_rsi14=55\n"
    "  - Mean-reversion   → max_rsi14=35; max_vs_sma50_pct=-5 or required_patterns=['RSI_oversold']\n"
    "  - Breakdown/short  → mirror breakout (must_be_near_3mo_low / required_patterns=['20d_breakdown'])\n\n"
    "Set min_price ≥ 5 and min_avg_volume ≥ 500000 by default — keeps out illiquid junk. "
    "Don't be so restrictive that the screener returns 0 results: leave breathing room."
)


def generate_filters_from_description(description):
    """Ask Claude to translate a strategy description into a JSON filter spec.
    Returns (filters_dict, None) on success or (None, error_msg)."""
    user = (f"STRATEGY DESCRIPTION:\n{description.strip()}\n\n"
            "Emit the JSON filter spec now.")
    text, err = claude_call(
        _SYS_STRATEGY_FILTERS, user,
        max_tokens=1200, temperature=0, timeout=45,
    )
    if err:
        return None, err
    try:
        filters = json.loads(text)
    except json.JSONDecodeError as je:
        return None, f'Claude returned invalid JSON: {je}'
    if not isinstance(filters, dict):
        return None, 'Claude did not return a JSON object'
    return filters, None


# ─────────────────────────────────────────────────────────────
# Feature 7 — Company description reformatter (Fundamentals page)
# ─────────────────────────────────────────────────────────────
# FMP's `profile.description` is one dense paragraph (sometimes 500+ words).
# Claude breaks it into 2-4 short paragraphs + optional bullet lists of
# segments/products, WITHOUT inventing or omitting facts. Result is cached
# per-ticker for the lifetime of the process.
_SYS_COMPANY_DESCRIPTION = (
    "You are summarizing a company description for display in a stock "
    "research tool. The source is one dense, exhaustive paragraph. Your "
    "job is to distill it into a scannable, concise summary.\n\n"
    "Structure (use this exact pattern):\n"
    "1. ONE short paragraph (1-2 sentences) — what the company does and "
    "   who its customers are. Lead with the company name.\n"
    "2. Bullet list of the company's main business segments / product "
    "   lines / services. Each bullet on its own line, starting with "
    "   '• '. Include 3-6 bullets; collapse minor items into 'and others' "
    "   on the last bullet if needed. Skip this block if the company "
    "   doesn't have distinct segments.\n"
    "3. ONE short closing sentence — founding year and headquarters "
    "   location. Skip if the source doesn't state these.\n\n"
    "Rules:\n"
    "- Output PLAIN TEXT only — no markdown headers, no asterisks for "
    "  bold, no emoji.\n"
    "- Separate sections with blank lines.\n"
    "- Target 100-150 words TOTAL across the whole summary. Be ruthless "
    "  about cutting filler — drop generic phrases like 'a leading "
    "  provider of', 'innovative solutions', or 'committed to'.\n"
    "- Preserve key facts as written: company name, segment names, "
    "  founding year, HQ city. Do not invent or alter them.\n"
    "- Do not add commentary or interpretation. No 'this makes them a "
    "  strong competitor' or similar.\n"
    "- Do not start with 'This company…' or any preamble.\n"
    "- Output ONLY the summary, nothing else."
)

# Cache the formatted version per ticker in the shared Redis store — descriptions
# don't change often, so re-running Claude on every Fundamentals open is wasteful
# tokens. Resets at the end of each US/Eastern day.


def format_company_description(ticker, raw_text):
    """Reformat a company description via Claude. Cached per-ticker in Redis
    (reset at the end of the Eastern day). Returns (formatted_text, None) on
    success or (None, error_msg) on failure. Callers should fall back to the raw
    text on failure rather than showing nothing."""
    if not ANTHROPIC_KEY:
        return None, 'ANTHROPIC_KEY not configured'
    raw = (raw_text or '').strip()
    if not raw:
        return None, 'empty description'

    def _produce():
        text, err = claude_call(
            _SYS_COMPANY_DESCRIPTION, raw,
            max_tokens=800, temperature=0, timeout=30,
        )
        if err:
            print(f'  [company-desc] Claude error: {err}')
            return None
        return (text or '').strip() or None   # empty → None so it's not cached/retried

    formatted = cache.get_or_fetch(f'companydesc:{ticker.upper()}',
                                   cache.seconds_until_eod_eastern(), _produce)
    if not formatted:
        return None, 'company description unavailable'
    return formatted, None


# ─────────────────────────────────────────────────────────────
# Feature 8 — Earnings-call transcript summarizer
# ─────────────────────────────────────────────────────────────
# Distils a full earnings-call transcript (often 30-50 KB of text) into
# 4-6 bullet points covering key financials reported, current initiatives,
# forward guidance, and overall management tone. Returned as a JSON array
# of strings so the frontend can render each bullet independently.
_SYS_TRANSCRIPT_SUMMARY = (
    'You are a financial analyst assistant. You will receive an earnings call '
    'transcript. Produce a tight summary of the call as a JSON array of '
    '4-6 bullet strings.\n\n'
    'Each bullet must cover exactly one of these topics (pick the most '
    'material ones from the transcript):\n'
    '- Key financial results reported (revenue, earnings, margins) with '
    '  specific numbers.\n'
    '- Products, services, or segments the company is currently focused on '
    '  or growing.\n'
    '- Anything the company is building, launching, or planning next.\n'
    '- Forward guidance, outlook, or targets management gave.\n'
    '- Overall tone: confident/cautious/mixed, and the primary reason.\n\n'
    'Rules:\n'
    '- Output ONLY valid JSON: a bare array of strings. No markdown fences, '
    '  no keys, no wrapper object.\n'
    '- Each string is one plain-text sentence or tight two-clause sentence. '
    '  No sub-bullets, no markdown formatting inside the strings.\n'
    '- Include specific numbers, percentages, and timeframes when the '
    '  transcript states them. Do not invent or round figures.\n'
    '- Do not repeat the company name in every bullet.\n'
    '- Do not add a preamble, trailing note, or explanation outside the array.'
)

# Max characters of transcript content sent to Claude. Full calls can be
# 50 KB+; the first 20 K chars covers the prepared remarks and Q&A opener,
# which contain the most information-dense material.
_TRANSCRIPT_MAX_CHARS = 20_000

# A specific earnings call's transcript is immutable, so its summary never
# changes — cache it long rather than resetting daily. The cache key includes
# the call DATE, so when a new transcript is released it becomes a new key and
# is fetched fresh; the old summary simply ages out. 180d comfortably exceeds
# the ~90d earnings cadence, so the current summary never expires while it's
# still the latest one (which is what "until a new transcript is released" means).
_TRANSCRIPT_TTL = 180 * 24 * 3600


def summarize_earnings_transcript(ticker, date_str, content):
    """Summarize an earnings-call transcript into 4-6 bullet strings.

    Returns a list of strings on success, or an empty list on failure. The
    empty list is the safe fallback — the frontend renders a "not available"
    note rather than hiding the section entirely. Cached per ticker + call date
    in the shared Redis store; since a call's transcript is immutable, the entry
    persists until a new call (a new date key) is released, not daily.
    """
    if not ANTHROPIC_KEY:
        return []

    def _produce():
        truncated = (content or '')[:_TRANSCRIPT_MAX_CHARS]
        user_msg  = f'{ticker} earnings call ({date_str}):\n\n{truncated}'
        text, err = claude_call(
            _SYS_TRANSCRIPT_SUMMARY, user_msg,
            max_tokens=700, temperature=0, timeout=45,
        )
        if err or not text:
            if err: print(f'  [transcript] Claude error: {err}')
            return None                        # failure — don't cache; retry next time
        try:
            points = json.loads(text)
        except Exception:
            return []                          # parsed badly → valid empty result, cache it
        return [str(p).strip() for p in points if p] if isinstance(points, list) else []

    # Keyed on ticker + call date. A past call's transcript is immutable, so it's
    # cached long (a NEW call = a new date key = fresh fetch). None → empty list.
    result = cache.get_or_fetch(f'transcript:{ticker.upper()}:{date_str or ""}',
                                _TRANSCRIPT_TTL, _produce)
    return result if result is not None else []


# ─────────────────────────────────────────────────────────────
# Feature 9 — Daily market brief (home dashboard)
# ─────────────────────────────────────────────────────────────
# Turns the cached market-overview data (indexes, sectors, movers, headlines,
# the week's calendar) into a 4-6 bullet "what is the market doing today"
# brief for the home page. Bullets reuse the [+]/[-]/[~] sentiment-tag format
# the frontend's renderMarkdown already colorizes for the news summary.
_SYS_MARKET_SUMMARY = (
    'You are writing the "Today\'s Market" brief at the top of a stock research '
    'dashboard. You receive index quotes, sector performance, top movers, market '
    'headlines, and the week\'s calendar.\n'
    'Output ONLY 4-6 markdown bullet lines — no intro line, no closing line. '
    'Each bullet starts with "- [+] ", "- [-] ", or "- [~] " ([+] = '
    'bullish/risk-on, [-] = bearish/risk-off, [~] = neutral/mixed), followed by '
    '"**Short label:** one sentence." Keep each bullet under ~30 words.\n'
    'Bullet 1: the overall tape — what the major indexes are doing and the '
    "day's dominant theme. Then cover, in rough order of importance: the "
    'biggest story moving markets, notable sector rotation (leaders vs '
    'laggards), anything striking among the movers, and what to watch next '
    'from the calendar (data releases, big earnings).\n'
    'Use only facts present in the input — never invent numbers or events. '
    'Round figures sensibly. No advice, no disclaimers.'
)

# 2 min, matching the live overview data. Single-flight still caps the whole
# user base at ~30 Claude calls/hour (Haiku — fractions of a cent each).
_MARKET_SUMMARY_TTL = 120


def market_summary():
    """GET /api/market/summary — Claude's market brief for the home dashboard.
    Returns a Flask response. Cached in the shared store (single-flight), so
    concurrent users opening the home page share one Claude call."""
    if not ANTHROPIC_KEY:
        return json_error(503, 'Set ANTHROPIC_KEY to enable the AI market brief')

    def _produce():
        idx  = market_indexes()
        sec  = (market_sectors() or {}).get('sectors') or []
        mov  = market_movers()
        news = market_news()
        cal  = market_calendar() or {}
        if not idx and not news:
            return None                 # no data to summarize — retry next call

        L = ['INDEXES:']
        for q in idx:
            if q.get('unit') == '%':
                L.append(f"- {q['label']}: {q['price']:.2f}% ({q['change']:+.2f})")
            else:
                L.append(f"- {q['label']}: {q['price']:,.2f} "
                         f"({(q.get('changePct') or 0):+.2f}%)")
        if sec:
            L.append('\nSECTORS (most recent session, % change):')
            L += [f"- {s['sector']}: {s['changePct']:+.2f}%" for s in sec]
        for key, label in (('gainers', 'TOP GAINERS'), ('losers', 'TOP LOSERS')):
            rows = (mov or {}).get(key) or []
            if rows:
                L.append(f'\n{label}:')
                L += [f"- {r['symbol']} ({r.get('name', '')}): "
                      f"{(r.get('changePct') or 0):+.1f}%" for r in rows[:5]]
        if news:
            L.append('\nHEADLINES:')
            L += [f"- {a.get('headline', '')} ({a.get('source', '')})"
                  for a in news[:15]]
        if cal.get('earnings'):
            L.append('\nNOTABLE EARNINGS THIS WEEK:')
            L += [f"- {e['date']}: {e['symbol']} ({e.get('name', '')})"
                  for e in cal['earnings'][:12]]
        if cal.get('economic'):
            L.append('\nUS ECONOMIC CALENDAR THIS WEEK:')
            L += [f"- {(e.get('date') or '')[:16]}: {e['event']}"
                  for e in cal['economic'][:10]]

        user = (f"DATE: {datetime.utcnow().strftime('%Y-%m-%d')}\n\n"
                + '\n'.join(L) + '\n\nWrite the brief now.')
        text, err = claude_call(_SYS_MARKET_SUMMARY, user,
                                max_tokens=500, temperature=0, timeout=30)
        if err or not text:
            if err:
                print(f'  [market-summary] Claude error: {err}')
            return None                 # failure — don't cache; retry next call
        return {'summary': text,
                'generatedAt': datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')}

    data = cache.get_or_fetch('mkt:ai-summary', _MARKET_SUMMARY_TTL, _produce)
    if not data:
        return json_error(502, 'Market brief unavailable right now')
    return json_ok(data)
