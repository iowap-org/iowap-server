"""Database layer — pluggable backend abstraction with SQLite default.

The relay server talks to its database through a :class:`Database` protocol.
The active backend is selected by ``settings.db_type`` and instantiated once
via :func:`create_database`. Business logic calls ``db.get_conn()`` on the
module-level singleton ``db`` (or, for backward compatibility, the
module-level :func:`get_conn` / :func:`init_db` wrappers which delegate to it).

Currently supported backends:

* ``sqlite``  (default, fully implemented — :class:`SqliteDatabase`)
* ``postgres`` (implemented + live-tested — :class:`PostgresDatabase` in
  ``db_postgres.py``, SQLAlchemy Core engine with connection pooling; DSN
  ``postgresql+psycopg://user:pass@host:5432/relay`` via ``settings.pg_dsn``,
  T-110)

T-110: ``SqliteDatabase`` is now backed by a SQLAlchemy Core engine. The
on-disk SQLite database is the same file; SQLAlchemy simply opens it through
its sqlite3 DBAPI driver. A small compatibility shim is installed so the
existing 373 ``row["col"]`` access sites keep working unchanged (SQLAlchemy
2.0 ``Row`` supports ``row._mapping["col"]`` / ``row.col`` / ``row[0]`` but
not ``row["col"]`` directly).
"""

import functools
import json
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timezone
from typing import Any, Optional, Union

import sqlalchemy as sa
from sqlalchemy.engine.row import Row

from relay_server.config import settings

logger = logging.getLogger(__name__)

# A DB connection can be a raw sqlite3.Connection (used by CLI helpers and
# the backcompat test fixture) or a SQLAlchemy Connection (the normal path).
# The schema/migration/seed helpers accept either; _exec() ducks between them.
DBConn = Union["sqlite3.Connection", "sa.engine.Connection"]


# ---------------------------------------------------------------------------
# Row["col"] compatibility shim (T-110)
# ---------------------------------------------------------------------------
#
# SQLAlchemy 2.0 ``Row`` exposes columns via ``row.col``, ``row._mapping[col]``
# and ``row[index]`` but NOT via ``row["col"]`` (string subscript). The legacy
# sqlite3.Row interface does. Hundreds of call sites in the relay use
# ``row["col"]``; rather than rewriting all of them we install a tiny shim
# that forwards string subscripts to ``row._mapping[col]``. Integer
# subscripts keep their tuple semantics. The shim is idempotent and only
# installed once per process.
#
# NOTE (Kimi-Review 2026-08-04): this monkeypatch relies on SQLAlchemy 2.0's
# ``Row.__getitem__`` being a plain Python method descriptor. SQLAlchemy 2.1+
# may switch it to a C-extension slot that is not monkeypatchable. When
# upgrading, verify ``Row["col"]`` still works; if not, migrate the 373+
# ``row["col"]`` call sites to ``row._mapping["col"]`` instead.

_orig_row_getitem = Row.__getitem__


def _compat_row_getitem(self, key):
    if isinstance(key, str):
        return self._mapping[key]
    return _orig_row_getitem(self, key)


if not getattr(Row.__getitem__, "_relay_compat", False):
    Row.__getitem__ = _compat_row_getitem
    _compat_row_getitem._relay_compat = True  # type: ignore[attr-defined]


# sqlite3.Row exposes a ``keys()`` method returning the column names of the
# current row. SQLAlchemy 2.0 ``Row`` does not — callers must use
# ``row._mapping.keys()``. The legacy ``description in row.keys()`` pattern in
# discovery.py relies on this, so we install a small compatibility method.
if "keys" not in Row.__dict__ or not getattr(Row.__dict__.get("keys"), "_relay_compat", False):
    def _compat_row_keys(self):
        return self._mapping.keys()

    Row.keys = _compat_row_keys  # type: ignore[method-assign]
    _compat_row_keys._relay_compat = True  # type: ignore[attr-defined]

# ---------------------------------------------------------------------------
# Secret redaction for audit logs (T-024)
# ---------------------------------------------------------------------------
#
# Audit log ``details`` are free-form strings written by admin endpoints.
# In principle no endpoint should ever put a raw secret there, but as
# defense-in-depth we scan the string for known secret patterns and
# replace them with ``[REDACTED]`` before persisting it. This prevents
# tokens, registration secrets or master seeds from leaking into the
# audit table if a future caller is careless.

_SECRET_PATTERNS = [
    # Runtime / temporary / admin tokens issued by auth.py.
    # Prefixes: rt_, tp_, adm_, bs_ followed by >= 16 urlsafe chars.
    re.compile(r"\b(?:rt|tp|adm|bs)_[A-Za-z0-9_\-]{16,}\b"),
    # Registration secrets: rs_<base64url(32)>.
    re.compile(r"\brs_[A-Za-z0-9_\-]{16,}\b"),
    # Generated secrets from generate_secret(): sec_<base64url(32)>.
    re.compile(r"\bsec_[A-Za-z0-9_\-]{16,}\b"),
    # Bearer Authorization header values.
    re.compile(r"(?i)Bearer\s+[A-Za-z0-9_\-\.=]+"),
    # password=... / secret=... / seed=... key=value pairs.
    re.compile(r"(?i)(password|secret|seed|token)\s*[:=]\s*\S+"),
]

_REDACTED = "[REDACTED]"


def _redact_secrets(value: Optional[str]) -> Optional[str]:
    """Return a copy of ``value`` with known secret patterns redacted.

    Used by :func:`log_audit_event` before the ``details`` field is
    written to the database. Returns ``None`` unchanged.
    """
    if not value:
        return value
    redacted = value
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub(_REDACTED, redacted)
    return redacted


# ---------------------------------------------------------------------------
# Database protocol
# ---------------------------------------------------------------------------


class Database:
    """Pluggable database backend for the relay server.

    Each backend implements this interface. Business logic only ever calls
    :meth:`get_conn` (to obtain a connection) and :meth:`init_db` (to create
    schema + run migrations on startup). :meth:`close` releases resources
    (pools, file handles) on shutdown.
    """

    def get_conn(self) -> Any:
        """Return a usable database connection (sync)."""
        raise NotImplementedError

    def init_db(self) -> None:
        """Create schema, seed defaults, and run migrations. Idempotent."""
        raise NotImplementedError

    def close(self) -> None:
        """Release resources (pools, connections). No-op by default."""
        pass


# ---------------------------------------------------------------------------
# Retry helper for SQLite lock contention
# ---------------------------------------------------------------------------

LOCKED_RETRIES = 5
LOCKED_BASE_DELAY = 0.05  # 50ms initial, ~1.5s total with backoff


