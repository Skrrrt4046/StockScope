# StockScope — codebase guide

A single-page Flask + HTML stock research app. The frontend is a single SPA
(`stock_research.html`). The backend is split into 8 modules by concern.
Research covers four asset types — stocks (the main page) plus ETFs, mutual
funds, and 13F institutions, each with its own page — all reachable from the
universal search bar (`/api/search` + the SPA's `attachSearchDropdown`).
**When adding features, place new code in the module matching its concern —
do not pile everything into `routes.py`.**

It is **multi-tenant**: every user has an email+password account and their own
private data (history, trades, folders, watchlists), persisted server-side in a
SQL database via `db.py`.

There are **three tiers**: `guest` < `free` < `pro`. Anonymous visitors (no
sign-in) browse in a read-only **guest** tier when `GUEST_TIER` is on (it
defaults OFF — flip it on in prod once verified) — they get
the research pages (quote/profile/metrics/news/chart/analyst-consensus/
institutional-summary) but everything that needs an account is gated behind a
"sign in free" nudge: full financials & history, the deep View-All pages, the
raw transcript, watchlists, trade tracking, and ALL AI features (no free uses —
that's a sign-in incentive). Guests are identified by "no `user_id`", rate-
limited **per IP** (much tighter than the per-user caps) via the fail-closed
guest limiter in `cache.py`, and their client state lives in `localStorage` only
(no `/api/store`). With `GUEST_TIER` off, `/` redirects to `/login` exactly as
before the tier existed (the kill switch). Signed-in `free`/`pro` behaviour is
unchanged.

---

## Layout

```
stock_server.py    # Entrypoint. Re-exports `app` so `gunicorn stock_server:app`
                   # keeps working. Local dev: `python stock_server.py`.
                   # Don't add logic here.

config.py          # Env vars (FMP_KEY, ANTHROPIC_KEY, REDIS_URL, DATABASE_URL,
                   # OPEN_SIGNUP, SIGNUP_CODE, COOKIE_SECURE, …), the
                   # shared HTTP session, the optional `REDIS` client,
                   # `json_ok`/`json_error` Flask helpers, the `FMP_SECTORS`
                   # whitelist, and the auth-page HTML (`_AUTH_PAGE` + the
                   # login/register field blocks).
                   # No domain knowledge. Leaf of the import graph.

db.py              # Persistence layer (SQLAlchemy Core). The ONLY module that
                   # talks to the SQL database — routes/analyze delegate to it,
                   # the way fmp.py is the only FMP file.
                   #   • Engine from DATABASE_URL (Postgres in prod; SQLite file
                   #     fallback for local dev). LOAD-BEARING — unlike Redis it
                   #     has no no-op fallback. Prod MUST use Postgres (gunicorn's
                   #     workers would hit SQLite lock errors).
                   #   • Schema: users, password_resets, email_verifications,
                   #     remember_tokens, feature_usage, analysis_history,
                   #     user_kv. users has plan
                   #     + stripe_customer_id (Stripe billing). users.google_sub links a
                   #     Google identity (unique; NULL until first Google sign-
                   #     in). Google-created accounts get a random throwaway
                   #     password hash (never matches a typed password; the
                   #     reset flow can mint a real one). users.email_verified
                   #     gates password login — password sign-ups start False
                   #     and must confirm via an emailed link; Google sign-ups
                   #     are created True; accounts predating the column are
                   #     grandfathered True by the init_db migration. (users.
                   #     is_admin is a vestigial, always-False column — there is
                   #     no admin role anymore; kept to avoid a destructive
                   #     migration.)
                   #   • Passwords hashed via werkzeug.security (salted scrypt);
                   #     never stored/logged in plaintext. Password-reset tokens
                   #     stored as SHA-256 hashes only (the raw token exists
                   #     solely in the emailed link); single-use, 1-hour expiry,
                   #     one outstanding token per user. Remember-me (persistent
                   #     login) tokens use the same hashed-token design but are
                   #     REUSABLE (not single-use), 14-day FIXED expiry (non-
                   #     sliding — users re-auth ~every 2 weeks), one row per
                   #     device — revoked on logout / logout-all / password reset.
                   #   • Freemium: users.plan ('free'/'pro', PRO_EMAILS-promoted
                   #     on login, Stripe later) + a server-only feature_usage
                   #     table (lifetime AI-use counters — NOT the frontend-
                   #     writable user_kv, so a free user can't self-reset a quota).
                   #   • Functions: create_user / verify_user / get_user_by_* /
                   #     delete_user, set_user_plan / get_feature_usage /
                   #     get_all_feature_usage / incr_feature_usage,
                   #     set_stripe_customer_id / get_user_by_stripe_customer_id,
                   #     create_password_reset / get_reset_user_id /
                   #     consume_password_reset, create_email_verification /
                   #     get_verification_user_id / consume_email_verification,
                   #     create_remember_token / get_remember_user_id /
                   #     delete_remember_token / delete_user_remember_tokens,
                   #     get_user_by_google_sub /
                   #     find_or_link_google_user / create_google_user,
                   #     save_snapshot_row / list_history / get_history_entry /
                   #     delete_history(_by_request), get_all_kv / set_kv /
                   #     delete_kv. `init_db()` creates tables and runs at
                   #     import — it also holds the
                   #     lightweight ALTER-TABLE migration for columns added to
                   #     existing tables (create_all only adds missing TABLES).

mailer.py          # Transactional email (Resend). The single chokepoint for
                   # every outbound email — the claude_call / _fmp_get pattern
                   # applied to mail; nothing else talks to the mail provider.
                   # Resend is reached with a plain HTTPS call via the shared
                   # config.HTTP session, exactly like claude_call hits Anthropic,
                   # so it needs NO extra dependency (no SDK). Configured by
                   # RESEND_API_KEY + MAIL_FROM. `send_email(to, subject, html,
                   # text)` + feature senders `send_welcome` (best-effort, after
                   # email is confirmed), `send_verification` (the registration
                   # confirm link), and `send_password_reset` (the /forgot-
                   # password link). NEVER load-bearing: when RESEND_API_KEY /
                   # MAIL_FROM are unset `_ENABLED` is False and sends no-op
                   # returning False — a mail outage can't block signup or reset.
                   # Depends only on `config`.

billing.py         # Stripe billing — the Pro subscription ($9.99 CAD/mo). The
                   # single chokepoint for everything Stripe (the claude_call /
                   # _fmp_get / send_email pattern); nothing else imports
                   # `stripe`. `enabled()`, `create_checkout_session(user,
                   # base_url)` (hosted Checkout), `create_portal_session`
                   # (Customer Portal — manage/cancel), and `handle_webhook
                   # (payload, sig)` which VERIFIES the signature and flips
                   # users.plan on checkout.session.completed / customer.
                   # subscription.updated|deleted — the only thing that grants or
                   # revokes Pro. No trial, no tax. Degrades to off (checkout/
                   # portal return None, routes 503) when STRIPE_* is unset.
                   # Depends on `config` (STRIPE_* + APP_BASE_URL) and `db`
                   # (set_user_plan / set_stripe_customer_id /
                   # get_user_by_stripe_customer_id).

cache.py           # Shared cross-worker cache layer (Redis-backed).
                   #   • `get_or_fetch(key, ttl, producer)` — single-flight
                   #     cache. `producer()` returning None means "failed" and
                   #     is NOT cached (retried next call); any other value
                   #     (incl. []) is cached for `ttl`. Used by fmp.py for the
                   #     institutional data (main + per-quarter), fundamentals
                   #     statements (period-keyed) + daily lists, analyst grades /
                   #     price targets (keyed on the latest item), earnings
                   #     history + next-earnings date, the ETF/fund page overview,
                   #     the institution page bundle, the sector page bundle (+
                   #     the sector PE snapshot),
                   #     the home-page market dashboard (indexes / sectors /
                   #     movers / headlines on short TTLs + the weekly earnings/
                   #     econ calendar bundle at EOD-Eastern), and the search
                   #     classification indexes (ETF list + institution name
                   #     index); and by ai.py for the four Claude features
                   #     (company desc, transcript, events, market brief).
                   #   • `peek(key)` / `put(key, value, ttl)` — plain get/set
                   #     companions to get_or_fetch, for "last-good" fallbacks
                   #     (serve a stable copy when a volatile primary key is
                   #     cold). Used by `fmp._institutional_activity_fmp` to keep
                   #     the newest quarter from blinking out on a failed refetch.
                   #     Both no-op safely without Redis.
                   #   • `seconds_until_eod_eastern()` — TTL helper used by the
                   #     events + company-desc caches so they reset at the end of
                   #     each US/Eastern day. (The transcript-summary cache is
                   #     keyed per call date and immutable, so it uses a long TTL.)
                   #   • `fmp_call_allowed()` — shared per-minute FMP rate-limit
                   #     gate, called inside `fmp._fmp_get`
                   #   • `login_attempt_ok` / `record_login_failure` /
                   #     `clear_login_failures` — shared failed-login throttle
                   #     used by the /login route (brute-force defense). Like the
                   #     FMP gate it fails OPEN when Redis is absent.
                   #   • `rate_limit_ok(name, identifier, limit, window)` —
                   #     generic fixed-window per-caller limiter behind the
                   #     public endpoints (routes.py `rate_limited` decorator for
                   #     per-user API caps + inline per-IP caps on the auth
                   #     pages). Also fails OPEN without Redis.
                   #   • `guest_rate_limit_ok(name, ip, limit, window)` +
                   #     `guest_ticker_allowed(ip, ticker)` (daily distinct-ticker
                   #     ceiling) + `guest_tier_available()` — the anonymous guest
                   #     tier's per-IP throttle (routes.py `public_route`). UNLIKE
                   #     every other limiter here these FAIL CLOSED when Redis is
                   #     down (config.GUEST_RATE_FAILCLOSED) — an open API with no
                   #     limiter is a bot magnet; the dev runner relaxes that.
                   # (The View Activity cold-load progress bar does NOT use this —
                   # progress rides the response stream itself; see fmp.py
                   # `_institutional_activity_stream` + the `/api/institutional-
                   # activity-stream/<ticker>` route, so it needs no Redis.)
                   # The ONE deliberate exception to the "no shared cache" rule
                   # (see Things NOT to do #3), added for multi-worker / public
                   # scale. Degrades to no-op when `config.REDIS` is None, so
                   # the app runs identically with no Redis configured.

fmp.py             # Financial Modeling Prep data layer.
                   #   • `_fmp_get` + 5-second TTL cache
                   #   • Convenience fetchers (`_fmp_get_quote`, etc.)
                   #   • Translators (`_fmp_to_*`): FMP shape → the stable
                   #     shapes the frontend already knows how to render
                   #   • Composite endpoints with their own business logic
                   #     (institutional ownership, earnings history)
                   #   • Universal search (`_search_fmp`) — FMP symbol+name
                   #     search classified into stock/etf/fund (via the cached
                   #     `_etf_symbol_set` + the 5-letters-ending-in-X fund
                   #     convention) + 13F institutions matched against the
                   #     cached `_institution_index` (built from the latest-
                   #     filings feed — FMP has no institution name search) +
                   #     GICS sectors matched against FMP_SECTORS / aliases
                   #     (`_search_sectors`, `canonical_sector`)
                   #   • `_sector_overview_fmp(name)` — the sector page bundle
                   #     (today's perf + rank, PE + rank, ~5yr/1260-session cap-
                   #     weighted trend off the sector's SPDR ETF price [_SECTOR_ETF:
                   #     XLK/XLF/…], the sector's biggest companies + best/worst
                   #     movers, industry breakdown; from the sector-performance /
                   #     sector-pe / historical-price-eod / company-screener feeds)
                   #   • `_fund_overview_fmp` — the ETF/mutual-fund page bundle
                   #     (/etf/info + holdings + countries; N-PORT disclosure
                   #     fallback for funds without /etf coverage)
                   #   • `_institution_fmp(cik)` — the institution page bundle
                   #     (performance summary + industry breakdown + portfolio
                   #     extract diffed against the prior quarter)
                   #   • Market dashboard helpers — `market_indexes` /
                   #     `market_sectors` / `market_movers` / `market_news` /
                   #     `market_calendar` (plain-data, reused by
                   #     ai.market_summary) + the `_market_overview_fmp` and
                   #     `_market_calendar_fmp` route adapters for the home page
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
                   #     `summarize_earnings_transcript`,
                   #     `market_summary` (the home-page AI market brief)
                   #   • `_build_metrics_brief` (the analysis-summary
                   #     prompt builder — lives here because its only
                   #     consumer is `analysis_summary`)

analyze.py         # Statistical evaluator (port of Trade_Analysis.py).
                   #   • `compute_metrics(closed_trades, num_trials,
                   #     benchmark, folder)` — the top-level orchestrator
                   #   • Core stats, equity/risk, PSR/DSR, drop-N, Monte
                   #     Carlo, stability, concentration, SPY benchmark,
                   #     deterministic heuristic verdict
                   #   • `save_snapshot(user_id, folder, metrics, …)` — shapes
                   #     the snapshot and persists it for ONE user via
                   #     db.save_snapshot_row. `compact_snapshot` / `json_safe`
                   #   • Cancellation set (`mark_cancelled`)
                   # No Flask, no Claude. Pure math + snapshot shaping; the
                   # actual history I/O lives in db.py (per-user DB rows, not a
                   # shared file — so concurrent users can't corrupt each other).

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
                   #   • Auth: `requires_auth` decorator + `current_user_id()`;
                   #     login / register / logout / index. Registration is
                   #     gated by OPEN_SIGNUP / SIGNUP_CODE (the shared code; no
                   #     admin or per-user invites anymore).
                   #   • Guest tier: `public_route(user_limit, guest_limit,
                   #     window, ticker_quota=)` gates the read-only research
                   #     routes for BOTH signed-in users (per-user cap) AND
                   #     anonymous guests (per-IP cap via cache's fail-closed
                   #     guest limiter; tier OFF → behaves like requires_auth).
                   #     The dispatcher additionally restricts guests to
                   #     `_GUEST_ENDPOINTS`; everything else → `_signin_required`
                   #     (401 + signin_required flag, which the SPA turns into a
                   #     "sign in free" nudge instead of a /login redirect).
                   #     `_is_guest()` / `_current_plan()` returns 'guest' when
                   #     there's no user_id; index serves the SPA to guests.
                   #     /verify-email + /resend-verification (email confirmation
                   #     — password sign-ups are created unverified, emailed a
                   #     link, and BLOCKED at login until they confirm; GET shows
                   #     a confirm button, POST consumes the token so a link
                   #     prefetch can't burn it; welcome email sent on confirm);
                   #     /forgot-password + /reset-password (single-use emailed
                   #     token via db.create_password_reset + mailer; the forgot
                   #     form answers identically whether or not the account
                   #     exists, and is IP-throttled via the shared cache.login
                   #     counters); /auth/google + /auth/google/callback
                   #     ("Sign in with Google", OIDC via Authlib — verified-
                   #     email only; resolves via db.find_or_link_google_user,
                   #     and with SIGNUP_CODE/closed signup signs in EXISTING
                   #     accounts only, never creates one). Session cookie
                   #     hardening applied to `app` here.
                   #     Remember-me (persistent login): a `_remember_autologin`
                   #     before_request restores the session from a long-lived,
                   #     revocable `ss_remember` cookie (db.remember_tokens) when
                   #     the session cookie is gone; the login form's "Keep me
                   #     signed in" checkbox + Google sign-in issue it, /logout
                   #     revokes this device, /logout-all revokes every device.
                   #     Stateful + revocable but NON-rotating (the common pattern).
                   #   • `/api/market/{overview,calendar,summary}` — the home-
                   #     page market dashboard (market-wide data, so off the
                   #     per-ticker dispatcher; `summary` is the Claude brief)
                   #   • `/api/store` (GET) + `/api/store/<key>` (PUT/DELETE) —
                   #     the per-user key/value API backing the frontend Store
                   #   • `/api/<endpoint>/<ticker>` dispatcher + `_API_ROUTES`
                   #     dict + `_ep_*` adapters (incl. `fund-overview` and
                   #     `institution` — the latter takes a CIK in the
                   #     <ticker> slot)
                   #   • `/api/search?q=` — universal search (off the
                   #     dispatcher because institution names contain spaces)
                   #   • `/api/sector?name=` — the sector page (off the
                   #     dispatcher because sector names contain spaces; ?name=
                   #     validated via fmp.canonical_sector → 404 if unknown;
                   #     market-wide data, so no Pro gate)
                   #   • `/api/analyze`, `/api/analyze-history` family
                   #     (user-scoped via db.* + current_user_id())
                   #   • `/api/strategy/{describe,find,find-auto}`
                   #   • `/api/me` — the signed-in user's plan + AI usage, so the
                   #     SPA can apply the freemium gates at boot.
                   #   • Freemium (server-enforced): `_is_pro()` +
                   #     `free_quota(feature, limit)` (lifetime AI caps via
                   #     db.feature_usage, counted only on a 2xx). EVERY Claude-
                   #     backed feature is metered at a lifetime free cap, then
                   #     402/blocked; Pro is uncapped. `_FREE_AI_LIMITS` is the
                   #     single source of the per-feature caps AND the /api/me
                   #     `limits` map (the SPA reads it as Plan.limit(feature), so
                   #     all the "N free left" copy stays in sync). Current caps:
                   #     market_brief 10; news_chart 5; events/company_desc/
                   #     transcript 3; analyze/strategy_describe/find_setups/
                   #     find_auto 2. There is no hard Pro-only AI gate anymore (the
                   #     old `requires_pro` decorator + `_AI_PRO_ONLY` set are gone).
                   #     Two metering shapes:
                   #       – Decorator `free_quota` (any 2xx = a use): market/summary
                   #         (`market_brief`), strategy/find-auto (`find_auto`).
                   #       – Hand-rolled (count only a USEFUL Claude generation):
                   #         `_ep_summarize` (news_chart; skips `noContent` quiet
                   #         windows), `_ep_events` (events; skips an empty
                   #         "no upcoming events" result), `_ep_company_description`
                   #         (counts only when source='claude', not the raw-text
                   #         fallback), `_ep_earnings_transcript` (raw transcript
                   #         ALWAYS free; the summary is metered + only generated on
                   #         ?summary=1, counted only when Claude returns bullets).
                   #     The SPA does NOT auto-spend uses on passive navigation: the
                   #     features that used to auto-load (market brief on the home
                   #     dashboard, company summary + transcript summary on the
                   #     profile page) render a `freeAIGate` "Generate (N of 2 free
                   #     left)" button for free accounts and only fetch on click;
                   #     Pro keeps auto-loading. company-description/earnings-
                   #     transcript signal the free state inline (200 + `pro_required`
                   #     / `summary_pro_required` once exhausted, `summary_metered`
                   #     while uses remain); the decorator features 402. Data trims
                   #     live in plan-aware `_ep_*` adapters: `_ep_fundamentals`
                   #     (3yr/6q), `_ep_institutional_activity` (8 quarters; the
                   #     stream route too). 402 is the SPA's "show Upgrade nudge"
                   #     signal.
                   #   • Billing (Stripe, via billing.py): `/api/billing/checkout`
                   #     (start a Pro subscription → hosted Checkout URL),
                   #     `/api/billing/portal` (manage/cancel → Customer Portal),
                   #     `/api/billing/sync` (re-read plan from DB into the session
                   #     after returning from Checkout), and `/api/stripe/webhook`
                   #     (NO auth — Stripe calls it; the signature check IS the
                   #     auth, and it's the only thing that flips users.plan).
                   #     /api/me also reports billing_enabled + can_manage_billing.
                   #   • Rate limiting: the `rate_limited(limit, window)`
                   #     decorator (per signed-in user, 429 JSON; place BELOW
                   #     @requires_auth) on the API routes — dispatcher 120/min,
                   #     search 30/min, market/summary 10/min, strategy/* 6/min,
                   #     analyze 5/min+25/hr (two stacked) — plus inline per-IP
                   #     caps on the pre-login pages (register 5/hr, login 20/min,
                   #     reset 10/15min, google start 20/hr). All via
                   #     cache.rate_limit_ok (no-op without Redis). `app.wsgi_app`
                   #     is wrapped in ProxyFix(x_for=1) so those per-IP caps +
                   #     the login throttle see the real client IP behind
                   #     Railway's proxy, not the proxy's.
                   # Routes are deliberately thin: parse, delegate, return.
                   # Business logic does NOT live in this file.

stock_research.html  # Single-file SPA frontend (~9,300 lines). The backend
                     # makes no assumptions about its structure beyond the
                     # endpoints it calls.

analysis_history.json  # LEGACY. History is now per-user DB rows (db.py);
                       # this file is no longer read or written. Gitignored.
stockscope.db          # Local SQLite database (dev fallback when DATABASE_URL
                       # is unset). Gitignored. Prod uses Postgres, not this.
.env                   # Secrets. NEVER commit. NEVER modify without explicit
                       # user instruction.
Procfile               # `web: gunicorn stock_server:app --workers 2
                       # --threads 4 --worker-class gthread …` — deploy
                       # entrypoint. gthread workers give I/O concurrency
                       # (the app mostly waits on FMP) without gevent's
                       # monkey-patching gotchas.
requirements.txt       # Runtime deps: flask, gunicorn, requests,
                       # python-dotenv, numpy, scipy, redis, tzdata,
                       # SQLAlchemy, psycopg2-binary (Postgres driver),
                       # Authlib (Google OAuth),
                       # stripe (Pro subscription billing).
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
routes        →  ai, analyze, strategy, fmp, db, cache, mailer, billing, config
strategy      →  ai, fmp, config
analyze       →  fmp, db              (config only transitively)
ai            →  cache, fmp, config    (fmp: _fmp_get, news translator, earnings-history helper)
fmp           →  cache, config
cache         →  config               (config.REDIS client)
db            →  config               (config.DATABASE_URL)
mailer        →  config               (RESEND_API_KEY/MAIL_FROM vars + HTTP session)
billing       →  config, db           (the STRIPE_* vars + plan/customer writes)
config        →  (stdlib + flask + dotenv + requests + redis + sqlalchemy)
```

No cycles. `config` is the leaf, `routes` is the root, the feature modules sit
in between. `cache` and `db` both sit just above `config` (they only need the
Redis client / DATABASE_URL respectively); `fmp`, `ai`, and `analyze` are their
consumers.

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
| A new table / query / account feature | `db.py` — add the table + data-access function; routes call it |
| A new outbound email | `mailer.py` — new `_*_HTML` template + `send_*` function calling `send_email`; callers send best-effort |
| A new piece of per-user client data | add a `Store` method in `stock_research.html` (it auto-persists via `/api/store`) — don't invent a new endpoint |
| A new async data view / loading state | use the skeleton helpers (`skeletonPage` / `skeletonBody` / `skelTable` / `skelCard` / `skelTiles`) — never a bare spinner or "Loading…" text for content (see Frontend notes → "Loading states") |

**Do not** add a new `@app.route` AND its business logic in the same place.
The route parses + delegates; the work happens in one of the feature modules.

### Environment variables

Read once in `config.py` (via `python-dotenv`); nothing else touches
`os.environ`.

| Var | Purpose / behaviour when unset |
|---|---|
| `FMP_KEY` | Financial Modeling Prep key — powers every data endpoint. Data routes return **503** when unset. |
| `ANTHROPIC_KEY` | Anthropic key — powers all `ai.py` features. Each returns an error string (callers fall back) when unset. |
| `DATABASE_URL` | SQL database for accounts + all per-user data (`db.py`). **LOAD-BEARING — no graceful fallback.** When unset, falls back to a local SQLite file (`stockscope.db`) for dev. **Production MUST set this to a Postgres URL** — gunicorn's multiple workers would hit SQLite lock errors. (`postgres://` is auto-normalised to `postgresql://`.) |
| `OPEN_SIGNUP` | `"1"` = anyone can self-register; `"0"`/unset = registration requires the shared `SIGNUP_CODE`. Overrides `SIGNUP_CODE` (fully open). |
| `SIGNUP_CODE` | A single SHARED registration code — the gate for new accounts. When set (and `OPEN_SIGNUP` off), `/register` requires this exact code (constant-time compare; reusable by everyone you share it with). **With neither `OPEN_SIGNUP` nor `SIGNUP_CODE` set, registration is CLOSED.** (There is no admin account or per-user invite system — this is the only signup gate.) |
| `PRO_EMAILS` | Comma-separated emails auto-promoted to the `'pro'` plan on login (the freemium stopgap until Stripe drives `users.plan`). Lets you flip your own account to full access without touching the DB. Everyone else defaults to `'free'`. |
| `SECRET_KEY` | Flask session-signing key. Defaults to a random per-boot value, so logins drop on restart unless set. **Must be set to a fixed value once you run more than one worker/host**, or cookies signed by one don't validate on another. |
| `COOKIE_SECURE` | `"1"`/unset = session cookie is HTTPS-only (production default). The local dev runner (`stock_server.py __main__`) forces it OFF so login works over `http://localhost`. |
| `GUEST_TIER` | **Default OFF.** `"0"`/unset = `/` redirects anonymous visitors to `/login` exactly as before the tier existed. `"1"` = anonymous visitors get the read-only **guest** tier (`/` serves the SPA, which boots in guest mode from `/api/me`'s `signed_in:false`). Left dark by default; flip to `"1"` in prod once verified (and back to off if abuse spikes). |
| `GUEST_RATE_FAILCLOSED` | `"1"`/unset = the per-IP guest limiter (`cache.py`) **fails CLOSED** when Redis is down — guest API calls return 503 rather than running unthrottled (an open API with no limiter is a bot magnet). The dev runner (`stock_server.py __main__`) forces it OFF so local guest testing works without Redis (same dev-only spirit as `COOKIE_SECURE`). Signed-in users are never affected. |
| `REDIS_URL` | Connection URL for the shared cache (`cache.py`). **If unset or unreachable, `config.REDIS` is None and the cache layer no-ops — the app runs identically without it.** On Railway, add a Redis service and reference its URL here. |
| `RESEND_API_KEY` | Resend API key (`re_…`) — powers all transactional email (`mailer.py`). Set this + `MAIL_FROM` (with a Resend-verified sending domain) to enable email. Uses the shared HTTP session, so no extra dependency. **Unset = email disabled** (sends no-op; never load-bearing). |
| `MAIL_FROM` | The From header for outbound email, e.g. `StockScope <noreply@stock--scope.com>`. **Must be an address at the Resend-verified sending domain.** Unset = email disabled. |
| `APP_BASE_URL` | Public base URL (no trailing slash), used to build links inside emails — the password-reset link and the welcome CTA — and the Google OAuth redirect URI. When unset, reset links + the OAuth redirect fall back to the request's host URL; the welcome button is omitted. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google OAuth 2.0 Web-client credentials for "Sign in with Google" (`routes.py`). The client's authorized redirect URI must be `{APP_BASE_URL}/auth/google/callback`. **If either is unset, the button is hidden and the /auth/google routes bounce to /login** — same degrade-to-off as Redis/Resend. |
| `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` / `STRIPE_PRICE_ID` | Stripe billing for the Pro plan (`billing.py`). Secret API key, the webhook signing secret for `/api/stripe/webhook`, and the recurring $9.99 CAD price id. **If `STRIPE_SECRET_KEY`/`STRIPE_PRICE_ID` are unset, billing is disabled** — the freemium gates still work, the checkout/portal routes 503, and the SPA hides the Upgrade button. Test-mode and live-mode keys/price/webhook-secret are distinct. |
| `PORT` | Dev-server port (`stock_server.py`). Defaults to `5000`. |

`APP_PASSWORD` is **retired** — the single shared-password gate was replaced by
real per-user accounts (`db.py`). `requires_auth` now checks the signed-in
`user_id`; there is no "open" mode. `FINNHUB_KEY` may still sit in `.env` —
legacy from the pre-FMP data source, read nowhere. Safe to delete both.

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

The translators in `fmp.py` (`_fmp_to_quote`, `_fmp_to_profile`,
`_fmp_to_metrics`, `_fmp_to_news`, `_fmp_to_recommendations`,
`_fmp_to_candles`, plus the institutional `ownership`/`holders` buckets built
in `_institutional_data`) define the response shapes the SPA renders. They are
an interface contract, deliberately decoupled from FMP's wire format so a
provider swap only ever touches `fmp.py`. **Don't change those shapes** unless
you also update the frontend; the SPA reads specific field paths like
`ownership.quoteSummary.result[0].institutionOwnership.ownershipList[].position.raw`.
(Historical note: the shapes descend from the app's original Finnhub/Yahoo/
Nasdaq providers — names were scrubbed, nesting kept.)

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
   users. `cache.get_or_fetch` (cross-worker single-flight),
   `cache.fmp_call_allowed` (shared per-minute FMP budget), and the
   `login_attempt_ok`/`record_login_failure`/`clear_login_failures` trio (shared
   brute-force throttle on /login) are its members.
   Reach for it ONLY for data that is (a) identical across users and (b)
   expensive or quota-consuming to refetch. Current consumers:
     • `fmp._institutional_activity_fmp` — per-quarter 13F data, one cache key
       per (ticker, quarter) so a new quarter is incremental (1 fetch), not a full
       reload. Closed quarters frozen ~90d; the newest 2 are PROBE-KEYED on filing
       state (`_inst_quarter_tag` — filer count + size from positions-summary), so
       a new/amended 13F filing rolls the key and shows on the very next load
       (falls back to a 12h time-based refresh if the probe is unavailable).
       Because that probe key rolls often (and can flap to the untagged key),
       each recent quarter ALSO keeps a stable `:last` last-good copy (via
       `cache.put`/`cache.peek`, ~90d): refreshed on every non-empty fetch, and
       served when a cold refetch transiently fails — so the newest quarter
       never blinks out of the response on a one-off fetch failure.
       The SAME function ALSO caches the per-quarter `symbol-positions-summary`
       under `instsum:{ticker}:{y}Q{q}` keys (closed quarters frozen ~90d, the 2
       newest on the 12h `_INST_RECENT_TTL` via a `:recent` suffix). This one
       small fetch per quarter powers the View Activity page's Historical Put/Call
       chart (`totalPuts`/`totalCalls` per quarter) AND the Overview tiles
       (`totalShares`/`putCallRatio`, derived from the newest non-empty quarter —
       no extra fetch). The Total Institutional Shares Held bar chart is NOT a
       separate fetch: it's summed client-side from the already-cached holder rows.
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
     • `fmp._next_earnings_fmp` — the NEXT scheduled earnings date for one ticker
       (the home page's "Earnings This Week" lookup box). Soonest report whose
       actuals aren't in yet, from `/earnings` (which honours the symbol param,
       unlike the global `/earnings-calendar`). Keyed `next-earnings:{ticker}`,
       reset at end of each US/Eastern day. A legit "nothing scheduled" answer
       (date=None) IS cached; a failed fetch is not.
     • `fmp._insider_activity_fmp` — the dedicated Insider Activity ("View All")
       page. Keyed per ticker (`insider_activity:{ticker}`), reset at end of each
       US/Eastern day. `_insider_activity_data` is the uncached producer: it
       paginates the per-symbol `/insider-trading/search` endpoint (the `/latest`
       endpoint IGNORES the symbol param — it's a global feed) up to 1000 raw
       filings, filters to open-market purchases (P) + sales (S) only via
       `_is_open_market_insider_txn`, and sorts newest-first — all server-side.
       (The fundamentals bundle's `insider_trading` slice uses the SAME search
       endpoint, page 0, and is filtered client-side for the on-page preview.)
     • `fmp.market_indexes` / `market_sectors` / `market_movers` /
       `market_news` / `market_calendar` — the home-page market dashboard.
       Indexes (one /batch-quote of ^GSPC/^IXIC/^DJI/^RUT/^VIX/^TNX) and the
       sector snapshot (most recent trading day — walks back over weekends) →
       `mkt:indexes|sectors`, 2 min. Movers do NOT use FMP's penny-dominated
       /biggest-gainers lists; instead a junk-free universe (`mkt:mover-universe`,
       a /company-screener of US common stocks ≥ $1B, ETFs/funds excluded —
       ~2,600 names, cached EOD-Eastern) is quoted in parallel /batch-quote
       chunks and ranked by today's move → `mkt:movers`, 2 min (gainers/losers
       by change% with a $10M dollar-volume floor, actives by dollar-volume).
       General headlines → `mkt:news`, 2 min. The week's calendar bundle
       (`mkt:calendar`, EOD-Eastern reset) filters the global earnings feed to
       US major-exchange listings ranked by market cap via chunked
       /batch-quote calls and keeps high-impact US econ events; it ALSO keeps
       a process-local daily memo (same two-tier pattern as the search
       indexes) because the build costs ~7 FMP calls and would otherwise
       re-run per home view on a no-Redis dev box. All market-wide →
       identical across users. `_market_overview_fmp` composes the four live
       pieces in parallel for `/api/market/overview`.
     • `fmp._sector_overview_fmp` — the sector page bundle (`sector:{name}`,
       10 min): today's performance + rank and trailing PE + rank (the PE
       snapshot is its own `mkt:sector-pe` key, 2 min, shared shape with the
       dashboard's `mkt:sectors`), a ~5-year (~1,260-session) cap-weighted
       price series off the sector's SPDR ETF (`/historical-price-eod`, NOT the
       equal-weighted /historical-sector-performance feed — that understates the
       index badly over multi-year spans); the frontend rebases it to a
       cumulative-return line and slices it into 1M/3M/6M/1Y/5Y views client-
       side (one fetch serves every range), and the sector's constituents from
       one `/company-screener` call (≥ $2B cap) with the 60 largest names
       quoted in one `/batch-quote` for today's move → largest companies +
       best/worst movers + industry breakdown. All market-wide → identical
       across users. No probe; a flat 10-min TTL (intraday-ish data, a few
       minutes stale is fine, matching the dashboard sector strip).
     • `fmp._etf_symbol_set` + `fmp._institution_index` — the universal search
       bar's classification indexes. `etf-symbol-list` (one ~14k-row /etf-list
       fetch) tags search results as ETFs; `inst-name-index:hr` (up to
       20×1000-row pages of the 13F latest-filings feed, deduped by CIK,
       13F-HR filers only — 13F-NT notice filers have no holdings of their
       own) IS the institution name search — FMP has none. Both Redis-cached
       3 days AND memoized in a
       process-local daily dict so a no-Redis dev setup doesn't refetch per
       keystroke. The per-keystroke /search-symbol + /search-name calls
       themselves are NOT cached (only the 5s burst cache applies). Every
       suggestion is verified loadable before it's returned: securities via
       one /batch-quote call (no usable price → dropped), institutions via a
       per-CIK /dates probe (`_institution_has_data`, verdict cached 3d under
       `instok:{cik}`, fail-open) — ~1% of 13F-HR filers have no processed
       data on any FMP endpoint and would otherwise 'Could not load data'.
     • `fmp._fund_overview_fmp` — the ETF / mutual-fund page bundle
       (`fundinfo:{symbol}`): /etf/info + /etf/holdings + country weightings
       (with an N-PORT `/funds/disclosure` fallback for mutual funds without
       /etf coverage). Reset at end of each US/Eastern day. Quote, candles, and
       news on those pages stay on the existing live endpoints.
     • `fmp._institution_fmp` — the institution (13F manager) page bundle
       (`instpage:{cik}:{y}Q{q}`, 12h via `_INST_RECENT_TTL`): holder
       performance summary (headline stats + AUM history), industry breakdown,
       and the full portfolio extract diffed against the prior quarter. The
       tiny `/institutional-ownership/dates` probe resolves the newest quarter,
       so a new quarterly filing rolls the key on the next load; 12h catches
       amendments within the quarter.
     • `ai.upcoming_events` and `ai.format_company_description` — paid Claude
       features keyed per ticker, reset at the end of each US/Eastern day via
       `cache.seconds_until_eod_eastern()`.
     • `ai.summarize_earnings_transcript` — keyed per ticker + call date; a
       call's transcript is immutable, so it uses a long TTL (`_TRANSCRIPT_TTL`,
       ~180d) — a new call is a new key and a fresh fetch, not a daily reset.
     • `ai.market_summary` — the home-page AI market brief
       (`mkt:ai-summary`, 2 min): Claude bullets built from the
       already-cached `fmp.market_*` pieces. Single-flight caps the whole
       user base at ~30 Claude calls per hour; the frontend hides the card
       when this endpoint errors (e.g. no ANTHROPIC_KEY).
     (The first three used to be the in-process memo dicts in `ai.py`; they
     moved here so workers share them and they survive restarts.)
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

- **Home dashboard.** `renderWelcome` is no longer just a search box: it
  renders the hero search plus the market dashboard (index strip, AI brief,
  sector performance, market headlines, movers tabs, earnings + economic
  calendars), fed by three parallel fetches — `/api/market/overview`,
  `/api/market/calendar`, `/api/market/summary` — kicked off by
  `loadDashboard()`. Every section starts as a skeleton and is filled by its
  own `renderDash*` function; each renderer no-ops when its container is gone
  (the user searched away mid-fetch). Responses sit in a ~2-min client-side
  cache (`_dash`) so `goHome()` repaints instantly instead of re-showing
  skeletons. The AI-brief card hides itself when `/api/market/summary` errors
  (no ANTHROPIC_KEY); the other cards degrade to a one-line "Unavailable."
  note. Mover rows and earnings chips route through `quickSearch(symbol)`.
- **Universal search + asset-type dispatch.** Both search inputs (topbar +
  welcome screen) get a grouped typeahead via `attachSearchDropdown(inputId,
  ddId, onSubmit)` (debounced `/api/search?q=` → Sectors / Stocks / ETFs /
  Mutual Funds / Institutions). Picking a symbol — or pressing Enter on a raw
  ticker — goes through `searchStock()`, which fetches the profile FIRST and
  dispatches on its `isEtf` / `isFund` flags: ETFs and mutual funds render via
  `loadFundPage`/`renderFundPage`, stocks continue down the original parallel
  fetch to `renderPage`. So the dropdown's type tags are cosmetic — a mistag
  self-corrects at dispatch. Institutions render via
  `showInstitutionPage(cik, name)` → `renderInstitutionPage` (keyed by CIK,
  not ticker). Sectors (the 11 GICS sectors) render via `showSectorPage(name)`
  → `renderSectorPage` (keyed by canonical sector name → `/api/sector?name=`);
  a sector name typed directly into the bar is caught BEFORE the profile fetch
  by `_canonicalSector()` (the frontend mirror of fmp.py's FMP_SECTORS +
  `_SECTOR_ALIASES`). Both institutions and sectors DO appear in Recently
  Searched: the `recent_tickers` list holds plain ticker strings AND
  `{type:'inst', cik, name}` / `{type:'sector', name}` objects (saved by
  `saveRecentInstitution` / `saveRecentSector`, reopened via
  `quickInstitution(cik)` / `showSectorPage(name)`). When the typed text matches
  no known symbol (`NOT_FOUND`), `showSimilarResults` renders the same
  /api/search matches as a clickable grouped page instead of an error. The
  fund/institution/sector/similar renderers set `_chartTicker = null` so the
  stock-only sub-pages (chart, fundamentals, analyst, 13F history) can't act
  on a stale ticker.
  inline `<script>`. Keys: `recent_tickers`, `ss_trades`, `ss_closed_trades`,
  `ss_folders`, `ss_current_folder`, `ss_pnl_mode`, plus per-folder
  `ss_strategy_<id>`, `ss_watchlist_<id>`, `ss_setups_<id>`, `ss_last_viewed_<id>`.
  `Store` is **server-backed**, not localStorage: it holds a synchronous
  in-memory cache hydrated once from `GET /api/store` on load (the boot awaits
  `Store._hydrate()` before first render), getters read it synchronously, and
  setters write the cache + debounce a `PUT /api/store/<key>` (DELETE for
  `clearSetups`). So this data is private per account and follows the user
  across devices. **Keep `Store`'s method signatures synchronous** — that's what
  lets the rest of the SPA stay unchanged. A one-time import migrates any old
  localStorage data up on first login. A `fetch` wrapper redirects to `/login`
  on any `401` (expired session).
- **Freemium gates (`Plan`).** A `Plan` module (next to `Store`) hydrates from
  `GET /api/me` at boot — `Plan.isPro()`, `.remaining(feature)`, `.noteUse()`,
  plus the front-end-enforced caps `MAX_STRATEGIES`/`MAX_TRADES`/`MAX_WATCHLIST`
  (1 / 10 / 25). Gated features call `showUpgrade(msg)` (a modal) or render
  `proLock(msg)` / `proBadge()` inline; a `402` from any Pro endpoint is the
  "show the Upgrade nudge" signal. The server is the real enforcer — these are
  UX only. Trade/strategy/watchlist caps (#8) are front-end-only by design (the
  Store API is a dumb KV).
- **Guest tier (`Plan.isGuest()`).** When `/api/me` reports `signed_in:false`,
  the SPA runs in guest mode: `Plan.isGuest()` is true, `Store` persists to a
  `guest:`-namespaced `localStorage` instead of the server (Plan is hydrated
  BEFORE Store at boot so Store knows which), `_applyGuestNav()` hides the
  account-only topbar (Watchlists / Track Trades / Profile / billing) and shows a
  "Sign in free" button, and `renderWelcome` shows `_guestBanner()`. Account-only
  entry points (`showFundamentals`, `showAnalystActivity`, `showInsiderPage`,
  `showInstitutionalActivity`, `showVisualizeTrade`, `showTrackedTrades`,
  `openAISuggestions`, `showWatchlists`, the AI gates, `analyzeRange`) guard with
  `guestBlocked(msg)` → `showSignin(msg)` (modal) or render `guestLock(msg)`
  inline — the guest equivalents of `showUpgrade`/`proLock`. The global
  `window.fetch` 401 handler shows `showSignin()` for guests (a `signin_required`
  feature) instead of redirecting to `/login` (an expired session for signed-in
  users). The chart + news/earnings markers stay free for guests; only the AI
  "Analyze Period" summary is gated.
- **Loading states (skeletons).** Any async area that will be REPLACED by fetched
  content must show a shimmer **skeleton** while it loads — never a bare spinner or
  bare "Loading…" text. Use the reusable helpers near `searchStock` in the inline
  `<script>` (and the `.skel*` CSS next to `.spinner`): `skelLine`, `skelLines(n)`,
  `skelTiles(n)`, `skelBlocks(n)`, `skelTable(rows, cols)`, `skelCard(lines)`,
  `skeletonPage()` (the main research page), and `skeletonBody()` (the generic
  full-screen sub-page: fundamentals / analyst / institutional / transcript).
  **When you add a new data view or a new fetch-and-render path, give it a skeleton
  too** — match the real layout's shape (a grid of tiles → `skelTiles`, a table →
  `skelTable`, a card → `skelCard`). Keep the helpers + the `.skel*` CSS in sync.
  The deliberate EXCEPTIONS (keep their spinner/progress, NOT a skeleton): active
  *computations* whose result isn't a fixed-shape layout — the `/api/analyze`
  Monte-Carlo run and the AI "Find Setups" triage — and the lightweight-charts
  canvases (`chartStatus` / `vtStatus` / `vwStatus`), which manage their own
  draw lifecycle. Skeletons are for content that appears in place; spinners are
  for "working on it."
- All three lightweight-charts instances use `createBaseChart(container,
  overrides)` for the shared config and `createOhlcHoverBar(container, chart,
  series, data)` for the OHLC hover pill. Don't duplicate that setup inline.
- The `vtChart` (Visualize Trade) anchors the rightmost candle imperatively
  via `subscribeVisibleLogicalRangeChange`. Don't add `fixRightEdge: true`
  to it — that disables time-axis extension.
