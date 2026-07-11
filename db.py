"""
StockScope — persistence layer (SQL database, SQLAlchemy Core).

WHY THIS MODULE EXISTS:
  StockScope is multi-tenant. Every user has an email+password account and
  their own PRIVATE data — analysis history, trades, folders, watchlists,
  setups. None of that can live in a shared file or in per-browser
  localStorage anymore, so it lives here in a SQL database, keyed by user_id.

  This is the ONE place that talks to the database. Routes stay thin and call
  these functions — the same arrangement fmp.py has for the FMP API. If you
  ever swap databases, this is the only file to touch.

ENGINE / PORTABILITY:
  Configured from `config.DATABASE_URL`.
    • Production (Railway): set DATABASE_URL to a Postgres URL.
    • Local dev: DATABASE_URL unset → a SQLite file (config.SQLITE_DEFAULT),
      so a dev box needs no DB server.
  UNLIKE the Redis cache, the database is LOAD-BEARING: there is no graceful
  "no-op" fallback, because accounts and private data can't be faked. SQLite is
  fine for single-process dev, but production MUST use Postgres — gunicorn runs
  several worker processes and concurrent writers would hit SQLite "database is
  locked" errors.

SECURITY:
  Passwords are never stored or logged in plaintext. We store only a salted
  scrypt hash via werkzeug.security (ships with Flask — no extra dependency).

Dependency position: leaf-ish — imports only `config` (for DATABASE_URL), so it
sits beside `cache` between `config` and the feature modules without forming a
cycle.
"""
import hashlib
import json
import secrets
from datetime import datetime, timedelta

from sqlalchemy import (
    create_engine, MetaData, Table, Column,
    Integer, String, Text, Boolean, DateTime,
    insert, select, update, delete, event, inspect, PrimaryKeyConstraint,
)
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash, check_password_hash

import config

# How many analyses to keep per (user, strategy folder). Mirrors the old
# per-folder cap that analysis_history.json enforced.
HISTORY_CAP_PER_FOLDER = 10


# ── Engine ────────────────────────────────────────────────────
def _make_url(raw):
    """Normalise the connection URL. Railway/Heroku hand out `postgres://`,
    but SQLAlchemy + psycopg2 want the `postgresql://` scheme."""
    if raw.startswith('postgres://'):
        return 'postgresql://' + raw[len('postgres://'):]
    return raw


_URL       = _make_url(config.DATABASE_URL)
_IS_SQLITE = _URL.startswith('sqlite')

# check_same_thread=False: gthread gunicorn workers share the engine across
# threads. pool_pre_ping recycles connections Postgres dropped while idle.
_engine_kwargs = {'pool_pre_ping': True, 'future': True}
if _IS_SQLITE:
    _engine_kwargs['connect_args'] = {'check_same_thread': False}

ENGINE = create_engine(_URL, **_engine_kwargs)


if _IS_SQLITE:
    @event.listens_for(ENGINE, 'connect')
    def _sqlite_pragmas(dbapi_conn, _rec):
        # WAL + a busy timeout make the dev SQLite file tolerate the app's
        # parallel page-load fetches without immediate "database is locked".
        cur = dbapi_conn.cursor()
        cur.execute('PRAGMA journal_mode=WAL')
        cur.execute('PRAGMA busy_timeout=5000')
        cur.execute('PRAGMA foreign_keys=ON')
        cur.close()


# ── Schema ────────────────────────────────────────────────────
META = MetaData()