def retry_on_locked(func):
    """Decorator: retry a DB write function on ``database is locked``.

    Uses exponential backoff (50ms -> 100ms -> 200ms -> 400ms -> 800ms).
    Raises the original ``sqlite3.OperationalError`` if all retries are
    exhausted.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        last_error = None
        delay = LOCKED_BASE_DELAY
        for attempt in range(LOCKED_RETRIES):
            try:
                return func(*args, **kwargs)
            except (sqlite3.OperationalError, sa.exc.OperationalError) as exc:
                msg = str(exc)
                if "database is locked" not in msg and "locked" not in msg:
                    raise
                last_error = exc
                if attempt < LOCKED_RETRIES - 1:
                    time.sleep(delay)
                    delay *= 2
        raise last_error  # type: ignore[misc]

    return wrapper


# ---------------------------------------------------------------------------
# SQLite backend
# ---------------------------------------------------------------------------


class SqliteDatabase(Database):
    """SQLite backend — the default.

    Backed by a SQLAlchemy Core engine (T-110) pointing at the on-disk
    SQLite file. The engine is built lazily on first use and rebuilt when
    ``settings.db_path`` changes, so tests that reconfigure the path per
    test keep working. Connections are short-lived (callers open and close
    them per operation); WAL mode and foreign keys are enabled on each
    open via the engine's connect event.
    """

    def __init__(self, db_path: Optional[Any] = None):
        # ``db_path`` is accepted for symmetry with the other backends but
        # unused: SqliteDatabase always reads settings.db_path live so the
        # test harness can re-point it per test.
        self._db_path = db_path
        self._engine: Optional[sa.Engine] = None
        self._engine_path: Optional[str] = None

    def _get_engine(self) -> sa.Engine:
        """Return an engine bound to the current ``settings.db_path``.

        The engine is cached by path; when the path changes (e.g. a test
        reconfigures it) a fresh engine is built and the old one disposed.
        """
        path = str(settings.db_path)
        if self._engine is None or self._engine_path != path:
            if self._engine is not None:
                self._engine.dispose()
            settings.db_path.parent.mkdir(parents=True, exist_ok=True)
            engine = sa.create_engine(
                f"sqlite:///{path}",
                connect_args={"check_same_thread": False},
                future=True,
            )

            @sa.event.listens_for(engine, "connect")
            def _set_sqlite_pragma(dbapi_conn, _record):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()

            self._engine = engine
            self._engine_path = path
        return self._engine

    def get_conn(self) -> sa.engine.Connection:
        """Open a fresh SQLAlchemy connection to the SQLite file."""
        return self._get_engine().connect()

    def init_db(self) -> None:
        """Initialize core tables for the relay server."""
        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self.get_conn()
        try:
            _schema(conn)
        finally:
            conn.close()

    def close(self) -> None:
        """Dispose the engine and release any pooled connections."""
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
            self._engine_path = None


def init_db_for_path(db_path: str) -> None:
    """Initialize the database at an explicit path (used by CLI tools).

    Bypasses the active backend singleton and opens SQLite directly at the
    given path. This is a convenience for the ``relay-recovery`` CLI which
    operates on arbitrary database files.
    """
    import pathlib

    path = pathlib.Path(str(db_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        _schema(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Module-level singleton + factory
# ---------------------------------------------------------------------------
#
# ``db`` is the active backend instance shared across the process.
# :func:`create_database` builds it from ``settings.db_type``. The module-level
# :func:`get_conn` and :func:`init_db` delegate to ``db`` so callers that still
# import them directly (and tests) keep working. Tests that reconfigure
# ``settings.db_path`` per-test rely on :class:`SqliteDatabase.get_conn`
# reading settings live.


def create_database() -> Database:
    """Build the active backend from ``settings.db_type``."""
    db_type = settings.db_type
    if db_type == "sqlite":
        return SqliteDatabase()
    if db_type == "postgres":
        from relay_server.core.db_postgres import PostgresDatabase

        return PostgresDatabase(settings.pg_dsn)
    raise ValueError(f"Unknown db_type: {db_type!r}")


# Active backend singleton. Instantiated lazily on first import so that
# ``settings`` (which is built from YAML + env at import time) is ready.
db: Database = create_database()


def get_conn() -> Any:
    """Module-level accessor — delegates to the active backend ``db``.

    Kept for backward compatibility. New code should use ``db.get_conn()``
    directly via ``from relay_server.core.db import db``.
    """
    return db.get_conn()


def init_db() -> None:
    """Module-level accessor — delegates to the active backend ``db``."""
    db.init_db()


def _exec(conn, sql: str, params: Any = ()):
    """Execute a raw SQL string on either a SA Connection or sqlite3.Connection.

    DDL statements (CREATE/ALTER/PRAGMA, no ``?`` placeholders) run through
    ``exec_driver_sql`` on SQLAlchemy connections so they reach the DBAPI
    driver unchanged — this is fine for SQLite and used for the schema.

    Statements **with** ``?`` placeholders (seeds, migration DML) must go
    through :func:`q` so SQLAlchemy rewrites ``?`` to the active dialect's
    placeholder (``$N`` on PostgreSQL). ``exec_driver_sql`` would leak the
    raw ``?`` to Postgres and fail, so we route parameterised SQL through
    ``q()`` regardless of connection type.

    Raw sqlite3 connections expose ``execute(sql, params)`` directly.
    """
    has_params = params not in ((), None)
    if has_params:
        if hasattr(conn, "exec_driver_sql"):
            # SQLAlchemy Connection -> portable q() (rewrites ? to dialect)
            return conn.execute(q(sql, params))
        # Raw sqlite3.Connection -> execute accepts string + ? tuple directly
        return conn.execute(sql, params)
    # DDL / no params -> driver-level exec (avoids SA text() overhead)
    if hasattr(conn, "exec_driver_sql"):
        return conn.exec_driver_sql(sql)
    return conn.execute(sql)


def q(sql: str, params: Any = ()) -> "sa.TextClause":
    """Build a database-independent SQLAlchemy ``text()`` from ``?``-SQL.

    The legacy call sites use SQLite's ``?`` positional placeholders with a
    tuple of parameters: ``conn.execute("SELECT ... WHERE id = ?", (id,))``.
    SQLAlchemy 2.0 ``Connection.execute`` only accepts ``text()`` or Core
    constructs, and the placeholders must be dialect-portable. This helper
    rewrites ``?`` to named bind parameters (``:p0``, ``:p1`` …) and binds
    the tuple values in order. SQLAlchemy then renders the correct
    placeholder for the active dialect — ``?`` on SQLite, ``$N`` on
    PostgreSQL — so the same call site works against every backend.

    Usage::

        # before (SQLite-only):
        conn.execute("SELECT a FROM t WHERE id = ?", (id,))
        # after (portable):
        conn.execute(q("SELECT a FROM t WHERE id = ?", (id,)))

    For statements with no parameters the tuple may be omitted::

        conn.execute(q("SELECT 1"))
    """
    names: list[str] = []
    out: list[str] = []
    i = 0
    for ch in sql:
        if ch == "?":
            name = f"p{i}"
            names.append(name)
            out.append(f":{name}")
            i += 1
        else:
            out.append(ch)
    # T-261 L2: arity mismatch = caller bug. Previously ``zip(names, params)``
    # silently truncated (and ``q(sql-with-?, ())`` bound nothing at all) —
    # the statement executed with a silently wrong or missing bind. Loud now.
    if (params or i) and len(params) != i:
        raise ValueError(
            f"q(): placeholder arity mismatch — {i} '?' in SQL "
            f"but {len(params)} params given: {sql[:120]!r}"
        )
    text = sa.text("".join(out))
    if params:
        mapping = dict(zip(names, params))
        text = text.bindparams(**mapping)
    return text


def _schema(conn: DBConn) -> None:
    """Create core tables only."""

    # --- AUTH ---
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS admin_seeds (
            seed_id TEXT PRIMARY KEY DEFAULT 'master',
            seed_hash TEXT NOT NULL,
            role TEXT DEFAULT 'admin',
            created_at TEXT NOT NULL
        )
    """)
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS node_seeds (
            node_name TEXT PRIMARY KEY,
            seed_hash TEXT NOT NULL,
            role TEXT DEFAULT 'worker',
            created_at TEXT NOT NULL
        )
    """)
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS node_tokens (
            token_id TEXT PRIMARY KEY,
            node_id TEXT NOT NULL,
            node_name TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            token_type TEXT DEFAULT 'runtime',
            pending BOOLEAN DEFAULT 0,
            role TEXT DEFAULT 'worker',
            expires_at TEXT,
            created_at TEXT NOT NULL
        )
    """)

    # --- HUMAN USERS & RBAC ---
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            email TEXT,
            password_hash TEXT NOT NULL,
            is_active BOOLEAN DEFAULT 1,
            force_password_change BOOLEAN DEFAULT 1,
            created_at TEXT NOT NULL,
            created_by TEXT,
            status TEXT DEFAULT 'active'
        )
    """)
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS groups (
            group_id TEXT PRIMARY KEY,
            group_name TEXT UNIQUE NOT NULL,
            description TEXT,
            created_at TEXT NOT NULL
        )
    """)
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS user_groups (
            user_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            PRIMARY KEY (user_id, group_id),
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
            FOREIGN KEY (group_id) REFERENCES groups(group_id) ON DELETE CASCADE
        )
    """)
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS permissions (
            permission_id TEXT PRIMARY KEY,
            permission_name TEXT UNIQUE NOT NULL,
            description TEXT,
            created_at TEXT NOT NULL
        )
    """)
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS group_permissions (
            group_id TEXT NOT NULL,
            permission_id TEXT NOT NULL,
            granted_at TEXT NOT NULL,
            PRIMARY KEY (group_id, permission_id),
            FOREIGN KEY (group_id) REFERENCES groups(group_id) ON DELETE CASCADE,
            FOREIGN KEY (permission_id) REFERENCES permissions(permission_id) ON DELETE CASCADE
        )
    """)

    # --- DISCOVERY ---
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS nodes (
            node_id TEXT PRIMARY KEY,
            node_name TEXT UNIQUE NOT NULL,
            endpoint TEXT,
            capabilities TEXT,
            load REAL DEFAULT 0.0,
            queue_depth INTEGER DEFAULT 0,
            available BOOLEAN DEFAULT 1,
            last_seen TEXT NOT NULL,
            registered_at TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            role TEXT DEFAULT 'worker',
            first_heartbeat_seen BOOLEAN DEFAULT 0,
            registration_secret_hash TEXT,
            registration_secret_expires_at TEXT,
            description TEXT,
            consecutive_high_load INTEGER DEFAULT 0
        )
    """)

    # Normalized capability index (T-026). The legacy ``nodes.capabilities``
    # TEXT column keeps the full JSON payload (type, description, config,
    # input_schema, …) for the discovery API. This table stores only the
    # high-cardinality fields needed for efficient capability matching so
    # the scheduler can claim stages without ``json.loads`` on every node.
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS node_capabilities (
            node_id TEXT NOT NULL,
            capability_name TEXT NOT NULL,
            capability_type TEXT,
            capability_version TEXT DEFAULT '1.0.0',
            description TEXT,
            input_schema TEXT,
            available BOOLEAN DEFAULT 1,
            -- T-241: per-capability federation release flag. Node-declared
            -- intent ("this capability is open to federation"), NOT routing
            -- semantics — no claimable rework. 0 = plain worker capability.
            federation BOOLEAN DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (node_id, capability_name),
            FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        )
    """)
    _exec(conn, 
        "CREATE INDEX IF NOT EXISTS idx_node_capabilities_name "
        "ON node_capabilities(capability_name)"
    )
    _exec(conn, 
        "CREATE INDEX IF NOT EXISTS idx_node_capabilities_name_type "
        "ON node_capabilities(capability_name, capability_type)"
    )

    # T-075: dynamic node routes — API endpoints declared by nodes in their
    # capability YAML and registered via heartbeat.
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS node_routes (
            node_id TEXT NOT NULL,
            path TEXT NOT NULL,
            method TEXT NOT NULL,
            auth TEXT NOT NULL DEFAULT 'session',
            upstream TEXT NOT NULL,
            description TEXT DEFAULT '',
            PRIMARY KEY (node_id, path, method),
            FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        )
    """)

    # T-243: fed exposures — which capability this node's FedNode releases
    # to which target cluster with which limits. NODE-owned declarations
    # (2 fields of the capability description), derived replace-mode from
    # every capabilities heartbeat (forward_slots precedent).
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS fed_exposures (
            node_id TEXT NOT NULL,
            capability_name TEXT NOT NULL,
            fed_target_cluster TEXT NOT NULL,
            limits TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (node_id, capability_name, fed_target_cluster),
            FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        )
    """)
    _exec(conn,
        "CREATE INDEX IF NOT EXISTS idx_fed_exposures_cluster "
        "ON fed_exposures(fed_target_cluster)"
    )

    # T-244 mirror: the external clusters a FedNode is in contact with
    # (cluster id, label, capabilities, pairing status) — NODE-owned,
    # replace-mode per heartbeat. Relay-owned pairing decisions live in
    # fed_pairings so a heartbeat can never wipe them.
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS fed_external_clusters (
            node_id TEXT NOT NULL,
            cluster_id TEXT NOT NULL,
            label TEXT,
            capabilities TEXT,
            pairing_transport TEXT,
            pairing_fingerprint TEXT,
            pairing_route TEXT,
            pairing_state TEXT,
            pairing_requested_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (node_id, cluster_id),
            FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        )
    """)
    _exec(conn,
        "CREATE INDEX IF NOT EXISTS idx_fed_external_clusters_cluster "
        "ON fed_external_clusters(cluster_id)"
    )

    # T-242 (DEC 2026-12-12): relay-owned pairing state — Approve/Deny flips
    # only the admin status; keys stay FedNode-side.
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS fed_pairings (
            cluster_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            transport TEXT,
            state TEXT NOT NULL DEFAULT 'pending',
            route TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (cluster_id, fingerprint)
        )
    """)
    _exec(conn,
        "CREATE INDEX IF NOT EXISTS idx_fed_pairings_cluster "
        "ON fed_pairings(cluster_id)"
    )

    # T-244: this relay's subscriptions to external clusters (consumed by
    # the FedNode via its Rückkanal pull; the server pushes nothing).
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS fed_subscriptions (
            cluster_id TEXT NOT NULL,
            capability TEXT NOT NULL,
            node_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (cluster_id, capability),
            FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
        )
    """)


    # --- PRESENCE ---
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS presence (
            node_id TEXT PRIMARY KEY,
            status TEXT DEFAULT 'online',
            mood TEXT,
            activity_json TEXT,
            progress INTEGER DEFAULT 0,
            eta_seconds INTEGER,
            next_available TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (node_id) REFERENCES nodes(node_id)
        )
    """)

    # --- TASKS ---
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS tasks (
            task_id TEXT PRIMARY KEY,
            task_name TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            priority INTEGER DEFAULT 0,
            owner_node_id TEXT,
            submitted_by TEXT,
            timeout_seconds INTEGER DEFAULT 300,
            idempotency_key TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT,
            FOREIGN KEY (owner_node_id) REFERENCES nodes(node_id)
        )
    """)

    _exec(conn, """
        CREATE TABLE IF NOT EXISTS task_stages (
            stage_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            stage_name TEXT NOT NULL,
            capability TEXT NOT NULL,
            depends_on TEXT,
            status TEXT DEFAULT 'pending',
            sequence INTEGER DEFAULT 0,
            timeout_seconds INTEGER DEFAULT 300,
            payload TEXT,
            result TEXT,
            claimed_by TEXT,
            claimed_at TEXT,
            claim_expires_at TEXT,
            completed_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            retry_count INTEGER DEFAULT 0,
            FOREIGN KEY (task_id) REFERENCES tasks(task_id),
            FOREIGN KEY (claimed_by) REFERENCES nodes(node_id)
        )
    """)

    _exec(conn, """
        CREATE TABLE IF NOT EXISTS artifacts (
            artifact_id TEXT PRIMARY KEY,
            task_id TEXT,
            stage_id TEXT,
            name TEXT NOT NULL,
            mime_type TEXT,
            size_bytes INTEGER,
            checksum TEXT,
            storage_path TEXT NOT NULL,
            created_by TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (created_by) REFERENCES nodes(node_id)
        )
    """)

    # --- TASK NOTES (T-052) ---
    # Nodes can leave free-form text notes on a task while it is being
    # worked on (mini-chat between collaborating nodes). Notes are
    # ordered by created_at; deleting a task cascades to its notes.
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS task_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
        )
    """)
    _exec(conn, 
        "CREATE INDEX IF NOT EXISTS idx_task_notes_task_id ON task_notes(task_id)"
    )

    # --- AUDIT LOGGING ---
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS audit_logs (
            log_id TEXT PRIMARY KEY,
            actor_id TEXT NOT NULL,
            actor_name TEXT,
            action TEXT NOT NULL,
            resource_type TEXT,
            resource_id TEXT,
            details TEXT,
            created_at TEXT NOT NULL
        )
    """)
    _exec(conn, 
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at)"
    )
    _exec(conn, 
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON audit_logs(actor_id)"
    )

    # T-164/T-165: settings_override — DB-persisted overrides for
    # transfer-ladder + artifact-TTL config. The YAML/env values remain
    # the defaults; rows here override them at runtime so the dashboard
    # can edit them without rewriting config.yaml. (key, value) with key
    # in {max_inline_bytes, max_artifact_bytes, artifact_ttl_days}.
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS settings_override (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by TEXT
        )
    """)

    # --- INDEXES ---
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_nodes_status ON nodes(status)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_nodes_capabilities ON nodes(capabilities)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_tasks_priority ON tasks(priority)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_task_stages_task ON task_stages(task_id)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_task_stages_status ON task_stages(status)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_task_stages_capability ON task_stages(capability)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id)")
    _exec(conn, "CREATE INDEX IF NOT EXISTS idx_presence_status ON presence(status)")

    # --- RBAC DEFAULTS ---
    _seed_default_rbac(conn)

    # --- MIGRATIONS ---
    _run_migrations(conn)

    conn.commit()


# ---------------------------------------------------------------------------
# T-187 (F-09 / D-9 / S-05.3): versioned schema migrations
# ---------------------------------------------------------------------------
#
# ``MIGRATIONS`` is the ordered schema history. Each entry is
# ``(version, name, apply_fn)``; ``version`` is a strictly increasing positive
# int, ``apply_fn(conn)`` applies exactly that step. ``schema_version`` records
# one row per applied step, so the stand of any database is readable and the
# history is preserved.
#
# IDEMPOTENZ-PFLICHT: every body must be re-runnable (guarded via
# ``_column_names`` / ``_table_names`` / ``IF NOT EXISTS``). A database without
# a ``schema_version`` row — a fresh one as well as one grown before T-187 —
# replays *all* entries as its baseline and is then stamped with the latest
# version; the bodies no-op wherever the schema is already current. A
# non-idempotent body (DROP, destructive DML) is therefore protected by the
# version check alone, never by the baseline path.


def _m001_users_columns(conn: DBConn) -> None:
    """users: force_password_change, then status (backfilled from is_active)."""
    # Ensure force_password_change column exists in users table.
    cols = _column_names(conn, "users")
    if "force_password_change" not in cols:
        _exec(conn, "ALTER TABLE users ADD COLUMN force_password_change BOOLEAN DEFAULT 1")

    # T-079 / T-085: users.status column. The legacy ``is_active`` boolean
    # is kept for backward compatibility; the new ``status`` text column
    # carries the canonical status ("active" / "inactive") from the central
    # status registry (core/status.py). Existing rows are backfilled from
    # ``is_active`` when that column exists so an active user maps to
    # "active" and a deactivated one to "inactive".
    user_cols = _column_names(conn, "users")
    if "status" not in user_cols:
        _exec(conn, "ALTER TABLE users ADD COLUMN status TEXT DEFAULT 'active'")
        # Backfill from is_active for any pre-existing rows, but only
        # when the legacy column is present (some very old databases
        # predate is_active entirely).
        if "is_active" in user_cols:
            _exec(conn,
                "UPDATE users SET status = CASE WHEN is_active = FALSE THEN 'inactive' "
                "ELSE 'active' END WHERE status IS NULL"
            )


def _m002_nodes_columns(conn: DBConn) -> None:
    """nodes: registration secret hash + expiry, description, high-load counter."""
    # Ensure registration_secret_hash column exists in nodes table.
    cols = _column_names(conn, "nodes")
    if "registration_secret_hash" not in cols:
        _exec(conn, "ALTER TABLE nodes ADD COLUMN registration_secret_hash TEXT")
    if "registration_secret_expires_at" not in cols:
        _exec(conn, "ALTER TABLE nodes ADD COLUMN registration_secret_expires_at TEXT")
    # T-072: ensure nodes has the description column (node-level prose,
    # set per heartbeat by the node itself).
    if "description" not in cols:
        _exec(conn, "ALTER TABLE nodes ADD COLUMN description TEXT")

    # T-081: nodes.consecutive_high_load — counter used by the auto-busy
    # logic in discovery.mark_offline_nodes(). A node whose load stays at
    # or above its load_cap for ``consecutive_high_load`` heartbeats in a
    # row is automatically transitioned to "busy"; the counter resets to
    # 0 whenever the load drops back below the cap.
    node_cols = _column_names(conn, "nodes")
    if "consecutive_high_load" not in node_cols:
        _exec(conn,
            "ALTER TABLE nodes ADD COLUMN consecutive_high_load INTEGER DEFAULT 0"
        )

    # T-210: nodes.load_source — which rung of the node's load chain
    # (cgroup2/cgroup/loadavg) produced the last load value, so the
    # dashboard can distinguish container-scoped CPU measurement from
    # a host-shared loadavg inside LXC.
    if "load_source" not in node_cols:
        _exec(conn,
            "ALTER TABLE nodes ADD COLUMN load_source TEXT"
        )


def _m003_node_tokens_columns(conn: DBConn) -> None:
    """node_tokens: deterministic HMAC lookup hash + index."""
    # Ensure token_lookup_hash column exists in node_tokens table (C-1 fix:
    # deterministic HMAC-SHA256 lookup replaces the O(N) bcrypt scan).
    cols = _column_names(conn, "node_tokens")
    if "token_lookup_hash" not in cols:
        _exec(conn, "ALTER TABLE node_tokens ADD COLUMN token_lookup_hash TEXT")
    _exec(conn,
        "CREATE INDEX IF NOT EXISTS idx_node_tokens_lookup ON node_tokens(token_lookup_hash)"
    )


def _m004_tasks_columns(conn: DBConn) -> None:
    """tasks: idempotency_key + partial unique index."""
    # T-045: idempotency_key on tasks — enables duplicate suppression on retries.
    cols = _column_names(conn, "tasks")
    if "idempotency_key" not in cols:
        _exec(conn, "ALTER TABLE tasks ADD COLUMN idempotency_key TEXT")
    _exec(conn, """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_idempotency
        ON tasks(idempotency_key) WHERE idempotency_key IS NOT NULL
    """)


def _m005_audit_logs_table(conn: DBConn) -> None:
    """audit_logs table + both indexes."""
    # Ensure audit_logs table exists (migration for existing databases).
    table_names = _table_names(conn)
    if "audit_logs" not in table_names:
        _exec(conn, """
            CREATE TABLE audit_logs (
                log_id TEXT PRIMARY KEY,
                actor_id TEXT NOT NULL,
                actor_name TEXT,
                action TEXT NOT NULL,
                resource_type TEXT,
                resource_id TEXT,
                details TEXT,
                created_at TEXT NOT NULL
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at)"
        )
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON audit_logs(actor_id)"
        )


