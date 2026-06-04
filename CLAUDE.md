# StockScope — codebase guide

A single-page Flask + HTML stock research app. The frontend is a single SPA
(`stock_research.html`). The backend is split into 7 modules by concern.
**When adding features, place new code in the module matching its concern —
do not pile everything into `routes.py`.**

---

## Layout

```
stock_server.py    # Entrypoint. Re-exports `app` so `gunicorn stock_server:app`
                   # keeps working. Local dev: `python stock_server.py`.
                   # Don't add logic here.

config.py          # Env vars (FMP_KEY, ANTHROPIC_KEY, REDIS_URL, …), the
                   # shared HTTP session, the optional `REDIS` client,
                   # `json_ok`/`json_error` Flask helpers, the `FMP_SECTORS`
                   # whitelist, and the login-page HTML.
                   # No domain knowledge. Leaf of the import graph.

cache.py           # Shared cross-worker cache layer (Redis-backed).
                   #   • `get_or_fetch(key, ttl, producer)` — single-flight
                   #     cache. `producer()` returning None means "failed" and
                   #     is NOT cached (retried next call); any other value
                   #     (incl. []) is cached for `ttl`. Used by fmp.py for the
                   #     institutional data (main + per-quarter), fundamentals
                   #     statements (period-keyed) + daily lists, analyst grades /
                   #     price targets (keyed on the latest item), and earnings
                   #     history; and by ai.py for the three Claude features
                   #     (company desc, transcript, events).
                   #   • `seconds_until_eod_eastern()` — TTL helper used by the
                   #     events + company-desc caches so they reset at the end of
                   #     each US/Eastern day. (The transcript-summary cache is
                   #     keyed per call date and immutable, so it uses a long TTL.)
                   #   • `fmp_call_allowed()` — shared per-minute FMP rate-limit
                   #     gate, called inside `fmp._fmp_get`
                   # The ONE deliberate exception to the "no shared cache" rule
                   # (see Things NOT to do #3), added for multi-worker / public
                   # scale. Degrades to no-op when `config.REDIS` is None, so
                   # the app runs identically with no Redis configured.

fmp.py             # Financial Modeling Prep data layer.
                   #   • `_fmp_get` + 5-second TTL cache
                   #   • Convenience fetchers (`_fmp_get_quote`, etc.)
                   #   • Translators: FMP shape → Finnhub/Yahoo shapes the
                   #     frontend already knows how to render
                   #   • Composite endpoints with their own business logic
                   #     (institutional ownership, earnings history)
                   # If you ever swap data providers, this is the one and
                   # only file that needs rewriting.

ai.py              # Claude wrapper.
                   #   • All `_SYS_*` system prompts — including the
                   #     strategy-feature prompts (`_SYS_STRATEGY_*`), which
                   #     strategy.py imports from here
                   #   • `claude_call(system, user, max_tokens, …)` — the
                   #     single chokepoint for every Anthropic call
                   #   • Feature functions: `summarize_news`,
                   #     `upcoming_events`, `analysis_summary`,
                   #     `generate_filters_from_description`,
                   #     `format_company_description`,
                   #     `summarize_earnings_transcript`
                   #   • `_build_metrics_brief` (the analysis-summary
                   #     prompt builder — lives here because its only
                   #     consumer is `analysis_summary`)

analyze.py         # Statistical evaluator (port of Trade_Analysis.py).
                   #   • `compute_metrics(closed_trades, num_trials,
                   #     benchmark, folder)` — the top-level orchestrator
                   #   • Core stats, equity/risk, PSR/DSR, drop-N, Monte
                   #     Carlo, stability, concentration, SPY benchmark,
                   #     deterministic heuristic verdict
                   #   • `save_snapshot` / `compact_snapshot` / `json_safe`
                   #   • Cancellation set (`mark_cancelled`)
                   # No Flask, no Claude. Pure math + history I/O.

strategy.py        # Chart pattern detection + Find Setups pipeline.
                   #   • `_detect_chart_patterns`, `_compute_volume_metrics`
                   #   • `_fetch_ticker_snapshot` — one ticker → derived
                   #     technicals + chart patterns
                   #   • `_fetch_trade_chart_context` — one trade →
                   #     pre-trade trend, level placement, MFE/MAE/days held
                   #   • `_build_trades_summary_for_claude` — formats trades
                   #     for the strategy-describe prompt
                   #   • `triage_setups` — sends snapshots through Claude,
                   #     sanitises the buy_now bucket, returns Flask response
                   #   • `_run_fmp_screener`, `_apply_technical_filters`,
                   #     `_derive_filters_from_snapshots` — Auto-Scan Market
                   #     pipeline

routes.py          # Flask surface. Every `@app.route` lives here.
                   #   • Auth decorator + login/logout/index
                   #   • `/api/<endpoint>/<ticker>` dispatcher + `_API_ROUTES`
                   #     dict + `_ep_*` adapters
                   #   • `/api/analyze`, `/api/analyze-history` family
                   #   • `/api/strategy/{describe,find,find-auto}`
                   # Routes are deliberately thin: parse, delegate, return.
                   # Business logic does NOT live in this file.

stock_research.html  # Single-file SPA frontend (~9,300 lines). The backend
                     # makes no assumptions about its structure beyond the
                     # endpoints it calls.

analysis_history.json  # Auto-generated by /api/analyze. Gitignored.
.env                   # Secrets. NEVER commit. NEVER modify without explicit
                       # user instruction.
Procfile               # `web: gunicorn stock_server:app --workers 2
                       # --threads 4 --worker-class gthread …` — deploy
                       # entrypoint. gthread workers give I/O concurrency
                       # (the app mostly waits on FMP) without gevent's
                       # monkey-patching gotchas.
requirements.txt       # Runtime deps: flask, gunicorn, requests,
                       # python-dotenv, numpy, scipy, redis.
StockScope_Caching_Reference.docx
                       # Human-readable Word reference of every cached feature
                       # (where it appears, TTL, update trigger, probes).
                       # GENERATED — never hand-edit; regenerate via
                       # build_caching_doc.py.
build_caching_doc.py   # Generator (python-docx) for the .docx above, and the
                       # SOURCE OF TRUTH for its content. Needs `pip install
                       # python-docx` (dev/doc tool, NOT a runtime dep — keep it
                       # out of requirements.txt). Re-run after caching changes.
```

---

## Dependency graph

```
stock_server  →  routes, config
routes        →  ai, analyze, strategy, fmp, config
strategy      →  ai, fmp, config
analyze       →  fmp                  (config only transitively, via fmp)
ai            →  cache, fmp, config    (fmp: _fmp_get, news translator, earnings-history helper)
fmp           →  cache, config
cache         →  config               (config.REDIS client)
config        →  (stdlib + flask + dotenv + requests + redis only)
```

No cycles. `config` is the leaf, `routes` is the root, the three feature
modules sit in between. `cache` sits just above `config` (it only needs the
Redis client); `fmp` and `ai` are its consumers.

One special case: `ai._build_metrics_brief` does `from analyze import
ANALYSIS_RUIN_THRESHOLD` inside the function body. This is a local import,
not a module-level one, so it doesn't create a cycle. Don't lift it to the
top of the file.

---

## Conventions

### Where new code goes

| You're adding… | It goes in… |
|---|---|
| A new FMP endpoint (translator + composite) | `fmp.py` + a one-line entry in `routes._API_ROUTES` |
| A new Claude-backed feature | `ai.py` — new `_SYS_*` constant + new function calling `claude_call` |
| A new statistical metric | `analyze.py` — add the helper, wire into `compute_metrics()` |
| A new chart pattern flag | `strategy._detect_chart_patterns` (and document the flag in `ai._SYS_STRATEGY_TRIAGE`) |
| A new screener filter | `strategy._apply_technical_filters` + add the key to `ai._SYS_STRATEGY_FILTERS` |
| A new HTTP endpoint | `routes.py` — add the `@app.route` handler, keep it thin |

**Do not** add a new `@app.route` AND its business logic in the same place.
The route parses + delegates; the work happens in one of the feature modules.

### Environment variables

Read once in `config.py` (via `python-dotenv`); nothing else touches
`os.environ`.

| Var | Purpose / behaviour when unset |
|---|---|
| `FMP_KEY` | Financial Modeling Prep key — powers every data endpoint. Data routes return **503** when unset. |
| `ANTHROPIC_KEY` | Anthropic key — powers all `ai.py` features. Each returns an error string (callers fall back) when unset. |
| `APP_PASSWORD` | Login password enforced by `requires_auth`. **If unset, the login gate is disabled and the app is open.** |
| `SECRET_KEY` | Flask session-signing key. Defaults to a random per-boot value, so logins drop on restart unless set. **Must be set to a fixed value once you run more than one worker/host**, or cookies signed by one don't validate on another. |
| `REDIS_URL` | Connection URL for the shared cache (`cache.py`). **If unset or unreachable, `config.REDIS` is None and the cache layer no-ops — the app runs identically without it.** On Railway, add a Redis service and reference its URL here. |
| `PORT` | Dev-server port (`stock_server.py`). Defaults to `5000`. |

`FINNHUB_KEY` may still sit in `.env` — it's legacy from the pre-FMP data
source and is read nowhere in the code. Safe to delete.

### Naming

- Module-private helpers start with `_` (e.g. `_fmp_get`, `_detect_chart_patterns`).
- Cross-module public functions don't (e.g. `json_ok`, `claude_call`, `triage_setups`,
  `compute_metrics`, `save_snapshot`).
- System prompts: `_SYS_<FEATURE>` (constants in `ai.py`).

### Anthropic / Claude

Every call goes through `ai.claude_call(system, user, max_tokens, *,
temperature=None, timeout=30)`. It returns `(text, None)` on success or
`(None, error_msg)` on failure, and strips ` ```json ``` ` fences automatically
so callers can `json.loads(text)` for JSON-mode prompts.

**Do not** call `HTTP.post('https://api.anthropic.com/...')` directly anywhere
outside `ai.py`. If you need a behavioural change (retry, logging, model swap),
change `claude_call` once.

### FMP

Every call goes through `fmp._fmp_get(path, **params)`. It:
- Adds the `apikey` param automatically.
- Caches successes AND failures for 5 seconds (keyed by path + sorted params).
- Logs non-200s to stdout with the first 200 chars of the body.

Endpoint URLs use the `/stable/` namespace with **query-string** params
(`?symbol=X`), not path segments (`/quote/X` → 404 on stable).

### Frontend ↔ Backend contract

The frontend was originally built against Finnhub + Yahoo + Nasdaq. We migrated
to FMP-only, but the translators in `fmp.py` (`_fmp_to_finnhub_*`,
`_fmp_to_yahoo_candles`) preserve the original response shapes. **Don't change
those shapes** unless you also update the frontend; the SPA reads specific
field paths like `yahooRes.institutionOwnership.ownershipList[].position.raw`.

---

## Things NOT to do

1. **Don't modify `.env`.** It's gitignored and contains credentials.
2. **Don't put business logic in `routes.py`.** If a route handler grows past
   ~30 lines, extract the meat into the relevant feature module.
3. **In-process caching stays per-feature.** The default pattern is still
   per-feature, process-local dicts: the only one left is the 5-second TTL
   cache in `fmp._FMP_CACHE` (which dedupes the burst of parallel calls a single
   page-load fires). It's a module-level dict living next to the function that
   fills it. For a new feature's *in-process* cache, follow that pattern — don't
   invent a competing in-memory abstraction.

   **The one shared store is `cache.py` (Redis).** It's the deliberate
   exception, added for multi-worker / public scale — gunicorn workers are
   separate processes, so per-process dicts can't dedupe work across workers or
   users. `cache.get_or_fetch` (cross-worker single-flight) and
   `cache.fmp_call_allowed` (shared per-minute FMP budget) are its members.
   Reach for it ONLY for data that is (a) identical across users and (b)
   expensive or quota-consuming to refetch. Current consumers:
     • `fmp._institutional_activity_fmp` — per-quarter 13F data, one cache key
       per (ticker, quarter) so a new quarter is incremental (1 fetch), not a full
       reload. Closed quarters frozen ~90d; the newest 2 are PROBE-KEYED on filing
       state (`_inst_quarter_tag` — filer count + size from positions-summary), so
       a new/amended 13F filing rolls the key and shows on the very next load
       (falls back to a 12h time-based refresh if the probe is unavailable).
     • `fmp._fundamentals_fmp` — two cache tiers:
         – Statements (income / balance / cash flow, annual + quarter) + YoY
           growth: cached long (`_FUNDAMENTALS_TTL`, ~180d) but keyed per ticker
           + statement + REPORTED PERIOD. A tiny limit=1 probe of the latest
           income-statement date supplies the period tag; a new filing rolls the
           date → keys change → statements refetch entirely (old-period data
           never reused).
         – Insider trading, key executives, splits, dividends: keyed per ticker,
           reset at end of each US/Eastern day (`cache.seconds_until_eod_eastern`).
       Profile, key-metrics-ttm, ratios-ttm, and enterprise-values are
       intentionally left LIVE (fetched fresh every load).
     • `fmp._analyst_activity_fmp` — cached sections (`_ANALYST_TTL`, ~180d) keyed
       on limit=1 probe tags of the latest grade (grades_tag) and latest price
       target (pt_tag):
         – Recent Grades + Rating History → grades_tag (roll on a new grade)
         – Recent Price Targets + Price-Target Summary + price-target-consensus
           tiles (Avg/Range/Median/# Analysts) → pt_tag (roll on a new target)
         – Consensus → grades_tag|pt_tag (rolls on a new grade OR a new target)
       Each refetch is full (newest in, oldest out). Everything on the page is now
       cached; nothing in the analyst payload stays live.
     • `fmp._recommendations_fmp` + `fmp._targets_fmp` — the MAIN-page Analyst
       Consensus and Price Target. Keyed on `_latest_grade_tag` / `_latest_pt_tag`
       respectively, so they roll on a new grade / a new target. Those two tag
       helpers are shared with `_analyst_activity_fmp` (one definition of the tag
       format). `_recommendations_fmp` lives in fmp.py (not a routes `_ep_*`
       adapter) so the cache logic sits with the other data-layer code.
     • `fmp._institutional_fmp` — the MAIN-page Institutional Activity section
       (most-recent-quarter 13F summary + holders). Cached per ticker 12h
       (`_INST_RECENT_TTL`); no probe — the quarter is resolved inside
       `_institutional_data`. (The View Activity page's deeper per-quarter history
       is the separate `_institutional_activity_fmp` consumer above.)
     • `fmp._earnings_history_data` — the earnings-report list (actual/estimated
       EPS + surprise). Cached per ticker, reset at end of each US/Eastern day. The
       chart's earnings markers AND `ai.summarize_news` both read it, so they share
       one cached fetch. `_earnings_history_build` is the uncached producer.
     • `ai.upcoming_events` and `ai.format_company_description` — paid Claude
       features keyed per ticker, reset at the end of each US/Eastern day via
       `cache.seconds_until_eod_eastern()`.
     • `ai.summarize_earnings_transcript` — keyed per ticker + call date; a
       call's transcript is immutable, so it uses a long TTL (`_TRANSCRIPT_TTL`,
       ~180d) — a new call is a new key and a fresh fetch, not a daily reset.
     (These three used to be the in-process memo dicts in `ai.py`; they moved
     here so workers share them and they survive restarts.)
   It degrades to a no-op when `config.REDIS` is None, so it must never be
   load-bearing for correctness, only for speed and quota. Don't add a *second*
   shared store; extend this one.

   **Keep the caching docs in sync.** Any change to caching behaviour — a new
   cached endpoint, a TTL change, a new/removed probe, a key-format change — must
   be reflected in BOTH (a) this section + the `cache.py` layout entry above, and
   (b) the user-facing `StockScope_Caching_Reference.docx`. Regenerate the doc by
   editing its source generator `build_caching_doc.py` and running
   `python build_caching_doc.py` — never hand-edit the `.docx`.
4. **Don't bypass `claude_call`** or **`_fmp_get`** with direct HTTP calls.
   The one exception is `strategy._run_fmp_screener`, which uses `HTTP.get`
   directly because it does parallel per-sector fetches that don't fit
   `_fmp_get`'s single-call shape — and even that is fully contained in one
   function.
5. **Don't create new files for one-off helpers.** If a helper is only used
   in one module, keep it private to that module.
6. **Don't ship `.env`, `analysis_history.json`, `Lib/`, or `Scripts/`.** They
   are all gitignored for good reasons.

---

## Frontend notes (`stock_research.html`)

- All localStorage access goes through the `Store` object near the top of the
  inline `<script>`. Keys: `recent_tickers`, `ss_trades`, `ss_closed_trades`,
  `ss_folders`, `ss_current_folder`, `ss_pnl_mode`, plus per-folder
  `ss_strategy_<id>`, `ss_watchlist_<id>`, `ss_setups_<id>`, `ss_last_viewed_<id>`.
- All three lightweight-charts instances use `createBaseChart(container,
  overrides)` for the shared config and `createOhlcHoverBar(container, chart,
  series, data)` for the OHLC hover pill. Don't duplicate that setup inline.
- The `vtChart` (Visualize Trade) anchors the rightmost candle imperatively
  via `subscribeVisibleLogicalRangeChange`. Don't add `fixRightEdge: true`
  to it — that disables time-axis extension.