USERS = Table(
    'users', META,
    Column('id',            Integer, primary_key=True),
    Column('email',         String(320), unique=True, nullable=False),
    # NOT NULL even for Google-created accounts: those get a hash of a random
    # throwaway secret (create_google_user), which can never match a typed
    # password — so password login is dead for them unless they mint a real
    # one via the reset flow. Avoids a nullable-column migration + a None
    # guard in verify_user.
    Column('password_hash', Text, nullable=False),
    # Google's stable per-user id ("sub" claim) once the account has signed in
    # with Google; NULL until then. Unique → one account per Google identity.
    Column('google_sub',    String(64), unique=True, index=True, nullable=True),
    # False until the user confirms ownership of their email via the link sent
    # at registration. Password sign-ups start False and CAN'T log in until they
    # confirm; Google sign-ups are created True (Google vouches for the address).
    # Accounts that predate this column are grandfathered to True by the init_db
    # migration, so the login gate never locks out an existing user.
    Column('email_verified', Boolean, nullable=False, default=False),
    # Subscription tier: 'free' (default) or 'pro'. Drives the freemium gates.
    # Promoted via config.PRO_EMAILS on login, or by the Stripe webhook.
    # Existing accounts are defaulted to 'free' by the init_db migration.
    Column('plan',          String(16), nullable=False, default='free'),
    # Stripe Customer id (cus_…) once the user starts a checkout; NULL otherwise.
    # Maps subscription webhooks back to the account. Indexed for that lookup.
    Column('stripe_customer_id', String(64), index=True, nullable=True),
    # True when Pro was granted directly (the free "unlock Pro" path — monetisation
    # is off), as opposed to via Stripe or PRO_EMAILS. This is what makes such a
    # grant STICK: routes._sync_comped_plan would otherwise demote any 'pro' with
    # no stripe_customer_id that isn't in PRO_EMAILS. Default False.
    Column('granted_pro',   Boolean, nullable=False, default=False),
    # Vestigial: there is no admin account or admin-gated route anymore. The
    # column stays (always False) because dropping it would be a destructive
    # cross-dialect migration on the live DB for no user-visible gain; nothing
    # reads it. Kept with default=False so inserts that omit it still satisfy
    # the existing NOT NULL column on databases created before the admin was
    # removed.
    Column('is_admin',      Boolean, nullable=False, default=False),
    Column('created_at',    DateTime, nullable=False, default=datetime.utcnow),
)

# Single-use password-reset tokens. Only a SHA-256 hash of the token is stored
# (same reasoning as password hashes — a DB leak must not yield working reset
# links); the raw token exists only in the emailed URL.
PASSWORD_RESETS = Table(
    'password_resets', META,
    Column('token_hash', String(64), primary_key=True),
    Column('user_id',    Integer, nullable=False, index=True),
    Column('expires_at', DateTime, nullable=False),
    Column('used_at',    DateTime, nullable=True),
    Column('created_at', DateTime, nullable=False, default=datetime.utcnow),
)

# Single-use email-verification tokens — same hashed-token design as the
# password-reset table. Confirms the user owns the address they registered with.
EMAIL_VERIFICATIONS = Table(
    'email_verifications', META,
    Column('token_hash', String(64), primary_key=True),
    Column('user_id',    Integer, nullable=False, index=True),
    Column('expires_at', DateTime, nullable=False),
    Column('used_at',    DateTime, nullable=True),
    Column('created_at', DateTime, nullable=False, default=datetime.utcnow),
)

# Persistent "remember me" login tokens — the server-side, REVOCABLE half of an
# auto-sign-in cookie. The cookie holds only a high-entropy random string; the
# row here stores its SHA-256 hash (same leak-resistance reasoning as the reset
# tokens). Unlike those, a remember token is NOT single-use: it's reused on every
# visit until it expires or is deleted. One row per (user, device/login), so
# deleting all of a user's rows is "sign out everywhere" and deleting one is a
# single-device logout. No rotation — see the long discussion in routes.py.
REMEMBER_TOKENS = Table(
    'remember_tokens', META,
    Column('token_hash', String(64), primary_key=True),
    Column('user_id',    Integer, nullable=False, index=True),
    Column('expires_at', DateTime, nullable=False),
    Column('created_at', DateTime, nullable=False, default=datetime.utcnow),
)

# Per-user lifetime usage counter for metered free-plan features (the AI caps:
# 'analyze', 'strategy_describe', 'find_setups'). Server-only — NOT the
# frontend-writable user_kv — so a free user can't reset their own quota.
FEATURE_USAGE = Table(
    'feature_usage', META,
    Column('user_id',    Integer, nullable=False),
    Column('feature',    String(48), nullable=False),
    Column('count',      Integer, nullable=False, default=0),
    Column('updated_at', DateTime, nullable=False, default=datetime.utcnow),
)
FEATURE_USAGE.append_constraint(PrimaryKeyConstraint('user_id', 'feature'))

# Full analysis snapshots, one row per saved run. Replaces analysis_history.json
# (and resolves its read-modify-write race + cross-user leak): rows are isolated
# per user_id and inserts are atomic, so concurrent users never collide.
ANALYSIS_HISTORY = Table(
    'analysis_history', META,
    Column('id',          Integer, primary_key=True),
    Column('user_id',     Integer, nullable=False, index=True),
    Column('folder_name', String(256), nullable=False, default=''),
    Column('timestamp',   String(40),  nullable=False),   # ISO string; the FE's entry/delete key
    Column('request_id',  String(80),  nullable=True),
    Column('snapshot',    Text, nullable=False),           # full snapshot dict as JSON
    Column('created_at',  DateTime, nullable=False, default=datetime.utcnow),
)

