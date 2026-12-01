# StockScope
 
Stock research and trading-strategy analytics in one place: live quotes, fundamentals, analyst consensus, 13F institutional ownership, ETF, fund and sector data, plus tools to track your trades and test whether your strategy has a statistically real edge.
 
**Live site:** [stock--scope.com](https://stock--scope.com)
(Site may be unavailable due to high monthly fees, as this was only a temporary side project)
 
**Built with:** Python, Flask, PostgreSQL, Redis, vanilla JavaScript, Anthropic Claude API, Stripe, Google OAuth, Gunicorn, Railway
 
---
 
## Features
 
### Market dashboard
 
- Index strip: S&P 500, Nasdaq, Dow, Russell 2000, VIX, and the 10-year Treasury yield
- AI-written daily market brief
- Sector performance and top movers, ranked from about 2,600 US stocks above $1B market cap so penny stocks and leveraged ETFs don't crowd the list
- Market headlines, this week's notable earnings, high-impact US economic events, and a next-earnings lookup for any ticker
### Universal search
 
One search bar covers stocks, ETFs, mutual funds, 13F institutions, and the 11 GICS sectors. Each type opens its own research page.
 
### Stock research
 
- **Overview:** live quote, market cap, average volume, float, average daily range, and average true range
- **Analyst Activity:** consensus gauge, price-target fan chart, recent upgrades and downgrades, per-analyst price targets plotted against the stock price, and rating history
- **Company Profile:**
  - TTM key statistics, an AI-summarized company description, and the latest earnings-call transcript with an AI summary
  - Income statement, balance sheet, and cash flow (annual and quarterly), plus year-over-year growth
  - Dividends, splits, key executives, and open-market insider buys and sells
- **Institutional Activity:** up to 10 years (40 quarters) of 13F filings, covering:
  - major holders and quarter-over-quarter position changes
  - each institution's ownership history
  - total institutional shares and put/call history
- **News on Chart:** a 6-month candlestick chart with earnings markers. Select any period and Claude summarizes the news and earnings that moved the price.
### ETFs, funds, institutions, and sectors
 
- **ETF and mutual fund pages:** expense ratio, AUM, NAV, full price history, sector and country weightings, and complete holdings
- **Institution pages** (keyed by SEC CIK):
  - portfolio value history and performance vs the S&P 500
  - industry allocation
  - full 13F holdings with quarter-over-quarter share changes
- **Sector pages:** performance and P/E rank among sectors, a 1-month to 5-year trend chart, largest companies, top movers, and an industry breakdown
### Trading tools
 
- **Visualize Trade:** drag take-profit, entry, and stop-loss lines on the chart. Risk:reward and position size are calculated from your maximum portfolio risk.
- **Track Trades:**
  - organize trades into strategy folders
  - active trades auto-close when price hits the take-profit or stop-loss
  - P&L shown as additive or compounded
- **Watchlists:** live prices, watchlist vs market performance, sector allocation, and market-cap breakdown
- **AI Suggestions:** Claude infers your strategy from your trade history and triages a watchlist into Buy Now, Setting Up, or Skip. It can also derive screener filters from your watchlist and scan the market for similar setups.
---
 
## Strategy Analysis
 
The analysis runs on a strategy folder's closed trades (minimum 3) and returns a verdict: **Likely Winning**, **Promising but Unproven**, **Insufficient Evidence**, or **Likely Not Viable**. The verdict is backed by:
 
| Category | Metrics |
|---|---|
| Core | Win rate, payoff ratio, profit factor, expectancy, SQN |
| Equity and risk | CAGR, max drawdown, Calmar ratio, Ulcer Index, Sharpe, Sortino |
| Significance | One-sample t-test, bootstrap confidence intervals (5,000 resamples), Probabilistic Sharpe Ratio, Deflated Sharpe Ratio |
| Robustness | Edge after dropping the best and worst N trades, stability across halves and thirds, edge-decay trend test, power analysis |
| Monte Carlo | 3,000 runs each of IID, block, stationary, and shuffle resampling, with risk of ruin (a drawdown of 50% or more) |
| Context | Per-ticker P&L concentration and a buy-and-hold SPY benchmark |
 
Claude also writes an assessment of each run. Every run is saved to that strategy's history (the most recent 10 are kept).
 
---
 
## AI Features
 
Eight features use Claude Haiku 4.5. Every call goes through a single wrapper, `ai.claude_call`.
 
| Feature | What it does |
|---|---|
| Market brief | Summarizes indexes, sectors, movers, and headlines into sentiment-tagged bullets |
| News on Chart | Explains the news and earnings behind a selected price move |
| Upcoming events | Lists catalysts for the next 90 days |
| Company description | Condenses the company profile into a short summary |
| Transcript summary | Summarizes the latest earnings call |
| Analysis summary | Writes a verdict-style assessment of strategy statistics |
| Strategy description | Infers a trader's strategy from their trades and chart context |
| Setup triage | Sorts a watchlist into Buy Now, Setting Up, or Skip |
 
**Reliability measures:**
 
- The model returns structured JSON, which is parsed and validated server-side.
- Triage results are sanity-checked:
  - prices must satisfy stop-loss < entry < take-profit
  - risk:reward is recomputed in code
  - picks that contradict themselves are demoted
- Chart patterns are detected in code and given to the model as facts, not left for the model to infer.
- AI outputs are cached in Redis to control cost.
---
 
## Architecture
 
```
stock_server.py       Entrypoint (gunicorn stock_server:app)
routes.py             Flask app: every route, auth, rate limiting, plan gates
fmp.py                Financial Modeling Prep data layer
ai.py                 Claude system prompts and API wrapper
analyze.py            Statistical strategy evaluator
strategy.py           Chart patterns, ticker snapshots, setup triage, screener
cache.py              Redis cache and rate limiters
db.py                 SQL persistence (SQLAlchemy Core)
billing.py            Stripe Checkout, Customer Portal, and webhook
mailer.py             Transactional email (Resend)
config.py             Environment variables, shared HTTP session, helpers
stock_research.html   Single-page frontend (vanilla JavaScript)
build_caching_doc.py  Generates the caching reference document
```
 
Each external service has exactly one module that talks to it: FMP, Claude, Stripe, email, the database, and Redis. `config.py` is the leaf of the import graph and `routes.py` sits at the top.
 
### Design highlights
 
- **Shared cache:** Redis is shared across all Gunicorn workers.
  - Single-flight locking means many simultaneous requests for the same missing data trigger only one fetch.
  - Failed fetches are never cached.
  - A 5-second in-process cache de-duplicates the parallel calls a single page load fires.
- **Probe-based invalidation:** tiny one-row requests check for a new analyst grade, price target, financial filing, or 13F filing. When one appears, the cache key changes, so new data shows up immediately without short expiry times. Closed 13F quarters never change, so they are cached long-term.
- **Graceful degradation:** Redis, Claude, email, Google sign-in, and Stripe are all optional. If one is unconfigured or down, the app keeps running without that feature. The one exception is the guest tier, which shuts off without Redis rather than run unthrottled.
- **Rate limiting:**
  - a shared FMP budget of 2,700 calls per minute across all workers
  - per-user and per-IP request limits
  - login brute-force throttling
- **Streaming:** the 13F history page streams per-quarter loading progress to the browser with Server-Sent Events.
---
 
## Accounts and Plans
 
**Authentication:**
 
- Email and password, with scrypt password hashing and email verification
- Google sign-in
- Password reset via single-use, hashed, 1-hour tokens
- Revocable 14-day "keep me signed in" tokens, plus "sign out everywhere"
**Tiers:**
 
| | Guest | Free | Pro |
|---|---|---|---|
| Market dashboard, search, quotes, charts, news | Yes | Yes | Yes |
| Financial statements | No | 3 years / 6 quarters | Full history |
| 13F institutional history | No | 8 quarters | 40 quarters |
| AI features | No | Limited free uses | Unlimited |
| Strategies / trades per strategy | No | 1 / 10 | Unlimited |
| Watchlists and trade tracking | No | Yes | Yes |
 
Plan limits are enforced on the server, and AI usage is metered per account. The guest tier is off by default (`GUEST_TIER=0`).
 
**Pro is currently free.** Monetization is disabled, so "Upgrade to Pro" grants Pro instantly. The Stripe Checkout flow, Customer Portal, and signature-verified webhook remain in `billing.py`.
 
**Security:**
 
- HttpOnly, SameSite, and Secure session cookies
- Security response headers and a 2 MB request-size cap
- URL sanitization for all third-party data
- Per-user data isolation in the database
---
 
## Getting Started
 
### Requirements
 
- Python 3.9 or newer
- An API key from [Financial Modeling Prep](https://site.financialmodelingprep.com)
- Optional: an Anthropic API key (for AI features), PostgreSQL, Redis
### Install
 
```bash
git clone https://github.com/Skrrrt4046/StockScope.git
cd StockScope
pip install -r requirements.txt
```
 
### Configure
 
Create a `.env` file in the project root. The minimum for local use:
 
```
FMP_KEY=your_fmp_key
ANTHROPIC_KEY=your_anthropic_key
SECRET_KEY=any_long_random_string
OPEN_SIGNUP=1
```
 
### Run
 
```bash
python stock_server.py
```
 
Then open [http://localhost:5000](http://localhost:5000).
 
### Local development notes
 
- Without `DATABASE_URL`, the app uses a local SQLite file (`stockscope.db`).
- Without `REDIS_URL`, the app runs without the shared cache.
- The dev runner turns off Secure cookies so sign-in works over plain `http://localhost`.
- **Email verification:** password sign-ups must confirm their email before signing in. Locally, either configure Resend, use Google sign-in, or mark your account verified directly:
```bash
sqlite3 stockscope.db "UPDATE users SET email_verified = 1 WHERE email = 'you@example.com';"
```
 
### Environment variables
 
| Variable | Purpose |
|---|---|
| `FMP_KEY` | Financial Modeling Prep API key (required for market data) |
| `ANTHROPIC_KEY` | Claude API key; AI features are disabled without it |
| `SECRET_KEY` | Signs session cookies. Set a fixed value so sessions survive restarts |
| `PORT` | Server port (default 5000) |
| `DATABASE_URL` | Postgres connection URL. Required in production; falls back to SQLite |
| `REDIS_URL` | Redis connection URL for the shared cache and rate limiters |
| `OPEN_SIGNUP` | `1` lets anyone register |
| `SIGNUP_CODE` | Invite code required to register when `OPEN_SIGNUP` is off |
| `PRO_EMAILS` | Comma-separated emails automatically given Pro |
| `GUEST_TIER` | `1` lets visitors browse without signing in |
| `GUEST_RATE_FAILCLOSED` | `1` (default) blocks the guest tier when Redis is unavailable |
| `COOKIE_SECURE` | `1` (default) restricts session cookies to HTTPS |
| `APP_BASE_URL` | Public URL used in email links and the OAuth redirect |
| `RESEND_API_KEY`, `MAIL_FROM` | Transactional email through Resend |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google sign-in |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_ID` | Stripe billing |
 
---
 
## Deployment
 
StockScope runs on Railway with PostgreSQL and Redis services:
 
```bash
gunicorn stock_server:app
```
 
For production:
 
- Set `DATABASE_URL` to Postgres. SQLite can't handle several worker processes writing at once.
- Set `REDIS_URL`, a fixed `SECRET_KEY`, and `APP_BASE_URL`.
- For Google sign-in, register `{APP_BASE_URL}/auth/google/callback` as an authorized redirect URI.
- For Stripe, point the webhook at `{APP_BASE_URL}/api/stripe/webhook`.
---
 
## Data and Disclaimer
 
Market data comes from [Financial Modeling Prep](https://site.financialmodelingprep.com). StockScope is for research and education only and is not financial advice. AI-generated content can be wrong; verify anything before acting on it.
 