def _m006_task_notes_table(conn: DBConn) -> None:
    """task_notes table + index, then the T-154 ``kind`` column."""
    # T-052: ensure task_notes table exists (migration for existing
    # databases created before this table was added).
    table_names = _table_names(conn)
    if "task_notes" not in table_names:
        _exec(conn, """
            CREATE TABLE task_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_task_notes_task_id ON task_notes(task_id)"
        )

    # T-154: task_notes kind column (longrun/progress/info). Additive;
    # existing notes default to 'info' (no semantic meaning for the relay).
    notes_cols = _column_names(conn, "task_notes")
    if "kind" not in notes_cols:
        _exec(conn,
            "ALTER TABLE task_notes ADD COLUMN kind TEXT DEFAULT 'info'"
        )


def _m007_task_stages_columns(conn: DBConn) -> None:
    """task_stages: long-run lease timestamps + retry counter."""
    # T-154: task_stages last_note_at + longrun_ttl_expires_at for the
    # Long-Run lease. claimed_by stays the owner; these track the note-based
    # heartbeat TTL instead of the static claimed_at+timeout_seconds.
    ts_cols2 = _column_names(conn, "task_stages")
    if "last_note_at" not in ts_cols2:
        _exec(conn,
            "ALTER TABLE task_stages ADD COLUMN last_note_at TEXT"
        )
    if "longrun_ttl_expires_at" not in ts_cols2:
        _exec(conn,
            "ALTER TABLE task_stages ADD COLUMN longrun_ttl_expires_at TEXT"
        )

    # T-060: ensure task_stages has the retry_count column (migration for
    # existing databases). The scheduler increments this counter each
    # time a claim is released back to pending, and fails the stage once
    # it exceeds settings.max_retries.
    ts_cols = _column_names(conn, "task_stages")
    if "retry_count" not in ts_cols:
        _exec(conn,
            "ALTER TABLE task_stages ADD COLUMN retry_count INTEGER DEFAULT 0"
        )


def _m008_node_capabilities_columns(conn: DBConn) -> None:
    """node_capabilities: description, input_schema, upload_modes."""
    # T-053: ensure node_capabilities has the description and input_schema
    # columns (migration for existing databases).
    if "node_capabilities" in _table_names(conn):
        nc_cols = _column_names(conn, "node_capabilities")
        if "description" not in nc_cols:
            _exec(conn,
                "ALTER TABLE node_capabilities ADD COLUMN description TEXT"
            )
        if "input_schema" not in nc_cols:
            _exec(conn,
                "ALTER TABLE node_capabilities ADD COLUMN input_schema TEXT"
            )
        # T-164: upload_modes — JSON array of the supported transfer modes
        # (inline / artifact / bridge). Nullable; the default when reading is
        # the full ladder [inline, artifact, bridge].
        if "upload_modes" not in nc_cols:
            _exec(conn,
                "ALTER TABLE node_capabilities ADD COLUMN upload_modes TEXT"
            )


def _m009_node_routes_columns(conn: DBConn) -> None:
    """node_routes: temp-bridge TTL + channel id, plus the channel index."""
    # T-123: ensure node_routes has the expires_at + channel_id columns
    # (migration for existing databases). Both are nullable so existing
    # permanent heartbeat routes (expires_at IS NULL) keep working
    # unchanged. New temp bridge routes register with a TTL via T-124.
    if "node_routes" in _table_names(conn):
        nr_cols = _column_names(conn, "node_routes")
        if "expires_at" not in nr_cols:
            _exec(conn,
                "ALTER TABLE node_routes ADD COLUMN expires_at TEXT"
            )
        if "channel_id" not in nr_cols:
            _exec(conn,
                "ALTER TABLE node_routes ADD COLUMN channel_id TEXT"
            )
        # Index the channel_id for the temp-route lookup path so a node
        # can resolve a route by channel without a full scan.
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_node_routes_channel "
            "ON node_routes(channel_id) WHERE channel_id IS NOT NULL"
        )


def _m010_nodes_load_source(conn: DBConn) -> None:
    """nodes: load_source (T-210) — which chain rung produced the load value."""
    # T-261 L7: migration 2 carries the same idempotent ensure-column pattern
    # for the nodes table (registration secret/description/high-load counter),
    # so 2 and 10 look like a "duplicate" when read together. This
    # duplication is HISTORICAL and intentional: entries in MIGRATIONS are an
    # append-only ledger — apply_migrations replays every body (idempotent by
    # the _column_names guard) on a database without a ledger row, so
    # collapsing 10 into 2 would rewrite applied history for no reader
    # benefit. Do NOT collapse or reorder; new columns go into NEW entries.
    if "nodes" in _table_names(conn):
        n_cols = _column_names(conn, "nodes")
        if "load_source" not in n_cols:
            _exec(conn,
                "ALTER TABLE nodes ADD COLUMN load_source TEXT"
            )


def _m011_node_capabilities_result_paths(conn: DBConn) -> None:
    """node_capabilities: result_path_hints (T-004 iowap-flow)."""
    # JSON array of dot paths into the task result, e.g. ["result.answer"].
    # Consumers (the flow.run planner) use the hints for template paths;
    # everyone else treats the field transparently. Nullable.
    if "node_capabilities" in _table_names(conn):
        nc_cols = _column_names(conn, "node_capabilities")
        if "result_path_hints" not in nc_cols:
            _exec(conn,
                "ALTER TABLE node_capabilities ADD COLUMN result_path_hints TEXT"
            )


def _m012_tasks_submitted_by(conn: DBConn) -> None:
    """tasks: submitted_by (T-227 sender view)."""
    # Server-derived at submit time (auth context), never client-suppliable.
    # NULL for legacy tasks — they keep owner-only visibility semantics.
    cols = _column_names(conn, "tasks")
    if "submitted_by" not in cols:
        _exec(conn, "ALTER TABLE tasks ADD COLUMN submitted_by TEXT")


def _m013_forward_mappings_table(conn: DBConn) -> None:
    """forward_mappings (T-Forward): (node_id, slot) → target_capability."""
    # Per-node slot identity via UNIQUE; FK to nodes is enforced, the
    # admin node-delete path cleans the rows up manually (no CASCADE).
    if "forward_mappings" not in _table_names(conn):
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS forward_mappings (
                mapping_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL REFERENCES nodes(node_id),
                slot TEXT NOT NULL,
                target_capability TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(node_id, slot)
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_forward_mappings_node "
            "ON forward_mappings(node_id)"
        )


def _m014_task_stages_forward_slot(conn: DBConn) -> None:
    """task_stages: forward_slot provenance for redirected stages (T-Forward)."""
    cols = _column_names(conn, "task_stages")
    if "forward_slot" not in cols:
        _exec(conn, "ALTER TABLE task_stages ADD COLUMN forward_slot TEXT")


def _m015_forward_slots_table(conn: DBConn) -> None:
    """forward_slots (T-Forward-2): node-declared slot metadata (label/desc).

    Rows come from the node's ``node.yaml`` heartbeat, NOT from admin
    config: the node owns which slots it needs and what they mean.
    Admin config (target capability) stays in ``forward_mappings``.
    """
    if "forward_slots" not in _table_names(conn):
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS forward_slots (
                node_id TEXT NOT NULL REFERENCES nodes(node_id),
                slot TEXT NOT NULL,
                label TEXT,
                description TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (node_id, slot)
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_forward_slots_node "
            "ON forward_slots(node_id)"
        )


def _m016_forward_slot_types(conn: DBConn) -> None:
    """forward_slots (T-245): typed slots — slot_type/value/ref_slot/ref_field/input_schema.

    All columns nullable: pre-existing rows keep working as ``type: forward``
    (the code reads NULL as DEFAULT_SLOT_TYPE). No backfill needed — a
    destructive UPDATE would rewrite node-owned history for no gain.
    """
    cols = _column_names(conn, "forward_slots")
    if "slot_type" not in cols:
        _exec(conn, "ALTER TABLE forward_slots ADD COLUMN slot_type TEXT")
    if "value" not in cols:
        _exec(conn, "ALTER TABLE forward_slots ADD COLUMN value TEXT")
    if "ref_slot" not in cols:
        _exec(conn, "ALTER TABLE forward_slots ADD COLUMN ref_slot TEXT")
    if "ref_field" not in cols:
        _exec(conn, "ALTER TABLE forward_slots ADD COLUMN ref_field TEXT")
    if "input_schema" not in cols:
        _exec(conn, "ALTER TABLE forward_slots ADD COLUMN input_schema TEXT")


def _m017_forward_mapping_pins(conn: DBConn) -> None:
    """forward_mappings/task_stages (T-246): optional execution-address pins.

    ``target_node_id`` pins a mapping (the admin's "this exact node" address)
    resp. a submitted stage (the submit-time copy of the mapping pin) to one
    concrete node; NULL = no pin = legacy "any capable provider" (no backfill:
    existing mappings/stages stay unpinned by definition). Both columns are
    nullable FKs to nodes, declared like ``task_stages.claimed_by``
    (core/tables.py, `task_stages`); the idempotent ``_column_names`` guard follows
    the migration-16 pattern (`_m016_forward_slot_types`). In-place inline FK on the
    ALTER is valid on both dialects; ``nodes`` deletes are FK-enforced
    (the ``nodes`` foreign keys in ``core/db.py``).
    """
    cols = _column_names(conn, "forward_mappings")
    if "target_node_id" not in cols:
        _exec(
            conn,
            "ALTER TABLE forward_mappings ADD COLUMN target_node_id"
            " TEXT REFERENCES nodes(node_id)",
        )
    cols = _column_names(conn, "task_stages")
    if "target_node_id" not in cols:
        _exec(
            conn,
            "ALTER TABLE task_stages ADD COLUMN target_node_id"
            " TEXT REFERENCES nodes(node_id)",
        )


def _m018_forward_binding(conn: DBConn) -> None:
    """forward_mappings (T-247): optional payload binding as a JSON TEXT column.

    ``binding`` stores the Ronny form ``{"rules": [{"sources": [str, …],
    "target": str}, …], "separator": "…"}`` as a ``json.dumps`` string;
    NULL = no binding = legacy passthrough 1:1 (no backfill: the 6 live
    mappings stay binding-NULL by definition, plan risk row 5). NOT a
    foreign key — it carries field NAMES, not references to any row; no
    index (lookups are the row's own UNIQUE(node_id, slot) reads; no
    query filters by binding content). The idempotent
    ``_column_names`` guard follows the migration-17 pattern
    (`_m017_forward_mapping_pins`). ``_schema()`` stays untouched — fresh DBs get
    the column via the baseline migration replay (in ``_schema()``).
    Contracts: design.md §2.
    """
    cols = _column_names(conn, "forward_mappings")
    if "binding" not in cols:
        _exec(conn, "ALTER TABLE forward_mappings ADD COLUMN binding TEXT")


def _m019_nodes_bridge_outcomes(conn: DBConn) -> None:
    """nodes (T-274 P4/P6): bridge_outcomes — wrapper outcome counters.

    Heartbeat-mitgetragene aggregated bridge outcome counters (delivered /
    dropped / failed, pending count + oldest pending age) per bridge, stored
    as ``json.dumps`` TEXT; NULL = keine Outcomes gemeldet (Legacy-Nodes).
    K3: nur COUNTERS — die Rohdaten (Ledger) bleiben am Node und werden per
    correlation_id gepullt. Kein Backfill: existierende Rows sind
    outcomes-frei per Definition.
    """
    cols = _column_names(conn, "nodes")
    if "bridge_outcomes" not in cols:
        _exec(conn, "ALTER TABLE nodes ADD COLUMN bridge_outcomes TEXT")


def _m020_tasks_board_task_id(conn: DBConn) -> None:
    """tasks (T-274 P8): board_task_id — Board-Link via task metadata.

    Optionaler project-board Row-Bezug, den der Submitter als
    ``metadata.board_task_id`` beim Submit mitliefert; NULL = kein Link
    (löst die Name-Präfix-Konvention ab). Kein FK — der Board-Kontext
    lebt in einem anderen System, kein referenzieller Anspruch.
    """
    cols = _column_names(conn, "tasks")
    if "board_task_id" not in cols:
        _exec(conn, "ALTER TABLE tasks ADD COLUMN board_task_id TEXT")


def _m021_node_capabilities_schema_hash(conn: DBConn) -> None:
    """node_capabilities (T-274 P7): schema_hash — Freshness-Signal.

    Das Submit-Warn-Gate validiert nur gegen ein Schema, dessen
    ``schema_hash`` vom letzten Heartbeat mitgeliefert wurde. Schema ohne
    Hash = keine vouchbare Basis -> ``unvalidated`` statt warn-falsch.
    Nullable; Legacy-Rows (Schema ohne Hash) lesen als no_schema_basis.
    """
    if "node_capabilities" in _table_names(conn):
        cols = _column_names(conn, "node_capabilities")
        if "schema_hash" not in cols:
            _exec(conn, "ALTER TABLE node_capabilities ADD COLUMN schema_hash TEXT")


def _m022_task_stages_schema_violation(conn: DBConn) -> None:
    """task_stages (T-274 P7): schema_violation — Warn-Pfad persistiert.

    Das Submit prüft den Stage-Payload gegen die input_schema-Basis des
    Ziel-Capabilitys; Violation/keine Basis wird als Warn-Dict
    (state: schema_violation | unvalidated) je Stage als JSON TEXT
    gespeichert und in der TaskView/API gelesen. NULL = validated
    (Abwesenheit = validiert). KEIN 422 — der Warn-Pfad failt nie.
    """
    cols = _column_names(conn, "task_stages")
    if "schema_violation" not in cols:
        _exec(conn, "ALTER TABLE task_stages ADD COLUMN schema_violation TEXT")


def _m024_node_capabilities_federation(conn: DBConn) -> None:
    """node_capabilities (T-241): ``federation`` — per-capability Fed flag.

    The node marks a capability with ``federation: true`` in node.yaml; the
    flag rides the heartbeat ``capabilities[]`` dicts (unknown keys survive in
    the ``nodes.capabilities`` JSON blob) and is normalized here so the
    dashboard Federation view can distinguish Fed-releasable capabilities from
    plain worker ones. DEFAULT 0 = legacy/absent key resolves to False.
    """
    if "node_capabilities" in _table_names(conn):
        cols = _column_names(conn, "node_capabilities")
        if "federation" not in cols:
            _exec(conn,
                "ALTER TABLE node_capabilities ADD COLUMN federation BOOLEAN DEFAULT 0"
            )


def _m025_fed_exposures_table(conn: DBConn) -> None:
    """fed_exposures (T-243): which capability is released to which cluster.

    Rows are NODE-OWNED declarations derived from the heartbeat capability
    dicts' ``fed_limits`` / ``fed_target_cluster`` fields (2 fields of the
    capability description, per Ronny's changed data model — no separate
    fed_grants model). replace-mode on every capabilities heartbeat,
    forward_slots precedent: two-phase in-memory validation, then
    DELETE(node_id) + INSERT. ``limits`` is a json.dumps TEXT (NULL = no
    limits declared). FK to nodes ON DELETE CASCADE (T-249 delete hygiene).
    """
    if "fed_exposures" not in _table_names(conn):
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS fed_exposures (
                node_id TEXT NOT NULL,
                capability_name TEXT NOT NULL,
                fed_target_cluster TEXT NOT NULL,
                limits TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (node_id, capability_name, fed_target_cluster),
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_fed_exposures_cluster "
            "ON fed_exposures(fed_target_cluster)"
        )


def _m026_fed_external_clusters_table(conn: DBConn) -> None:
    """fed_external_clusters (T-244): the external-cluster MIRROR.

    The FedNode heartbeats ``fed_external[]`` (cluster id, label,
    capabilities, pairing status) — replace-mode per node on every heartbeat.
    NODE-owned: the relay never edits these rows; pairing lifecycle DECISIONS
    live in fed_pairings (relay-owned, _m027). ``capabilities`` is a
    json.dumps TEXT kept verbatim (the W3 mirror contract: no key material,
    only the shape the node declared).
    """
    if "fed_external_clusters" not in _table_names(conn):
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS fed_external_clusters (
                node_id TEXT NOT NULL,
                cluster_id TEXT NOT NULL,
                label TEXT,
                capabilities TEXT,
                pairing_transport TEXT,
                pairing_fingerprint TEXT,
                pairing_route TEXT,
                pairing_state TEXT,
                pairing_requested_at TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (node_id, cluster_id),
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_fed_external_clusters_cluster "
            "ON fed_external_clusters(cluster_id)"
        )


def _m027_fed_pairings_table(conn: DBConn) -> None:
    """fed_pairings (T-242, DEC 2026-12-12): the relay-owned pairing state.

    The server flips only the ADMIN status (Approve/Deny in the dashboard);
    keys stay FedNode-side. Identity = cluster_id + fingerprint; a SECOND
    transport with the same pair is an attach-approve (state ``attached``,
    no second budget); a foreign fingerprint at the same cluster_id is a
    separate row the dashboard shows side-by-side (spoof-alarm comparison
    view). ``route`` is the channel declared at decision time so route chips
    keep pointing at the channel even if the mirror later reshapes.
    ``fingerprint`` is normalized to '' when the mirror carried none.
    """
    if "fed_pairings" not in _table_names(conn):
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS fed_pairings (
                cluster_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                transport TEXT,
                state TEXT NOT NULL DEFAULT 'pending',
                route TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (cluster_id, fingerprint)
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_fed_pairings_cluster "
            "ON fed_pairings(cluster_id)"
        )


def _m028_fed_subscriptions_table(conn: DBConn) -> None:
    """fed_subscriptions (T-244): who (this relay) subscribes to what.

    This relay's subscriptions to EXTERNAL clusters — the FedNode consumes
    them via its Rückkanal (the pull route declared in node_routes; the
    server pushes nothing). ``node_id`` is the FedNode the cluster is
    reachable through, from the mirror row the subscription was built on —
    with it the pull answers exactly the reach set of the asking node.
    """
    if "fed_subscriptions" not in _table_names(conn):
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS fed_subscriptions (
                cluster_id TEXT NOT NULL,
                capability TEXT NOT NULL,
                node_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (cluster_id, capability),
                FOREIGN KEY (node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
            )
        """)


