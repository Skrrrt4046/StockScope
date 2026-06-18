"""
StockScope — shared cache layer (Redis-backed, with graceful fallback).

WHY THIS MODULE EXISTS (and deliberately breaks the "no shared cache" rule):
  The app's default caching is intentionally per-feature and short-lived: the
  5-second TTL dict in `fmp._FMP_CACHE` and the per-ticker memo dicts in `ai.py`.
  That design is correct for single/few-user use, and it's documented in
  CLAUDE.md as "don't add a global/shared cache layer."

  This module is the ONE deliberate exception, added for multi-worker / public
  scale (gunicorn with several workers, possibly several hosts). The problem it
  solves: every gunicorn worker is a separate process with its own memory, so
  the in-process dicts above are NOT shared between workers — they can't dedupe
  identical work across users. The worst offender is the institutional-activity
  page, which fetches 20 FMP calls per load even though 19 of those quarters are
  immutable. A process-EXTERNAL store (Redis) lets every worker share one cache,
  so a cold ticker is fetched once and served from cache to everyone after.

GRACEFUL FALLBACK (the safety property):
  If `config.REDIS` is None (no REDIS_URL — e.g. local Windows dev) OR any Redis
  call raises, every function here degrades to "no cache": `get_or_fetch` just
  calls the producer directly, and `fmp_call_allowed` returns True. So with
  Redis absent the app behaves identically to before this module existed, and
  nothing here can take a request down. That's what makes it safe to ship before
  Redis is provisioned, and safe if Redis later has a hiccup in production.

Dependency position: leaf-ish — imports only `config` (for the REDIS client),
so it sits between `config` and the feature modules without forming a cycle.
"""
import json, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from config import REDIS, GUEST_RATE_FAILCLOSED

# ── Single-flight cache ───────────────────────────────────────
_LOCK_TTL   = 60           # lock auto-expires if a worker dies mid-fetch (> the
                           # slowest producer — the 45s transcript Claude call)
_LOCK_WAIT  = 0.1          # seconds between polls while another worker holds the lock
_LOCK_TRIES = 80           # ~8s max wait before giving up and fetching ourselves


def get_or_fetch(key, ttl, producer):
    """Return the cached value for `key`; on a miss, call `producer()` exactly
    once ACROSS ALL WORKERS (single-flight) and cache its result for `ttl`
    seconds.

    Caching rule keys off the producer's return value:
      • `None`  → the fetch FAILED (timeout, Claude error, …). NOT cached, so
                  the next call retries it instead of serving a stale gap.
      • anything else (including a legitimately empty `[]` / `''`) → a valid
                  answer, cached faithfully for `ttl` and returned as-is.
    Because `None` is never stored, a `None` from Redis unambiguously means
    "not cached," which is what lets the empty-but-valid case round-trip.

    Degrades to a plain `producer()` call whenever Redis is unavailable, so the
    caller gets correct data either way — just without the cache speed-up."""
    if REDIS is None:
        return producer()

    try:
        cached = REDIS.get(key)
        if cached is not None:
            return json.loads(cached)

        # Single-flight: the first worker to grab the lock does the real fetch;
        # every other worker waits for it to populate the key instead of firing
        # a duplicate (this prevents a "thundering herd" of N workers all doing
        # the same expensive fetch — 20 FMP calls, or a paid Claude call — at once).
        if REDIS.set(key + ':lock', '1', nx=True, ex=_LOCK_TTL):
            try:
                data = producer()
                if data is None:
                    return None         # failed fetch — don't cache; retry next time
                REDIS.set(key, json.dumps(data), ex=ttl)
                return data
            finally:
                REDIS.delete(key + ':lock')

        # Another worker holds the lock — wait briefly for it to fill the cache.
        for _ in range(_LOCK_TRIES):
            time.sleep(_LOCK_WAIT)
            cached = REDIS.get(key)
            if cached is not None:
                return json.loads(cached)
        return producer()          # lock-holder too slow / died → just fetch ourselves
    except Exception as e:
        # A Redis problem must never break a request — fall back to a direct call.
        print(f'  [cache] Redis error on {key!r}: {e} — bypassing cache')
        return producer()