# Per-user key→JSON store backing the frontend `Store` object. A KV table
# (not fixed columns) because the frontend has DYNAMIC per-folder keys
# (ss_strategy_<id>, ss_watchlist_<id>, ss_setups_<id>, ss_last_viewed_<id>).
USER_KV = Table(
    'user_kv', META,
    Column('user_id',    Integer, nullable=False),
    Column('key',        String(128), nullable=False),
    Column('value',      Text, nullable=False),            # JSON-encoded value
    Column('updated_at', DateTime, nullable=False, default=datetime.utcnow),
    # Composite PK: one value per (user, key).
)
# Composite primary key declared after the fact so both columns are PK.
from sqlalchemy import PrimaryKeyConstraint  # noqa: E402  (local to keep schema together)
USER_KV.append_constraint(PrimaryKeyConstraint('user_id', 'key'))


# ── Helpers ───────────────────────────────────────────────────
def _norm_email(email):
    return (email or '').strip().lower()


def _user_row_to_dict(row):
    if row is None:
        return None
    return {
        'id':    row.id,
        'email': row.email,
        'email_verified': bool(row.email_verified),
        'plan':  row.plan or 'free',
        'stripe_customer_id': row.stripe_customer_id,
        'granted_pro': bool(row.granted_pro),
    }


# ── Init / bootstrap ──────────────────────────────────────────
def init_db():
    """Create tables if absent. Idempotent and safe to call once per worker
    process at startup."""
    # Report which backend we're actually on (password masked) so a silent
    # SQLite fallback — vs the intended Postgres — is obvious in the logs.
    print(f'  [db] engine: {ENGINE.url.render_as_string(hide_password=True)}')
    if _IS_SQLITE:
        print('  [db] WARNING: using local SQLite - set DATABASE_URL to Postgres '
              'for production (multi-worker SQLite hits lock errors).')

    META.create_all(ENGINE)

    # Lightweight migration: create_all only adds missing TABLES, so a column
    # added to an existing table is ALTERed in here. Currently just
    # users.google_sub (the Google sign-in link). The index statement matches
    # the one create_all emits for fresh databases, so both paths converge.
    with ENGINE.connect() as conn:
        existing_cols = {c['name'] for c in inspect(conn).get_columns('users')}
    if 'google_sub' not in existing_cols:
        # ADD COLUMN isn't guarded by IF NOT EXISTS (unsupported on SQLite), and
        # gunicorn boots several workers that all run this — so a sibling worker
        # can add the column between our check and our ALTER. Tolerate that one
        # race by re-checking: swallow the error only if the column now exists.
        try:
            with ENGINE.begin() as conn:
                conn.exec_driver_sql('ALTER TABLE users ADD COLUMN google_sub VARCHAR(64)')
            print('  [db] migrated: added users.google_sub')
        except Exception:
            with ENGINE.connect() as conn:
                if 'google_sub' not in {c['name'] for c in inspect(conn).get_columns('users')}:
                    raise
        # CREATE … IF NOT EXISTS is already idempotent, so it's race-safe as-is.
        with ENGINE.begin() as conn:
            conn.exec_driver_sql(
                'CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub '
                'ON users (google_sub)')

    if 'email_verified' not in existing_cols:
        # Same race-safe ALTER as above. The ADD + grandfather UPDATE run in one
        # transaction: every account that predates this column is set verified
        # (so the new login gate can't lock out existing users), while rows
        # inserted AFTER the column exists keep their False (WHERE … IS NULL
        # leaves them untouched).
        try:
            with ENGINE.begin() as conn:
                conn.exec_driver_sql('ALTER TABLE users ADD COLUMN email_verified BOOLEAN')
                conn.exec_driver_sql('UPDATE users SET email_verified = TRUE WHERE email_verified IS NULL')
            print('  [db] migrated: added users.email_verified (existing users grandfathered)')
        except Exception:
            with ENGINE.connect() as conn:
                if 'email_verified' not in {c['name'] for c in inspect(conn).get_columns('users')}:
                    raise

    if 'plan' not in existing_cols:
        # Same race-safe ALTER + backfill. Every pre-existing account becomes
        # 'free'; promote yourself via config.PRO_EMAILS (or Stripe later).
        try:
            with ENGINE.begin() as conn:
                conn.exec_driver_sql('ALTER TABLE users ADD COLUMN plan VARCHAR(16)')
                conn.exec_driver_sql("UPDATE users SET plan = 'free' WHERE plan IS NULL")
            print('  [db] migrated: added users.plan')
        except Exception:
            with ENGINE.connect() as conn:
                if 'plan' not in {c['name'] for c in inspect(conn).get_columns('users')}:
                    raise

    if 'stripe_customer_id' not in existing_cols:
        try:
            with ENGINE.begin() as conn:
                conn.exec_driver_sql('ALTER TABLE users ADD COLUMN stripe_customer_id VARCHAR(64)')
                conn.exec_driver_sql(
                    'CREATE INDEX IF NOT EXISTS ix_users_stripe_customer_id '
                    'ON users (stripe_customer_id)')
            print('  [db] migrated: added users.stripe_customer_id')
        except Exception:
            with ENGINE.connect() as conn:
                if 'stripe_customer_id' not in {c['name'] for c in inspect(conn).get_columns('users')}:
                    raise

    if 'granted_pro' not in existing_cols:
        # Same race-safe ALTER + backfill. Every pre-existing account is FALSE
        # (their 'pro', if any, came from Stripe or PRO_EMAILS, not a free grant).
        try:
            with ENGINE.begin() as conn:
                conn.exec_driver_sql('ALTER TABLE users ADD COLUMN granted_pro BOOLEAN')
                conn.exec_driver_sql('UPDATE users SET granted_pro = FALSE WHERE granted_pro IS NULL')
            print('  [db] migrated: added users.granted_pro')
        except Exception:
            with ENGINE.connect() as conn:
                if 'granted_pro' not in {c['name'] for c in inspect(conn).get_columns('users')}:
                    raise