def _m023_artifact_links_table(conn: DBConn) -> None:
    """artifact_links (T-033): signed short-lived artifact download links.

    A row is created by POST /storage/files/{id}/link and consumed by
    GET /storage/files/{id}/dl/{token}. ``token_hash`` is the SHA-256 hex
    of the URL token — the plain token is NEVER persisted (same rule as
    the API keys). No hard FK to artifacts: the artifacts table is a
    transient transfer buffer whose rows are purged by TTL while link
    rows stay behind until their own purge for audit.
    """
    if "artifact_links" not in _table_names(conn):
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS artifact_links (
                link_id TEXT PRIMARY KEY,
                artifact_id TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_by TEXT,
                max_downloads INTEGER NOT NULL DEFAULT 1,
                downloads INTEGER NOT NULL DEFAULT 0,
                expires_at REAL NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        _exec(conn,
            "CREATE INDEX IF NOT EXISTS idx_artifact_links_artifact "
            "ON artifact_links(artifact_id)"
        )


MIGRATIONS: list[tuple[int, str, Callable[[DBConn], None]]] = [
    (1, "users_columns", _m001_users_columns),
    (2, "nodes_columns", _m002_nodes_columns),
    (3, "node_tokens_columns", _m003_node_tokens_columns),
    (4, "tasks_columns", _m004_tasks_columns),
    (5, "audit_logs_table", _m005_audit_logs_table),
    (6, "task_notes_table", _m006_task_notes_table),
    (7, "task_stages_columns", _m007_task_stages_columns),
    (8, "node_capabilities_columns", _m008_node_capabilities_columns),
    (9, "node_routes_columns", _m009_node_routes_columns),
    (10, "nodes_load_source", _m010_nodes_load_source),
    (11, "node_capabilities_result_paths", _m011_node_capabilities_result_paths),
    (12, "tasks_submitted_by", _m012_tasks_submitted_by),
    (13, "forward_mappings_table", _m013_forward_mappings_table),
    (14, "task_stages_forward_slot", _m014_task_stages_forward_slot),
    (15, "forward_slots_table", _m015_forward_slots_table),
    (16, "forward_slot_types", _m016_forward_slot_types),
    (17, "forward_mapping_pins", _m017_forward_mapping_pins),
    (18, "forward_binding", _m018_forward_binding),
    (19, "nodes_bridge_outcomes", _m019_nodes_bridge_outcomes),
    (20, "tasks_board_task_id", _m020_tasks_board_task_id),
    (21, "node_capabilities_schema_hash", _m021_node_capabilities_schema_hash),
    (22, "task_stages_schema_violation", _m022_task_stages_schema_violation),
    (23, "artifact_links_table", _m023_artifact_links_table),
    (24, "node_capabilities_federation", _m024_node_capabilities_federation),
    (25, "fed_exposures_table", _m025_fed_exposures_table),
    (26, "fed_external_clusters_table", _m026_fed_external_clusters_table),
    (27, "fed_pairings_table", _m027_fed_pairings_table),
    (28, "fed_subscriptions_table", _m028_fed_subscriptions_table),
]


def _ensure_schema_version_table(conn: DBConn) -> None:
    """Create the migration ledger (no-op when it already exists)."""
    _exec(conn, """
        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
    """)


def _current_schema_version(conn: DBConn) -> int:
    """Highest applied migration version — 0 for a database without a ledger row."""
    row = _exec(conn, "SELECT MAX(version) FROM schema_version").fetchone()
    if row is None or row[0] is None:
        return 0
    return int(row[0])


def _record_migration(conn: DBConn, version: int, name: str) -> None:
    """Append one ledger row for an applied migration."""
    _exec(conn,
        "INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)",
        (version, name, datetime.now(UTC).isoformat()),
    )


def apply_migrations(conn: DBConn) -> int:
    """Apply every pending migration in order and return the resulting version.

    A database without a ledger row replays *all* entries (baseline path): the
    bodies are idempotent, so a database that is already current no-ops through
    and is merely stamped. A database whose recorded version is *ahead* of this
    code is left untouched — an older server must not "upgrade" a newer schema.
    """
    _ensure_schema_version_table(conn)
    current = _current_schema_version(conn)
    latest = MIGRATIONS[-1][0] if MIGRATIONS else 0
    if current > latest:
        logger.warning(
            "Schema version %s is ahead of this build (%s) — no migrations applied",
            current,
            latest,
        )
        return current
    for version, name, migrate in MIGRATIONS:
        if version > current:
            migrate(conn)
            _record_migration(conn, version, name)
    return _current_schema_version(conn)


def _run_migrations(conn: DBConn) -> None:
    """Bring the schema to the latest version, then reconcile legacy rows.

    T-187: the introspection cascade that used to live here is now the
    numbered ``MIGRATIONS`` history above; the baseline path replays it on a
    database without a ledger row, so both a fresh and a grown database end up
    stamped at the latest version.
    """
    apply_migrations(conn)

    # T-026: backfill node_capabilities from the legacy JSON column for
    # existing databases. Runs once when the table is empty but nodes exist.
    # Not a numbered migration: it reconciles rows rather than schema and is
    # idempotent, so it keeps running on every boot.
    _migrate_node_capabilities(conn)


def _column_names(conn, table: str) -> list[str]:
    """Return the column names of ``table`` in declaration order.

    Uses ``PRAGMA table_info`` on SQLite (where it is the canonical
    introspection) and ``information_schema.columns`` on other backends.
    Handles raw ``sqlite3.Connection`` (used by the backcompat test fixture
    and CLI helpers) as well as SQLAlchemy ``Connection`` objects.
    """
    if _is_sqlite(conn):
        # Raw sqlite3.Connection has .execute(sql, params); SA Connection has
        # .exec_driver_sql(sql, params). Both accept the plain PRAGMA string.
        rows = _exec(conn, f"PRAGMA table_info({table})").fetchall()
        return [r[1] for r in rows]
    # Portable path: information_schema.columns (PostgreSQL, others).
    # Use sa.text() (not exec_driver_sql) so the :t bind param is rendered
    # in the active dialect ($1 on Postgres); exec_driver_sql would leak :t.
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = :t ORDER BY ordinal_position"
        ),
        {"t": table},
    ).fetchall()
    return [r[0] for r in rows]