# ── Plain get/set (companions to get_or_fetch) ────────────────
# For "last-good" fallbacks: a value that should survive even when its volatile
# primary cache entry is cold/missing. `peek` reads without a producer; `put`
# writes directly. Both degrade to a safe no-op when Redis is unavailable (peek
# → None, put → nothing), so they never become load-bearing.
def peek(key):
    """Return the cached value for `key`, or None if absent / Redis is down."""
    if REDIS is None:
        return None
    try:
        cached = REDIS.get(key)
        return json.loads(cached) if cached is not None else None
    except Exception:
        return None


def put(key, value, ttl):
    """Store `value` (JSON-encoded) under `key` for `ttl` seconds. No-op without Redis."""
    if REDIS is None:
        return
    try:
        REDIS.set(key, json.dumps(value), ex=ttl)
    except Exception:
        pass


# ── TTL helper: expire at the end of the US/Eastern day ───────
# Loaded at import but wrapped so a missing IANA tz database can never crash the
# whole app — it just falls back to a fixed offset below. The `tzdata` package
# in requirements.txt makes the accurate DST-aware path available everywhere.
try:
    _EASTERN = ZoneInfo('America/New_York')
except Exception as _e:
    print(f'  [cache] America/New_York tz unavailable ({_e}) — using fixed offset')
    _EASTERN = None


def eastern_today():
    """Today's date in US/Eastern (the market's timezone) as a `date`. Use this
    instead of `datetime.utcnow().date()` for "the most recent trading day": UTC
    rolls to the next day at 8pm Eastern (7pm during DST), so a UTC-based date
    walk shows tomorrow's date for the last few evening hours of every day."""
    if _EASTERN is not None:
        return datetime.now(_EASTERN).date()                 # DST-aware (preferred)
    return (datetime.utcnow() - timedelta(hours=4)).date()   # fallback: approx EDT


def seconds_until_eod_eastern():
    """Seconds from now until the next midnight in US/Eastern (the market's
    timezone). Used as the `ttl` for caches that should reset at the end of each
    Eastern day rather than 24h after first being cached — so every entry written
    during a given Eastern day expires together at that day's boundary. Always
    ≥ 1 so an entry written a hair before midnight still caches briefly."""
    if _EASTERN is not None:
        now = datetime.now(_EASTERN)                       # DST-aware (preferred)
        tomorrow = (now + timedelta(days=1)).date()
        midnight = datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=_EASTERN)
    else:
        now = datetime.utcnow() - timedelta(hours=4)       # fallback: approx EDT (UTC-4)
        tomorrow = (now + timedelta(days=1)).date()
        midnight = datetime(tomorrow.year, tomorrow.month, tomorrow.day)
    return max(1, int((midnight - now).total_seconds()))


# ── Shared FMP rate-limit gate ────────────────────────────────
# A fixed-window-per-minute counter shared across every worker and host, so the
# WHOLE app stays under FMP's per-minute quota (not just one worker). Set below
# the real ceiling to leave headroom for clock skew between workers and bursts.
_MAX_FMP_CALLS_PER_MIN = 2700      # FMP plan allows 3000/min


def fmp_call_allowed():
    """True if we're under the shared per-minute FMP budget. Fails OPEN (returns
    True) when Redis is unavailable — better to risk the quota than to wrongly
    block every data endpoint when the limiter itself is down."""
    if REDIS is None:
        return True
    try:
        bucket = f'fmp:rl:{int(time.time() // 60)}'
        n = REDIS.incr(bucket)
        if n == 1:
            REDIS.expire(bucket, 90)     # outlive the 60s window so it self-cleans
        return n <= _MAX_FMP_CALLS_PER_MIN
    except Exception:
        return True                      # fail open — never block on a limiter error


# ── Generic per-caller rate limiter ───────────────────────────
# Fixed-window counter for the public endpoints, keyed by whatever the caller
# passes (user_id for authenticated routes, client IP for pre-login ones). Same
# shape and same fail-OPEN guarantee as fmp_call_allowed: defense only, never
# load-bearing, no-ops without Redis, never raises.
def rate_limit_ok(name, identifier, limit, window):
    """True if action `name` for `identifier` is still under `limit` within the
    current `window`-second bucket. Increments on every call (including over-
    limit ones — standard fixed-window). Fails OPEN on error / no Redis."""
    if REDIS is None:
        return True
    try:
        bucket = f'rl:{name}:{identifier}:{int(time.time() // window)}'
        n = REDIS.incr(bucket)
        if n == 1:
            REDIS.expire(bucket, window + 30)   # outlive the window so it self-cleans
        return n <= limit
    except Exception:
        return True                              # fail open — never block on a limiter error


