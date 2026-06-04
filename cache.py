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

from config import REDIS

# ── Single-flight cache ───────────────────────────────────────
_MISS       = '\x00miss'   # sentinel: cache a known-empty/failed result briefly
_LOCK_TTL   = 35           # lock auto-expires if a worker dies mid-fetch (> slowest call)
_LOCK_WAIT  = 0.1          # seconds between polls while another worker holds the lock
_LOCK_TRIES = 80           # ~8s max wait before giving up and fetching ourselves


def get_or_fetch(key, ttl, producer, *, miss_ttl=600):
    """Return the cached value for `key`; on a miss, call `producer()` exactly
    once ACROSS ALL WORKERS (single-flight) and cache its result for `ttl`
    seconds. A `None` result means the fetch FAILED and is deliberately NOT
    cached, so the next call retries it instead of serving a stale gap. A
    non-None-but-empty result (e.g. `[]`) is a valid "no data here" answer and
    is cached only briefly (`miss_ttl`).

    Degrades to a plain `producer()` call whenever Redis is unavailable, so the
    caller gets correct data either way — just without the cache speed-up."""
    if REDIS is None:
        return producer()

    try:
        cached = REDIS.get(key)
        if cached is not None:
            return None if cached == _MISS else json.loads(cached)

        # Single-flight: the first worker to grab the lock does the real fetch;
        # every other worker waits for it to populate the key instead of firing
        # a duplicate (this is what prevents a "thundering herd" of N workers ×
        # 20 FMP calls when a popular uncached ticker is hit at once).
        if REDIS.set(key + ':lock', '1', nx=True, ex=_LOCK_TTL):
            try:
                data = producer()
                if data is None:
                    # None means the fetch FAILED (e.g. a read timeout that used
                    # up its retries). Do NOT cache failures — otherwise the gap
                    # would be served from cache for the whole miss_ttl window.
                    # Leaving it uncached means the next load retries the quarter.
                    return None
                # A real answer — including a legitimately empty [] — IS cached:
                # truthy data for the full `ttl`, an empty value only briefly.
                REDIS.set(key, json.dumps(data) if data else _MISS,
                          ex=ttl if data else miss_ttl)
                return data
            finally:
                REDIS.delete(key + ':lock')

        # Another worker holds the lock — wait briefly for it to fill the cache.
        for _ in range(_LOCK_TRIES):
            time.sleep(_LOCK_WAIT)
            cached = REDIS.get(key)
            if cached is not None:
                return None if cached == _MISS else json.loads(cached)
        return producer()          # lock-holder too slow / died → just fetch ourselves
    except Exception as e:
        # A Redis problem must never break a request — fall back to a direct call.
        print(f'  [cache] Redis error on {key!r}: {e} — bypassing cache')
        return producer()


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