# ── Users / auth ──────────────────────────────────────────────
def create_user(email, password):
    """Create a user with a salted scrypt password hash. Returns the new user
    dict. Raises ValueError('email-taken') if the email already exists."""
    email = _norm_email(email)
    pw_hash = generate_password_hash(password)   # scrypt + per-user salt
    try:
        with ENGINE.begin() as conn:
            res = conn.execute(insert(USERS).values(
                email=email, password_hash=pw_hash,
                created_at=datetime.utcnow(),
            ))
            new_id = res.inserted_primary_key[0]
        return {'id': new_id, 'email': email}
    except IntegrityError:
        raise ValueError('email-taken')


def get_user_by_email(email):
    with ENGINE.connect() as conn:
        row = conn.execute(select(USERS).where(USERS.c.email == _norm_email(email))).first()
    return _user_row_to_dict(row)


def get_user_by_id(user_id):
    with ENGINE.connect() as conn:
        row = conn.execute(select(USERS).where(USERS.c.id == user_id)).first()
    return _user_row_to_dict(row)


def delete_user(user_id):
    """Remove a user row by id."""
    with ENGINE.begin() as conn:
        conn.execute(delete(USERS).where(USERS.c.id == user_id))


def verify_user(email, password):
    """Return the user dict if email exists AND the password matches its hash,
    else None. The password is only ever compared against the stored hash —
    never stored or logged."""
    with ENGINE.connect() as conn:
        row = conn.execute(select(USERS).where(USERS.c.email == _norm_email(email))).first()
    if row is None:
        return None
    if not check_password_hash(row.password_hash, password or ''):
        return None
    return _user_row_to_dict(row)


# ── Plan / freemium ───────────────────────────────────────────
def set_user_plan(user_id, plan):
    """Set a user's subscription tier ('free' or 'pro'). Called by the
    PRO_EMAILS promotion on login and by the Stripe webhook."""
    with ENGINE.begin() as conn:
        conn.execute(update(USERS).where(USERS.c.id == user_id).values(plan=plan))


def set_granted_pro(user_id, value=True):
    """Flag (or clear) a directly-granted Pro account — the free 'unlock Pro'
    path. Distinct from Stripe/PRO_EMAILS so routes._sync_comped_plan leaves it
    alone (won't demote it back to free)."""
    with ENGINE.begin() as conn:
        conn.execute(update(USERS).where(USERS.c.id == user_id)
                     .values(granted_pro=bool(value)))


def set_stripe_customer_id(user_id, customer_id):
    """Link a Stripe Customer to a user (set when a checkout completes)."""
    with ENGINE.begin() as conn:
        conn.execute(update(USERS).where(USERS.c.id == user_id)
                     .values(stripe_customer_id=customer_id))


