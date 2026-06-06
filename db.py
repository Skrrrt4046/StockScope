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

Dependency position: leaf-ish — imports only `config` (for DATABASE_URL and the
admin-seed vars), so it sits beside `cache` between `config` and the feature
modules without forming a cycle.
"""
import json
import secrets
from datetime import datetime

from sqlalchemy import (
    create_engine, MetaData, Table, Column,
    Integer, String, Text, Boolean, DateTime,
    insert, select, update, delete, event,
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
    Column('password_hash', Text, nullable=False),
    Column('is_admin',      Boolean, nullable=False, default=False),
    Column('created_at',    DateTime, nullable=False, default=datetime.utcnow),
)

INVITES = Table(
    'invites', META,
    Column('code',       String(64), primary_key=True),
    Column('created_by', Integer, nullable=True),
    Column('used_by',    Integer, nullable=True),
    Column('used_at',    DateTime, nullable=True),
    Column('created_at', DateTime, nullable=False, default=datetime.utcnow),
)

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
        'id':       row.id,
        'email':    row.email,
        'is_admin': bool(row.is_admin),
    }


# ── Init / bootstrap ──────────────────────────────────────────
def init_db():
    """Create tables if absent and seed the bootstrap admin from
    ADMIN_EMAIL/ADMIN_PASSWORD when that account doesn't exist yet. Idempotent
    and safe to call once per worker process at startup."""
    # Report which backend we're actually on (password masked) so a silent
    # SQLite fallback — vs the intended Postgres — is obvious in the logs.
    print(f'  [db] engine: {ENGINE.url.render_as_string(hide_password=True)}')
    if _IS_SQLITE:
        print('  [db] WARNING: using local SQLite - set DATABASE_URL to Postgres '
              'for production (multi-worker SQLite hits lock errors).')

    META.create_all(ENGINE)

    if config.ADMIN_EMAIL and config.ADMIN_PASSWORD:
        existing = get_user_by_email(config.ADMIN_EMAIL)
        if existing is None:
            try:
                create_user(config.ADMIN_EMAIL, config.ADMIN_PASSWORD, is_admin=True)
                print(f'  [db] seeded bootstrap admin {config.ADMIN_EMAIL}')
            except ValueError:
                pass   # lost a race with another worker — the admin now exists
        else:
            # Keep the bootstrap admin synced to the env vars on every boot:
            # ensure the admin flag is set, AND reset the password whenever it no
            # longer matches ADMIN_PASSWORD. This makes ADMIN_PASSWORD the source
            # of truth — change it on the host, redeploy, and the login password
            # rotates. The verify_user check skips the write when nothing changed,
            # so a normal restart costs no DB write and logs nothing.
            updates = {}
            if not existing['is_admin']:
                updates['is_admin'] = True
            if verify_user(config.ADMIN_EMAIL, config.ADMIN_PASSWORD) is None:
                updates['password_hash'] = generate_password_hash(config.ADMIN_PASSWORD)
            if updates:
                with ENGINE.begin() as conn:
                    conn.execute(update(USERS).where(USERS.c.id == existing['id'])
                                 .values(**updates))
                if 'password_hash' in updates:
                    print('  [db] reset bootstrap admin password from ADMIN_PASSWORD')
    else:
        print('  [db] ADMIN_EMAIL/ADMIN_PASSWORD not set - no bootstrap admin '
              'seeded (invite-only signup will have no one to mint invites).')


# ── Users / auth ──────────────────────────────────────────────
def create_user(email, password, is_admin=False):
    """Create a user with a salted scrypt password hash. Returns the new user
    dict. Raises ValueError('email-taken') if the email already exists."""
    email = _norm_email(email)
    pw_hash = generate_password_hash(password)   # scrypt + per-user salt
    try:
        with ENGINE.begin() as conn:
            res = conn.execute(insert(USERS).values(
                email=email, password_hash=pw_hash,
                is_admin=bool(is_admin), created_at=datetime.utcnow(),
            ))
            new_id = res.inserted_primary_key[0]
        return {'id': new_id, 'email': email, 'is_admin': bool(is_admin)}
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
    """Remove a user row. Used to roll back a just-created account when invite
    redemption loses a race (so we never leave an orphan account behind)."""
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


# ── Invites ───────────────────────────────────────────────────
def create_invite(created_by):
    """Mint a single-use invite code (admin action). Returns the code string."""
    code = secrets.token_urlsafe(12)
    with ENGINE.begin() as conn:
        conn.execute(insert(INVITES).values(
            code=code, created_by=created_by, created_at=datetime.utcnow(),
        ))
    return code


def invite_is_open(code):
    """True if `code` exists and is unused. Read-only pre-check so register can
    reject a bad code BEFORE creating the user (consume_invite does the atomic
    claim afterwards to settle races)."""
    code = (code or '').strip()
    if not code:
        return False
    with ENGINE.connect() as conn:
        row = conn.execute(
            select(INVITES.c.used_by).where(INVITES.c.code == code)
        ).first()
    return row is not None and row.used_by is None


def consume_invite(code, user_id):
    """Atomically mark an unused invite as used by `user_id`. Returns True only
    if it was unused (so a code can't be redeemed twice, even under a race)."""
    code = (code or '').strip()
    if not code:
        return False
    with ENGINE.begin() as conn:
        res = conn.execute(
            update(INVITES)
            .where((INVITES.c.code == code) & (INVITES.c.used_by.is_(None)))
            .values(used_by=user_id, used_at=datetime.utcnow())
        )
    return res.rowcount == 1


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


# Create tables + seed admin as soon as this module is imported, so every
# worker process has a ready database before it serves a request.
init_db()
