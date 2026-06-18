"""
StockScope — entrypoint.

  Local:       python stock_server.py
  Production:  gunicorn stock_server:app

The app itself lives in routes.py (where every @app.route decorator is).
This file re-exports `app` so the gunicorn command above keeps working,
and provides the local-dev runner. Everything else is in:

    config.py    — env vars, HTTP session, JSON helpers, login page
    fmp.py       — Financial Modeling Prep data layer + translators
    ai.py        — Claude system prompts + claude_call + features
    analyze.py   — statistical evaluator (Trade_Analysis.py port)
    strategy.py  — chart patterns + snapshot fetching + Find Setups triage
    routes.py    — Flask app + all @app.route handlers

See CLAUDE.md for the dependency graph and conventions.
"""
from config import PORT
from routes import app   # gunicorn imports this name


if __name__ == '__main__':
    # Local dev runs over plain http://localhost, where a Secure-flagged session
    # cookie would never be sent — so login would silently fail. Disable Secure
    # for the dev runner only; production (gunicorn behind HTTPS) keeps it on.
    app.config['SESSION_COOKIE_SECURE'] = False
    # The guest tier fails CLOSED without Redis in production (an open API with no
    # limiter is a bot magnet). Local dev usually has no Redis, so relax that here
    # only — otherwise guest browsing would 503 on a dev box. Same dev-only spirit
    # as the cookie override above.
    import cache
    cache.GUEST_RATE_FAILCLOSED = False
    # ASCII arrow on purpose: Windows consoles default to cp1252, where a
    # Unicode arrow makes this very print crash the server at startup.
    print(f'\n  StockScope  ->  http://localhost:{PORT}\n')
    app.run(host='0.0.0.0', port=PORT, debug=False)
