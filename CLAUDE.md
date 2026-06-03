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
                   #     cache used by fmp.py for the per-quarter institutional
                   #     data (closed 13F quarters are immutable → cached ~forever)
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
```

---

## Dependency graph

```
stock_server  →  routes, config
routes        →  ai, analyze, strategy, fmp, config
strategy      →  ai, fmp, config
analyze       →  fmp                  (config only transitively, via fmp)
ai            →  fmp, config          (fmp: _fmp_get, news translator, earnings-history helper)
fmp           →  cache, config
cache         →  config               (config.REDIS client)
config        →  (stdlib + flask + dotenv + requests + redis only)
```

No cycles. `config` is the leaf, `routes` is the root, the three feature
modules sit in between. `cache` sits just above `config` (it only needs the
Redis client), and `fmp` is its sole consumer.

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
   per-feature, process-local dicts: a 5-second TTL cache in `fmp._FMP_CACHE`
   (the only one that evicts) plus three process-lifetime memo dicts in
   `ai.py` — `_EVENTS_CACHE` (per day), `_COMPANY_DESC_CACHE` and
   `_TRANSCRIPT_SUMMARY_CACHE` (per ticker). Each is a module-level dict living
   next to the function that fills it. For a new feature's *in-process* cache,
   follow that pattern — don't invent a competing in-memory abstraction.

   **The one shared store is `cache.py` (Redis).** It's the deliberate
   exception, added for multi-worker / public scale — gunicorn workers are
   separate processes, so the per-feature dicts above can't dedupe work across
   workers or users. `cache.get_or_fetch` (cross-worker single-flight) and
   `cache.fmp_call_allowed` (shared per-minute FMP budget) are the only members.
   Reach for it ONLY for data that is (a) identical across users and (b)
   expensive or quota-consuming to refetch — currently just the immutable
   per-quarter institutional data. It degrades to a no-op when `config.REDIS`
   is None, so it must never be load-bearing for correctness, only for speed
   and quota. Don't add a *second* shared store; extend this one.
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