def get_user_by_stripe_customer_id(customer_id):
    """Resolve a Stripe Customer id back to its account — how subscription
    webhooks (which carry only the customer, not our user_id) find the user."""
    if not customer_id:
        return None
    with ENGINE.connect() as conn:
        row = conn.execute(select(USERS)
                           .where(USERS.c.stripe_customer_id == customer_id)).first()
    return _user_row_to_dict(row)


def get_feature_usage(user_id, feature):
    """Lifetime use count of a metered feature for a user (0 if never used)."""
    with ENGINE.connect() as conn:
        n = conn.execute(select(FEATURE_USAGE.c.count).where(
            (FEATURE_USAGE.c.user_id == user_id) &
            (FEATURE_USAGE.c.feature == feature))).scalar()
    return int(n or 0)


def get_all_feature_usage(user_id):
    """All metered-feature counts for a user, as {feature: count}."""
    with ENGINE.connect() as conn:
        rows = conn.execute(select(FEATURE_USAGE.c.feature, FEATURE_USAGE.c.count)
                            .where(FEATURE_USAGE.c.user_id == user_id)).all()
    return {r.feature: int(r.count) for r in rows}


def incr_feature_usage(user_id, feature):
    """Increment a user's lifetime use count for a feature by 1. Portable
    update-then-insert (same pattern as set_kv), composite PK guards the race."""
    now = datetime.utcnow()
    with ENGINE.begin() as conn:
        res = conn.execute(
            update(FEATURE_USAGE)
            .where((FEATURE_USAGE.c.user_id == user_id) & (FEATURE_USAGE.c.feature == feature))
            .values(count=FEATURE_USAGE.c.count + 1, updated_at=now))
        if res.rowcount == 0:
            try:
                conn.execute(insert(FEATURE_USAGE).values(
                    user_id=user_id, feature=feature, count=1, updated_at=now))
            except IntegrityError:
                conn.execute(
                    update(FEATURE_USAGE)
                    .where((FEATURE_USAGE.c.user_id == user_id) & (FEATURE_USAGE.c.feature == feature))
                    .values(count=FEATURE_USAGE.c.count + 1, updated_at=now))


# ── Google sign-in ────────────────────────────────────────────
# Account resolution for a Google OIDC identity (routes' /auth/google/callback
# is the only caller, and only with a Google-VERIFIED email). Policy:
#   1. google_sub match            → that account (the normal repeat sign-in).
#   2. else email match            → link the sub to that account (a password
#                                    user's first "Sign in with Google").
#   3. else                        → no account; the route decides whether
#                                    sign-up is allowed (OPEN_SIGNUP).
def get_user_by_google_sub(sub):
    if not sub:
        return None
    with ENGINE.connect() as conn:
        row = conn.execute(select(USERS).where(USERS.c.google_sub == sub)).first()
    return _user_row_to_dict(row)


def find_or_link_google_user(sub, email):
    """Resolve a Google identity to an existing account (steps 1–2 above).
    Returns the user dict, or None when no account exists for either key."""
    user = get_user_by_google_sub(sub)
    if user:
        return user
    email = _norm_email(email)
    with ENGINE.begin() as conn:
        row = conn.execute(select(USERS).where(USERS.c.email == email)).first()
        if row is None:
            return None
        # Google has verified this email, so linking also confirms it — handy
        # if the account was a password sign-up that never confirmed.
        conn.execute(update(USERS).where(USERS.c.id == row.id)
                     .values(google_sub=sub, email_verified=True))
    return _user_row_to_dict(row)


def create_google_user(email, sub):
    """Create an account for a first-time Google sign-in (step 3, only when
    sign-up is open). The password column gets a hash of a random throwaway
    secret — see the USERS schema note — so Google (or a password minted later
    via the reset flow) is the only way in."""
    email = _norm_email(email)
    try:
        with ENGINE.begin() as conn:
            res = conn.execute(insert(USERS).values(
                email=email,
                password_hash=generate_password_hash(secrets.token_urlsafe(32)),
                google_sub=sub, email_verified=True, created_at=datetime.utcnow(),
            ))
            new_id = res.inserted_primary_key[0]
        return {'id': new_id, 'email': email}
    except IntegrityError:
        # Lost a creation race (double-submit) — the account exists now, so
        # resolve it the normal way instead.
        return find_or_link_google_user(sub, email)


# ── Password reset ────────────────────────────────────────────
# Flow: /forgot-password mints a token and emails it; /reset-password redeems
# it. The token is high-entropy (secrets.token_urlsafe(32)), so a fast SHA-256
# is the right hash — scrypt's brute-force resistance only matters for
# low-entropy secrets like passwords.
RESET_TOKEN_TTL_MINUTES = 60