# ── Guest-tier per-IP limiter (stricter; Redis REQUIRED) ──────
# The anonymous guest surface (routes.py public_route) is rate-limited per client
# IP, much tighter than the per-user caps. UNLIKE every other limiter here, this
# one FAILS CLOSED when Redis is unavailable (config.GUEST_RATE_FAILCLOSED): an
# open, unauthenticated JSON API with no working limiter is a bot magnet, so we'd
# rather 503 the guest tier than serve it unthrottled. The dev runner forces
# GUEST_RATE_FAILCLOSED off so local guest testing works without Redis.
_GUEST_TICKER_DAILY = 200          # distinct symbols one guest IP may pull per Eastern day


def guest_tier_available():
    """False when the guest tier must be refused wholesale — Redis is down AND
    we're configured to fail closed. Lets routes return a clear 503 ('sign in')
    instead of a misleading 429, before they bother with per-IP counting."""
    return not (REDIS is None and GUEST_RATE_FAILCLOSED)


def guest_rate_limit_ok(name, ip, limit, window):
    """True if guest action `name` from `ip` is under `limit` in the current
    `window`-second bucket. When Redis is down: blocks (False) if fail-closed is
    on, else allows (True). Same fixed-window shape as rate_limit_ok."""
    if REDIS is None:
        return not GUEST_RATE_FAILCLOSED
    try:
        bucket = f'grl:{name}:{ip}:{int(time.time() // window)}'
        n = REDIS.incr(bucket)
        if n == 1:
            REDIS.expire(bucket, window + 30)   # outlive the window so it self-cleans
        return n <= limit
    except Exception:
        return not GUEST_RATE_FAILCLOSED        # honour the fail-closed posture on error too


def guest_ticker_allowed(ip, ticker):
    """Anti-scrape ceiling: track the DISTINCT symbols a guest IP requests per
    Eastern day and block once it exceeds _GUEST_TICKER_DAILY. Repeated views of
    the same ticker are free (a set, not a counter). Fail-closed like
    guest_rate_limit_ok when Redis is down."""
    if REDIS is None:
        return not GUEST_RATE_FAILCLOSED
    try:
        key = f'gtick:{ip}:{eastern_today().isoformat()}'
        REDIS.sadd(key, (ticker or '').upper())
        if REDIS.ttl(key) < 0:
            REDIS.expire(key, 36 * 3600)        # ~1.5 days — safely covers the Eastern day
        return REDIS.scard(key) <= _GUEST_TICKER_DAILY
    except Exception:
        return not GUEST_RATE_FAILCLOSED


# ── Login brute-force throttle ────────────────────────────────
# Counts FAILED login attempts per identifier (email|IP) in a rolling window.
# Defense-in-depth for the auth gate; like fmp_call_allowed it's shared across
# all workers and fails OPEN when Redis is absent (so local dev with no Redis is
# unaffected). Successful logins clear the counter.
_LOGIN_MAX_FAILS = 10        # block after this many fails…
_LOGIN_WINDOW    = 900       # …within 15 minutes


def login_attempt_ok(identifier):
    """False once `identifier` has exceeded the recent failed-login budget."""
    if REDIS is None:
        return True
    try:
        n = REDIS.get(f'login:fail:{identifier}')
        return (int(n) if n else 0) < _LOGIN_MAX_FAILS
    except Exception:
        return True


def record_login_failure(identifier):
    """Increment the failed-login counter for `identifier` (15-min expiry)."""
    if REDIS is None:
        return
    try:
        key = f'login:fail:{identifier}'
        if REDIS.incr(key) == 1:
            REDIS.expire(key, _LOGIN_WINDOW)
    except Exception:
        pass


def clear_login_failures(identifier):
    """Reset the counter after a successful login."""
    if REDIS is None:
        return
    try:
        REDIS.delete(f'login:fail:{identifier}')
    except Exception:
        pass