def _table_names(conn) -> list[str]:
    """Return the names of all tables in the current database.

    Uses ``sqlite_master`` on SQLite and ``information_schema.tables`` on
    other backends.
    """
    if _is_sqlite(conn):
        rows = _exec(conn, "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return [r[0] for r in rows]
    rows = conn.exec_driver_sql(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    ).fetchall()
    return [r[0] for r in rows]


def _is_sqlite(conn) -> bool:
    """Heuristically detect a SQLite connection (SA or raw sqlite3)."""
    dialect = getattr(conn, "dialect", None)
    if dialect is not None:
        return dialect.name == "sqlite"
    # Raw sqlite3.Connection — check the module / type.
    mod = type(conn).__module__
    return "sqlite3" in mod or isinstance(conn, sqlite3.Connection)


def _migrate_node_capabilities(conn: DBConn) -> None:
    """Populate ``node_capabilities`` from ``nodes.capabilities`` JSON.

    Idempotent: only inserts rows that do not already exist. Safe to run
    on every startup.
    """
    import json

    # Skip if the table doesn't exist yet (shouldn't happen because
    # _schema() creates it, but guard anyway).
    table_names = _table_names(conn)
    if "node_capabilities" not in table_names:
        return

    rows = _exec(conn, "SELECT node_id, capabilities FROM nodes").fetchall()
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        node_id = row["node_id"]
        try:
            caps = json.loads(row["capabilities"]) if row["capabilities"] else []
        except Exception:
            caps = []
        for cap in caps:
            if not isinstance(cap, dict):
                # Capability given as a plain string -> use it as the name.
                name = str(cap)
                cap_type = None
                version = "1.0.0"
                available = True
                description = None
                input_schema = None
                upload_modes = None
                result_path_hints = None
                schema_hash = None
                federation = False
            else:
                name = cap.get("name")
                if not name:
                    continue
                cap_type = cap.get("type")
                version = cap.get("version", "1.0.0")
                # T-066 semantics (must match sync_node_capabilities): only
                # an explicit False is unavailable — available=None stays
                # true so a startup resync does not flip nullable capabilities.
                # Bind a real bool so PostgreSQL infers ::BOOLEAN.
                available = cap.get("available") is not False
                description = cap.get("description")
                schema = cap.get("input_schema")
                input_schema = json.dumps(schema) if schema is not None else None
                modes = cap.get("upload_modes")
                upload_modes = json.dumps(modes) if modes is not None else None
                # T-004 (iowap-flow): result_path_hints — JSON array of
                # dot paths into the task result (e.g. ["result.answer"]).
                hints = cap.get("result_path_hints")
                result_path_hints = json.dumps(hints) if hints is not None else None
                # T-274 P7: schema_hash rides the JSON → index reconcile the
                # same way, so a legacy resync does not blank the freshness
                # signal for capabilities whose heartbeat carried it.
                schema_hash = cap.get("schema_hash")
                # T-241: the federation flag rides the JSON blob the same way
                # (unknown keys are preserved in nodes.capabilities).
                federation = bool(cap.get("federation"))
            _exec(conn, 
                """
                INSERT INTO node_capabilities
                (node_id, capability_name, capability_type, capability_version,
                 description, input_schema, upload_modes, result_path_hints,
                 schema_hash, available, federation, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id, capability_name) DO UPDATE SET
                    capability_type = excluded.capability_type,
                    capability_version = excluded.capability_version,
                    description = excluded.description,
                    input_schema = excluded.input_schema,
                    upload_modes = excluded.upload_modes,
                    result_path_hints = excluded.result_path_hints,
                    schema_hash = excluded.schema_hash,
                    available = excluded.available,
                    federation = excluded.federation,
                    updated_at = excluded.updated_at
                """,
                (node_id, name, cap_type, version, description, input_schema,
                 upload_modes, result_path_hints, schema_hash, available,
                 federation, now),
            )


def _seed_default_rbac(conn: DBConn) -> None:
    """Seed default groups and permissions — on a fresh database only.

    F-12: this used to run on every boot, which silently re-granted
    permissions an admin had revoked from any group (the ``ON CONFLICT
    DO NOTHING`` grants) and reset group/permission display names via
    the ``DO UPDATE`` upserts. Seeding is a first-boot concern; after
    that RBAC is admin-owned state and only migrations (T-187) may
    extend the default permission set.
    """
    row = _exec(conn, "SELECT COUNT(*) FROM permissions").fetchone()
    if row is not None and (row[0] or 0) > 0:
        return
    now = datetime.now(timezone.utc).isoformat()

    # Default groups.
    default_groups = [
        ("grp_admin", "admin", "Full system access", now),
        ("grp_user", "user", "Standard user with limited access", now),
        ("grp_viewer", "viewer", "Read-only access", now),
    ]
    for group_id, group_name, description, created_at in default_groups:
        _exec(conn, 
            """
            INSERT INTO groups (group_id, group_name, description, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET group_name=excluded.group_name
            """,
            (group_id, group_name, description, created_at),
        )

    # Default permissions.
    default_permissions = [
        ("perm_dashboard", "dashboard:view", "Access the web dashboard", now),
        ("perm_nodes_view", "nodes:view", "View nodes", now),
        ("perm_nodes_approve", "nodes:approve", "Approve pending nodes", now),
        ("perm_nodes_token", "nodes:token", "Issue runtime tokens for approved nodes", now),
        ("perm_nodes_delete", "nodes:delete", "Delete nodes", now),
        ("perm_tasks_create", "tasks:create", "Create tasks", now),
        ("perm_tasks_view", "tasks:view", "View tasks", now),
        ("perm_tasks_admin", "tasks:admin", "Administer any task", now),
        ("perm_users_manage", "users:manage", "Manage human users", now),
        ("perm_groups_manage", "groups:manage", "Manage groups and permissions", now),
        ("perm_system_config", "system:config", "Change system configuration", now),
    ]
    for perm_id, perm_name, description, created_at in default_permissions:
        _exec(conn, 
            """
            INSERT INTO permissions (permission_id, permission_name, description, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(permission_id) DO UPDATE SET permission_name=excluded.permission_name
            """,
            (perm_id, perm_name, description, created_at),
        )

    # Admin group gets all permissions.
    admin_group_id = "grp_admin"
    for perm_id, _, _, _ in default_permissions:
        _exec(conn, 
            """
            INSERT INTO group_permissions (group_id, permission_id, granted_at)
            VALUES (?, ?, ?)
            ON CONFLICT(group_id, permission_id) DO NOTHING
            """,
            (admin_group_id, perm_id, now),
        )

    # User group gets dashboard, view and task create permissions.
    user_group_id = "grp_user"
    user_permissions = ["perm_dashboard", "perm_nodes_view", "perm_tasks_view", "perm_tasks_create"]
    for perm_id in user_permissions:
        _exec(conn, 
            """
            INSERT INTO group_permissions (group_id, permission_id, granted_at)
            VALUES (?, ?, ?)
            ON CONFLICT(group_id, permission_id) DO NOTHING
            """,
            (user_group_id, perm_id, now),
        )

    # Viewer group gets read-only permissions.
    viewer_group_id = "grp_viewer"
    viewer_permissions = ["perm_dashboard", "perm_nodes_view", "perm_tasks_view"]
    for perm_id in viewer_permissions:
        _exec(conn, 
            """
            INSERT INTO group_permissions (group_id, permission_id, granted_at)
            VALUES (?, ?, ?)
            ON CONFLICT(group_id, permission_id) DO NOTHING
            """,
            (viewer_group_id, perm_id, now),
        )


@retry_on_locked
def log_audit_event(
    actor_id: str,
    action: str,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    details: Optional[str] = None,
    actor_name: Optional[str] = None,
) -> None:
    """Write an audit log entry for an admin action.

    The ``details`` string is scanned for known secret patterns (tokens,
    registration secrets, bearer headers, ``password=`` / ``secret=``
    key-value pairs) and any matches are replaced with ``[REDACTED]``
    before being persisted. This is defense-in-depth: callers should
    never put raw secrets in ``details`` to begin with.
    """
    conn = get_conn()
    try:
        log_id = f"aud_{secrets.token_urlsafe(12)}"
        now = datetime.now(timezone.utc).isoformat()
        safe_details = _redact_secrets(details)
        _exec(conn, 
            """
            INSERT INTO audit_logs (log_id, actor_id, actor_name, action,
                                    resource_type, resource_id, details, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (log_id, actor_id, actor_name, action,
             resource_type, resource_id, safe_details, now),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Normalized capability index helpers (T-026)
# ---------------------------------------------------------------------------


@retry_on_locked
def sync_node_capabilities(node_id: str, capabilities: list) -> None:
    """Replace the ``node_capabilities`` rows for ``node_id``.

    Called whenever a node's capabilities change (registration,
    heartbeat with ``replace_capabilities``, approval, admin update).
    The full JSON payload continues to live in ``nodes.capabilities``;
    this helper keeps the normalized index in sync so the scheduler can
    match stages without ``json.loads`` on every node.
    """
    conn = get_conn()
    try:
        now = datetime.now(timezone.utc).isoformat()
        _exec(conn, 
            "DELETE FROM node_capabilities WHERE node_id = ?", (node_id,)
        )
        for cap in capabilities:
            if isinstance(cap, dict):
                name = cap.get("name")
                if not name:
                    continue
                cap_type = cap.get("type")
                version = cap.get("version", "1.0.0")
                # T-066: cap.get("available", True) returns True when the key is
                # absent, but Pydantic may set available=None from the request body
                # and bool(None) is False. Only treat explicit False as unavailable.
                # Bind a real bool so PostgreSQL infers ::BOOLEAN.
                available = cap.get("available") is not False
                description = cap.get("description")
                schema = cap.get("input_schema")
                input_schema = json.dumps(schema) if schema is not None else None
                # T-164: upload_modes — JSON array of the transfer modes.
                modes = cap.get("upload_modes")
                upload_modes = json.dumps(modes) if modes is not None else None
                # T-004 (iowap-flow): result_path_hints — JSON array of
                # dot paths into the task result (e.g. ["result.answer"]).
                hints = cap.get("result_path_hints")
                result_path_hints = json.dumps(hints) if hints is not None else None
                # T-274 P7: schema_hash — freshness signal; the submit-time
                # warn gate only vouches for a basis whose hash the heartbeat
                # carried verbatim (schema without hash → no vouchable basis).
                schema_hash = cap.get("schema_hash")
                # T-241: per-capability federation release flag — node-declared
                # intent carried verbatim in the heartbeat capability dict.
                federation = bool(cap.get("federation"))
            else:
                name = str(cap)
                cap_type = None
                version = "1.0.0"
                available = True
                description = None
                input_schema = None
                upload_modes = None
                result_path_hints = None
                schema_hash = None
                federation = False
            _exec(conn,
                """
                INSERT INTO node_capabilities
                (node_id, capability_name, capability_type, capability_version,
                 description, input_schema, upload_modes, result_path_hints,
                 schema_hash, available, federation, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (node_id, name, cap_type, version, description, input_schema,
                 upload_modes, result_path_hints, schema_hash, available,
                 federation, now),
            )
        conn.commit()
    finally:
        conn.close()


def get_node_capability_names(node_id: str) -> list[str]:
    """Return the capability names advertised by ``node_id``.

    Uses the normalized ``node_capabilities`` index instead of
    ``json.loads(nodes.capabilities)``. Returns an empty list if the
    node is unknown or has no capabilities.
    """
    conn = get_conn()
    try:
        rows = _exec(conn, 
            "SELECT capability_name FROM node_capabilities WHERE node_id = ?",
            (node_id,),
        ).fetchall()
        return [r["capability_name"] for r in rows]
    finally:
        conn.close()


def nodes_with_capability(
    capability_name: str,
    capability_type: Optional[str] = None,
    statuses: tuple[str, ...] = ("approved", "online"),
) -> list[str]:
    """Return node_ids that advertise ``capability_name``.

    Efficient indexed lookup over ``node_capabilities`` joined to
    ``nodes``. ``statuses`` filters the node status (defaults to
    approved/online). Used by the scheduler's ``claim_stage``.
    """
    if not statuses:
        return []
    placeholders = ",".join("?" for _ in statuses)
    params: list = [capability_name]
    sql = (
        "SELECT nc.node_id FROM node_capabilities nc "
        "JOIN nodes n ON n.node_id = nc.node_id "
        f"WHERE nc.capability_name = ? AND n.status IN ({placeholders})"
    )
    if capability_type is not None:
        sql += " AND nc.capability_type = ?"
        params.append(capability_type)
    params.extend(statuses)
    conn = get_conn()
    try:
        rows = _exec(conn, sql, tuple(params)).fetchall()
        return [r["node_id"] for r in rows]
    finally:
        conn.close()


def get_capability_details(
    capability_name: str,
    node_id: Optional[str] = None,
) -> Optional[dict]:
    """Resolve the metadata for a single capability.

    Looks up ``description``, ``type`` and ``input_schema`` for the given
    capability name. When ``node_id`` is given the lookup is restricted
    to that node's row, otherwise the first row advertising the
    capability is used.

    Returns ``None`` when the capability is unknown. ``input_schema`` is
    parsed from JSON; if parsing fails it is returned as ``None``.

    T-164: ``upload_modes`` (inline / artifact / bridge) is included so the
    node-cli can pick a matching transfer mode for
    ``file send``/``file get``. The default is the full ladder when the
    column is null.
    """
    import json as _json

    if node_id is not None:
        sql = (
            "SELECT capability_name, capability_type, description, input_schema, upload_modes "
            "FROM node_capabilities WHERE node_id = ? AND capability_name = ?"
        )
        params: tuple = (node_id, capability_name)
    else:
        sql = (
            "SELECT capability_name, capability_type, description, input_schema, upload_modes "
            "FROM node_capabilities WHERE capability_name = ? "
            "ORDER BY description DESC, input_schema DESC LIMIT 1"
        )
        params = (capability_name,)
    conn = get_conn()
    try:
        row = _exec(conn, sql, params).fetchone()
        if not row:
            return None
        schema_raw = row["input_schema"]
        try:
            schema = _json.loads(schema_raw) if schema_raw else None
        except Exception:
            schema = None
        # T-164: upload_modes — defaults to the full ladder.
        upload_modes = ["inline", "artifact", "bridge"]
        modes_raw = row["upload_modes"] if "upload_modes" in row.keys() else None
        if modes_raw:
            try:
                parsed = _json.loads(modes_raw)
                if isinstance(parsed, list):
                    upload_modes = parsed
            except Exception:
                pass
        return {
            "name": row["capability_name"],
            "type": row["capability_type"],
            "description": row["description"] or "",
            "input_schema": schema,
            "upload_modes": upload_modes,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# settings_override — DB-persisted config overrides (T-164/T-165)
# ---------------------------------------------------------------------------

# Keys that the dashboard is allowed to override. The ladder constraints
# (inline < artifact, inline × 1.4 < payload, ttl ≥ 1) are validated by
# the setter, not by the schema. T-181: scheduler claim settings are
# overridable too — their 60-300 / 0-10 ranges are enforced by the
# Pydantic field validators on apply.
_OVERRIDABLE_KEYS = {
    "max_inline_bytes",
    "max_artifact_bytes",
    "artifact_ttl_days",
    "claim_ttl_seconds",
    "max_retries",
}


def get_settings_overrides() -> dict[str, str]:
    """Return all ``settings_override`` rows as a ``{key: value}`` dict."""
    conn = get_conn()
    try:
        rows = _exec(conn, "SELECT key, value FROM settings_override").fetchall()
        return {r["key"]: r["value"] for r in rows}
    finally:
        conn.close()


def set_settings_override(key: str, value: str, updated_by: Optional[str] = None) -> None:
    """Insert or update a single ``settings_override`` row.

    Only keys in :data:`_OVERRIDABLE_KEYS` are accepted; unknown keys
    raise ``ValueError``. The caller is responsible for type-coercing
    ``value`` before passing it in (we store the canonical string form).
    """
    if key not in _OVERRIDABLE_KEYS:
        raise ValueError(f"setting {key!r} is not overridable")
    conn = get_conn()
    try:
        now = datetime.now(timezone.utc).isoformat()
        _exec(conn,
            """
            INSERT INTO settings_override (key, value, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (key, str(value), now, updated_by),
        )
        conn.commit()
    finally:
        conn.close()


def clear_settings_override(key: str) -> bool:
    """Delete a single ``settings_override`` row. Returns True if a row was removed."""
    if key not in _OVERRIDABLE_KEYS:
        raise ValueError(f"setting {key!r} is not overridable")
    conn = get_conn()
    try:
        deleted = _exec(conn, "DELETE FROM settings_override WHERE key = ?", (key,)).rowcount
        conn.commit()
        return bool(deleted)
    finally:
        conn.close()


def apply_settings_overrides() -> None:
    """Apply DB overrides onto the live ``settings`` object.

    Called at startup (after ``init_db``) and after each dashboard edit.
    Coerces the stored string back to the field's declared type and
    re-validates the ladder constraints via the Pydantic validators.
    """
    overrides = get_settings_overrides()
    if not overrides:
        return

    # Build a merged model_dump from the current settings, apply overrides,
    # then re-construct Settings so the field_validators run again.
    current = settings.model_dump()
    for key, raw in overrides.items():
        if key not in current:
            continue
        # Coerce based on the declared type of the default value.
        default = current[key]
        if isinstance(default, bool):
            current[key] = str(raw).lower() in ("1", "true", "yes")
        elif isinstance(default, int):
            try:
                current[key] = int(raw)
            except ValueError:
                continue
        elif isinstance(default, float):
            try:
                current[key] = float(raw)
            except ValueError:
                continue
        else:
            current[key] = raw
    # Re-validate through the model so the ladder validators fire.
    from relay_server.config import Settings

    try:
        merged = Settings(**current)
    except Exception:  # noqa: BLE001 — invalid override skipped, keep old
        return
    # Mutate the live singleton in place.
    for key, val in merged.model_dump().items():
        setattr(settings, key, val)

    # T-181: adaptiv — re-register the claim-TTL watchdog with the fresh
    # interval so a dashboard edit takes effect without a restart. Lazy
    # import (circular: maintenance imports config/db); skipped silently
    # when maintenance was never initialized (e.g. unit tests).
    try:
        from relay_server.core.maintenance import maintenance_scheduler

        maintenance_scheduler.refresh_claim_ttl_watchdog()
    except Exception:  # noqa: BLE001 — watchdog refresh is best-effort
        pass