def _hash_reset_token(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def create_password_reset(user_id):
    """Mint a single-use, 1-hour reset token for a user and return the RAW
    token (for the emailed link). Only its hash is stored. Any earlier tokens
    for the same user are dropped — exactly one outstanding link at a time."""
    token = secrets.token_urlsafe(32)
    now = datetime.utcnow()
    with ENGINE.begin() as conn:
        conn.execute(delete(PASSWORD_RESETS)
                     .where(PASSWORD_RESETS.c.user_id == user_id))
        conn.execute(insert(PASSWORD_RESETS).values(
            token_hash=_hash_reset_token(token), user_id=user_id,
            expires_at=now + timedelta(minutes=RESET_TOKEN_TTL_MINUTES),
            created_at=now,
        ))
    return token


def get_reset_user_id(token):
    """The user_id a token belongs to, if it exists, is unused, and is
    unexpired — else None. Read-only pre-check (used by the GET form);
    consume_password_reset does the atomic claim."""
    with ENGINE.connect() as conn:
        row = conn.execute(
            select(PASSWORD_RESETS.c.user_id, PASSWORD_RESETS.c.expires_at,
                   PASSWORD_RESETS.c.used_at)
            .where(PASSWORD_RESETS.c.token_hash == _hash_reset_token(token))
        ).first()
    if row is None or row.used_at is not None or row.expires_at <= datetime.utcnow():
        return None
    return row.user_id


def consume_password_reset(token, new_password):
    """Atomically claim a valid token and set its user's password to
    `new_password`. Returns the user dict on success, None if the token is
    missing/used/expired. The guarded UPDATE settles double-submit races —
    only one claim can see rowcount == 1."""
    th = _hash_reset_token(token)
    now = datetime.utcnow()
    with ENGINE.begin() as conn:
        res = conn.execute(
            update(PASSWORD_RESETS)
            .where((PASSWORD_RESETS.c.token_hash == th) &
                   (PASSWORD_RESETS.c.used_at.is_(None)) &
                   (PASSWORD_RESETS.c.expires_at > now))
            .values(used_at=now)
        )
        if res.rowcount != 1:
            return None
        user_id = conn.execute(
            select(PASSWORD_RESETS.c.user_id)
            .where(PASSWORD_RESETS.c.token_hash == th)
        ).scalar()
        conn.execute(update(USERS).where(USERS.c.id == user_id)
                     .values(password_hash=generate_password_hash(new_password)))
        # Invalidate every persistent login for this user: a reset is exactly
        # when you want any stolen "remember me" cookie to stop working.
        conn.execute(delete(REMEMBER_TOKENS)
                     .where(REMEMBER_TOKENS.c.user_id == user_id))
        row = conn.execute(select(USERS).where(USERS.c.id == user_id)).first()
    return _user_row_to_dict(row)


# ── Email verification ────────────────────────────────────────
# Same hashed single-use token design as password reset. New password sign-ups
# start email_verified=False and must click the emailed link before they can log
# in; consume_email_verification flips the flag.
VERIFICATION_TOKEN_TTL_HOURS = 24


def _hash_verification_token(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def create_email_verification(user_id):
    """Mint a single-use 24-hour verification token and return the RAW token
    (for the emailed link). Only its hash is stored; any earlier token for the
    user is dropped, so a resend invalidates the previous link."""
    token = secrets.token_urlsafe(32)
    now = datetime.utcnow()
    with ENGINE.begin() as conn:
        conn.execute(delete(EMAIL_VERIFICATIONS)
                     .where(EMAIL_VERIFICATIONS.c.user_id == user_id))
        conn.execute(insert(EMAIL_VERIFICATIONS).values(
            token_hash=_hash_verification_token(token), user_id=user_id,
            expires_at=now + timedelta(hours=VERIFICATION_TOKEN_TTL_HOURS),
            created_at=now,
        ))
    return token


def get_verification_user_id(token):
    """The user_id a verification token belongs to if it's valid (exists,
    unused, unexpired), else None. Read-only pre-check for the GET confirm
    page; consume_email_verification does the atomic claim."""
    with ENGINE.connect() as conn:
        row = conn.execute(
            select(EMAIL_VERIFICATIONS.c.user_id, EMAIL_VERIFICATIONS.c.expires_at,
                   EMAIL_VERIFICATIONS.c.used_at)
            .where(EMAIL_VERIFICATIONS.c.token_hash == _hash_verification_token(token))
        ).first()
    if row is None or row.used_at is not None or row.expires_at <= datetime.utcnow():
        return None
    return row.user_id


def consume_email_verification(token):
    """Atomically claim a valid token and mark its user's email verified.
    Returns the user dict on success, None if missing/used/expired."""
    th = _hash_verification_token(token)
    now = datetime.utcnow()
    with ENGINE.begin() as conn:
        res = conn.execute(
            update(EMAIL_VERIFICATIONS)
            .where((EMAIL_VERIFICATIONS.c.token_hash == th) &
                   (EMAIL_VERIFICATIONS.c.used_at.is_(None)) &
                   (EMAIL_VERIFICATIONS.c.expires_at > now))
            .values(used_at=now)
        )
        if res.rowcount != 1:
            return None
        user_id = conn.execute(
            select(EMAIL_VERIFICATIONS.c.user_id)
            .where(EMAIL_VERIFICATIONS.c.token_hash == th)
        ).scalar()
        conn.execute(update(USERS).where(USERS.c.id == user_id)
                     .values(email_verified=True))
        row = conn.execute(select(USERS).where(USERS.c.id == user_id)).first()
    return _user_row_to_dict(row)


# ── Remember-me (persistent login) ────────────────────────────
# Stateful, revocable, non-rotating auto-sign-in. routes.py sets a long-lived
# cookie holding the RAW token and re-establishes the session from it when the
# short-lived session cookie is gone. Because the truth lives here, a token can
# be revoked server-side (one device, all devices, or on a password change).
# 14 days: the token has a FIXED (non-sliding) expiry, so a user is signed out
# ~once every two weeks regardless of activity and must sign in again.
REMEMBER_TOKEN_TTL_DAYS = 14


def _hash_remember_token(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def create_remember_token(user_id):
    """Mint a persistent login token for a user and return the RAW token (for
    the cookie). Only its hash is stored. Adds a NEW row (one per device/login)
    rather than replacing — so other devices stay signed in — and opportunistically
    sweeps this user's expired rows so the table doesn't accumulate dead tokens."""
    token = secrets.token_urlsafe(32)
    now = datetime.utcnow()
    with ENGINE.begin() as conn:
        conn.execute(delete(REMEMBER_TOKENS)
                     .where((REMEMBER_TOKENS.c.user_id == user_id) &
                            (REMEMBER_TOKENS.c.expires_at <= now)))
        conn.execute(insert(REMEMBER_TOKENS).values(
            token_hash=_hash_remember_token(token), user_id=user_id,
            expires_at=now + timedelta(days=REMEMBER_TOKEN_TTL_DAYS),
            created_at=now,
        ))
    return token


def get_remember_user_id(token):
    """The user_id a remember token belongs to if it exists and is unexpired,
    else None. Read-only — the token is reused (not consumed) on each visit."""
    if not token:
        return None
    with ENGINE.connect() as conn:
        row = conn.execute(
            select(REMEMBER_TOKENS.c.user_id, REMEMBER_TOKENS.c.expires_at)
            .where(REMEMBER_TOKENS.c.token_hash == _hash_remember_token(token))
        ).first()
    if row is None or row.expires_at <= datetime.utcnow():
        return None
    return row.user_id


def delete_remember_token(token):
    """Revoke ONE token (single-device logout). Safe if it doesn't exist."""
    if not token:
        return
    with ENGINE.begin() as conn:
        conn.execute(delete(REMEMBER_TOKENS)
                     .where(REMEMBER_TOKENS.c.token_hash == _hash_remember_token(token)))


def delete_user_remember_tokens(user_id):
    """Revoke ALL of a user's tokens — 'sign out everywhere'. Also called on a
    password reset so a stolen long-lived cookie can't outlive the credential."""
    with ENGINE.begin() as conn:
        conn.execute(delete(REMEMBER_TOKENS)
                     .where(REMEMBER_TOKENS.c.user_id == user_id))


# ── Analysis history ──────────────────────────────────────────
def save_snapshot_row(user_id, folder_name, snapshot, request_id=None):
    """Insert one full analysis snapshot for a user, then prune that user's
    (folder) bucket back to HISTORY_CAP_PER_FOLDER most-recent rows."""
    ts = snapshot.get('timestamp') or (datetime.utcnow().isoformat() + 'Z')
    with ENGINE.begin() as conn:
        conn.execute(insert(ANALYSIS_HISTORY).values(
            user_id=user_id, folder_name=folder_name or '', timestamp=ts,
            request_id=request_id, snapshot=json.dumps(snapshot),
            created_at=datetime.utcnow(),
        ))
        # Prune: keep the newest N for this (user, folder).
        keep_ids = conn.execute(
            select(ANALYSIS_HISTORY.c.id)
            .where((ANALYSIS_HISTORY.c.user_id == user_id) &
                   (ANALYSIS_HISTORY.c.folder_name == (folder_name or '')))
            .order_by(ANALYSIS_HISTORY.c.timestamp.desc())
            .limit(HISTORY_CAP_PER_FOLDER)
        ).scalars().all()
        if keep_ids:
            conn.execute(
                delete(ANALYSIS_HISTORY).where(
                    (ANALYSIS_HISTORY.c.user_id == user_id) &
                    (ANALYSIS_HISTORY.c.folder_name == (folder_name or '')) &
                    (ANALYSIS_HISTORY.c.id.notin_(keep_ids))
                )
            )


def list_history(user_id):
    """All saved snapshots for a user, newest first, as full snapshot dicts."""
    with ENGINE.connect() as conn:
        rows = conn.execute(
            select(ANALYSIS_HISTORY.c.snapshot)
            .where(ANALYSIS_HISTORY.c.user_id == user_id)
            .order_by(ANALYSIS_HISTORY.c.timestamp.desc())
        ).scalars().all()
    return [json.loads(s) for s in rows]


def get_history_entry(user_id, timestamp):
    """The full snapshot for one (user, timestamp), or None."""
    with ENGINE.connect() as conn:
        row = conn.execute(
            select(ANALYSIS_HISTORY.c.snapshot).where(
                (ANALYSIS_HISTORY.c.user_id == user_id) &
                (ANALYSIS_HISTORY.c.timestamp == timestamp)
            )
        ).scalar()
    return json.loads(row) if row else None


def delete_history(user_id, timestamp=None, wipe=False):
    """Delete one snapshot (by timestamp) or wipe the user's whole history.
    Returns the number of rows removed."""
    with ENGINE.begin() as conn:
        if wipe:
            res = conn.execute(delete(ANALYSIS_HISTORY)
                               .where(ANALYSIS_HISTORY.c.user_id == user_id))
        else:
            res = conn.execute(delete(ANALYSIS_HISTORY).where(
                (ANALYSIS_HISTORY.c.user_id == user_id) &
                (ANALYSIS_HISTORY.c.timestamp == timestamp)
            ))
    return res.rowcount


def delete_history_by_request(user_id, request_id):
    """Remove any snapshot the client cancelled after the server saved it.
    Returns rows removed."""
    if not request_id:
        return 0
    with ENGINE.begin() as conn:
        res = conn.execute(delete(ANALYSIS_HISTORY).where(
            (ANALYSIS_HISTORY.c.user_id == user_id) &
            (ANALYSIS_HISTORY.c.request_id == request_id)
        ))
    return res.rowcount


# ── Per-user key/value store (backs the frontend Store) ───────
def get_all_kv(user_id):
    """Every (key → JSON-decoded value) for a user. The frontend hydrates its
    in-memory Store from this in one request on page load."""
    with ENGINE.connect() as conn:
        rows = conn.execute(
            select(USER_KV.c.key, USER_KV.c.value)
            .where(USER_KV.c.user_id == user_id)
        ).all()
    out = {}
    for r in rows:
        try:
            out[r.key] = json.loads(r.value)
        except (ValueError, TypeError):
            out[r.key] = r.value
    return out


def set_kv(user_id, key, value):
    """Upsert one key for a user. Portable update-then-insert (no dialect-
    specific ON CONFLICT), with the composite PK guarding against a race."""
    payload = json.dumps(value)
    now = datetime.utcnow()
    with ENGINE.begin() as conn:
        res = conn.execute(
            update(USER_KV)
            .where((USER_KV.c.user_id == user_id) & (USER_KV.c.key == key))
            .values(value=payload, updated_at=now)
        )
        if res.rowcount == 0:
            try:
                conn.execute(insert(USER_KV).values(
                    user_id=user_id, key=key, value=payload, updated_at=now))
            except IntegrityError:
                # Another writer inserted between our update and insert — update wins.
                conn.execute(
                    update(USER_KV)
                    .where((USER_KV.c.user_id == user_id) & (USER_KV.c.key == key))
                    .values(value=payload, updated_at=now)
                )


def delete_kv(user_id, key):
    with ENGINE.begin() as conn:
        conn.execute(delete(USER_KV).where(
            (USER_KV.c.user_id == user_id) & (USER_KV.c.key == key)))


# Create tables as soon as this module is imported, so every worker process
# has a ready database before it serves a request.
init_db()
