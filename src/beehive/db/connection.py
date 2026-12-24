"""The only module that imports sqlite3 directly (per the layered architecture — see spec
section 5). WAL mode lets the collector and web containers write the same file concurrently
without DuckDB-style single-writer contention (ADR-0004)."""
from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from beehive.text_search import contains

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# Schema versioning. PRAGMA user_version records the schema version this code last brought the
# file to, the way Android's SQLiteOpenHelper does, and app_state keeps the oldest code version
# that may still use it (the version/compatible-version pair of Chromium's sql::MetaTable).
# init_schema() replays the idempotent reconcile only while a file is behind SCHEMA_VERSION, so
# every later process start skips it, and code older than the file refuses to write to it unless
# the file declares itself compatible.
#
# Any schema change (schema.sql, _COLUMNS_TO_ENSURE, _INDEXES_TO_ENSURE, or a new migration)
# must bump SCHEMA_VERSION, otherwise databases already at the current version would never pick
# it up. tests/db/test_schema_version.py fails until the bump and new fingerprint are recorded.
# Raise COMPATIBLE_SCHEMA_VERSION to the new version only when older code cannot safely use the
# new shape (a dropped or renamed column, a changed meaning). Additive changes leave it alone, so
# rolling back to an older image keeps working.
SCHEMA_VERSION = 11
# Schema 10 moved the Monitor discount threshold out of email_groups. Code at schema 9 reads and
# writes that column, so it must refuse the new shape instead of silently dropping the threshold.
COMPATIBLE_SCHEMA_VERSION = 10
_MONITOR_POLICY_SCHEMA_VERSION = 10
_COMPATIBLE_VERSION_KEY = "schema_compatible_version"


class SchemaTooNewError(RuntimeError):
    """The database was migrated by a newer release that this code must not write to."""

# The legacy "<product-id>:<price>" external_id suffix is a two-decimal price (connectors wrote
# f"{price:.2f}"). Matching a decimal (not a bare integer) keeps a genuine numeric-only provider
# id -- were one ever to contain a colon -- from being mistaken for a price and truncated.
_LEGACY_PRICE_SUFFIX_RE = re.compile(r"\d+\.\d{1,2}")

# Columns added after the original schema.sql was written, for databases (like the live
# production one) that already had the table before this column existed. schema.sql's own
# CREATE TABLE already defines these for brand-new databases -- this list only matters for
# upgrading an EXISTING database in place, so init_schema() stays safe to call on every
# process start (as it already is) without needing a separate manual migration step.
#
# The DDL fragment here MUST match schema.sql's definition of the same column exactly, including
# its CHECK constraint. Three of them did not (schedule_mode, is_active, run_kind), so an upgraded
# database accepted values a fresh one rejected -- the kind of divergence that only shows up in
# production, since every test starts from a fresh schema. `tests/db/test_schema_parity.py` now
# fails the build on any new mismatch. (SQLite's ALTER TABLE ADD COLUMN does allow a CHECK; it
# just does not re-validate the rows that already exist, which is fine for a column that is
# being introduced with a valid default.)
_COLUMNS_TO_ENSURE = [
    ("deep_reads", "result_completed_at", "TEXT"),
    # Schema version 11. Attempt caps for work that used to be retried without limit, the failures
    # of a Research run's sources, and a one-shot "treat the next fetch as a silent baseline" flag.
    (
        "deep_reads",
        "attempt_count",
        "INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0)",
    ),
    (
        "items",
        "ranking_failures",
        "INTEGER NOT NULL DEFAULT 0 CHECK (ranking_failures >= 0)",
    ),
    (
        "sources",
        "baseline_pending",
        "INTEGER NOT NULL DEFAULT 0 CHECK (baseline_pending IN (0, 1))",
    ),
    ("research_runs", "source_failures_json", "TEXT"),
    (
        "research_completion_notifications",
        "attempt_count",
        "INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0)",
    ),
    ("items", "opened_at", "TEXT"),
    ("sources", "last_fetch_raw_count", "INTEGER"),
    ("sources", "last_fetch_new_count", "INTEGER"),
    # Source lifecycle + per-Source observability, added after the original sources table. All
    # NULL on a legacy row, so an un-upgraded Source stays active, unnamed, and without recorded
    # attempt history until its first post-upgrade fetch, exactly as before.
    ("sources", "name", "TEXT"),
    ("sources", "paused_at", "TEXT"),
    ("sources", "last_attempt_at", "TEXT"),
    ("sources", "last_fetch_status", "TEXT"),
    # Calendar-schedule anchor, NULL on every legacy row: a Channel upgraded in place stays in
    # 'interval' fetch mode (see the channels columns below), which never reads this column, so
    # nothing about an existing Source's cadence changes until an Owner opts into calendar mode.
    ("sources", "last_scheduled_slot_at", "TEXT"),
    # Retry backoff is based only on failures from automatic runs. Manual "fetch now" failures
    # still update the visible attempt/error fields, but never postpone an upcoming scheduled slot.
    ("sources", "last_scheduled_error_at", "TEXT"),
    # Source health (schema version 2): the automatic-failure streak that drives exponential
    # retry backoff, and the stable kind of the latest failure.
    ("sources", "consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("sources", "last_fetch_error_kind", "TEXT"),
    # Mass-retirement hold (schema version 3), see channels/collection.py.
    ("sources", "retire_hold_at", "TEXT"),
    ("sources", "retire_hold_count", "INTEGER"),
    ("items", "best_comment_summary", "TEXT"),
    ("channels", "digest_email", "TEXT"),
    ("channels", "last_digest_sent_at", "TEXT"),
    ("channels", "last_digest_date", "TEXT"),
    (
        "channels",
        "setup_stage",
        "TEXT CHECK (setup_stage IN ('sources', 'rules', 'delivery', 'review'))",
    ),
    (
        "channels",
        "highlight_count",
        "INTEGER NOT NULL DEFAULT 8 CHECK (highlight_count BETWEEN 1 AND 50)",
    ),
    (
        "channels",
        "minimum_score",
        "INTEGER NOT NULL DEFAULT 0 CHECK (minimum_score BETWEEN 0 AND 100)",
    ),
    (
        "channels",
        "kind",
        "TEXT NOT NULL DEFAULT 'editorial' CHECK (kind IN ('editorial', 'monitor', 'tracker'))",
    ),
    # Per-Channel fetch schedule. The 'interval' default is what preserves existing behavior on
    # upgrade: every Channel that predates calendar scheduling keeps being due at
    # last_fetch_at + fetch_interval_hours until an Owner switches it over, and the timezone/time
    # defaults are only consulted once calendar mode is chosen.
    (
        "channels",
        "fetch_schedule_mode",
        "TEXT NOT NULL DEFAULT 'interval' "
        "CHECK (fetch_schedule_mode IN ('interval', 'calendar'))",
    ),
    (
        "channels",
        "fetch_schedule_timezone",
        "TEXT NOT NULL DEFAULT 'Pacific/Auckland'",
    ),
    ("channels", "fetch_schedule_time", "TEXT NOT NULL DEFAULT '05:00'"),
    # Mutable-snapshot lifecycle (monitor/tracker Channels). All NULL for editorial items, so the
    # APPEND path is unchanged; see items table + db/items.py for the semantics.
    ("items", "last_seen_at", "TEXT"),
    ("items", "inactive_at", "TEXT"),
    ("items", "superseded_at", "TEXT"),
    # Regular Email Group event-scan watermark (item_events path), distinct from last_sent_at.
    ("email_groups", "last_checked_at", "TEXT"),
    (
        "email_groups",
        "schedule_mode",
        "TEXT NOT NULL DEFAULT 'interval' CHECK (schedule_mode IN ('interval', 'calendar'))",
    ),
    (
        "email_groups",
        "schedule_timezone",
        "TEXT NOT NULL DEFAULT 'Pacific/Auckland'",
    ),
    ("email_groups", "schedule_time", "TEXT NOT NULL DEFAULT '09:00'"),
    (
        "email_groups",
        "schedule_weekdays",
        "TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6'",
    ),
    ("email_groups", "last_error", "TEXT"),
    ("email_groups", "last_error_at", "TEXT"),
    ("email_groups", "send_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("research_sessions", "last_viewed_at", "TEXT"),
    (
        "research_sources",
        "is_active",
        "INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))",
    ),
    (
        "research_runs",
        "run_kind",
        "TEXT NOT NULL DEFAULT 'full' CHECK (run_kind IN ('full', 'synthesis'))",
    ),
    # beehive.civic.evidence policy inputs, added to civic_candidate_evidence after the table
    # itself. A row captured before they existed carries the neutral defaults -- no publisher id,
    # no subject, nothing accessible, nothing paywalled -- which the qualification engine reads as
    # "unregistered", and unregistered fails closed rather than being counted as one more
    # independent voice. source_kind NULL on such a row means discovery-only, which is never
    # evidence, so an un-upgraded capture can never quietly become a citation.
    ("civic_candidate_evidence", "publisher_id", "TEXT NOT NULL DEFAULT ''"),
    ("civic_candidate_evidence", "source_kind", "TEXT"),
    ("civic_candidate_evidence", "party_slug", "TEXT"),
    ("civic_candidate_evidence", "subject_id", "TEXT NOT NULL DEFAULT ''"),
    ("civic_candidate_evidence", "claim_category", "TEXT"),
    ("civic_candidate_evidence", "event_date", "TEXT"),
    ("civic_candidate_evidence", "canonical_url", "TEXT NOT NULL DEFAULT ''"),
    (
        "civic_candidate_evidence",
        "accessible_full_text",
        "INTEGER NOT NULL DEFAULT 0 CHECK (accessible_full_text IN (0, 1))",
    ),
    (
        "civic_candidate_evidence",
        "paywalled",
        "INTEGER NOT NULL DEFAULT 0 CHECK (paywalled IN (0, 1))",
    ),
    (
        "civic_candidate_evidence",
        "anonymous_source_dependency",
        "INTEGER NOT NULL DEFAULT 0 CHECK (anonymous_source_dependency IN (0, 1))",
    ),
    # Whether this Run publishes under normal or election-period caps (plan 5.2). Application
    # config, never remote data: a legacy Run predating the column runs under the normal cap of
    # six, which is the conservative choice -- an under-publishing day carries its overflow
    # forward, an over-publishing one cannot be taken back.
    (
        "civic_runs",
        "run_mode",
        "TEXT NOT NULL DEFAULT 'normal' CHECK (run_mode IN ('normal', 'election'))",
    ),
    # The v1 spool envelope hash is separate from the legacy Candidate-content hash. NULL marks
    # a legacy/unscoped Batch or receipt. New PartyMap seals bind the hash with frozen bytes,
    # while every new receipt requires a non-NULL hash through the repository APIs.
    ("civic_batches", "payload_hash", "TEXT"),
    (
        "civic_batches",
        "publication_schema_version",
        "INTEGER CHECK (publication_schema_version IS NULL OR publication_schema_version = 1)",
    ),
    ("civic_delivery_receipts", "payload_hash", "TEXT"),
    # The PartyMap record kind the qualification decided on. Needed at seal time, because
    # beehive.civic.batch_policy refuses to queue a record kind outside the automated publication
    # scope, and the seal must not have to re-derive that from a claim it no longer holds. NULL
    # on a receipt written before the column existed; the seal treats that as "not queueable" and
    # leaves the Candidate out rather than guessing a kind for it.
    ("civic_qualifications", "record_kind", "TEXT"),
    ("civic_candidates", "ai_revision", "INTEGER NOT NULL DEFAULT 0 CHECK (ai_revision >= 0)"),
    ("civic_candidates", "ai_refresh_reason", "TEXT"),
    ("civic_ai_stages", "ai_revision", "INTEGER NOT NULL DEFAULT 0 CHECK (ai_revision >= 0)"),
    ("civic_qualifications", "ai_revision", "INTEGER NOT NULL DEFAULT 0 CHECK (ai_revision >= 0)"),
    ("civic_qualifications", "refresh_reason", "TEXT"),
    ("civic_evidence_captures", "paywalled", "INTEGER NOT NULL DEFAULT 0 CHECK (paywalled IN (0, 1))"),
]

_CHANNEL_DIGEST_MIGRATION_KEY = "digest_channel_watermarks_migrated_v1"

# Runs once, ever (guarded by the app_state marker below), the first time init_schema() is
# called against a database that predates custom email groups (Task N+1). Without this, every
# 'editorial' Channel that used to get the old fixed once-daily digest would silently stop
# receiving any email at all the moment send_email_group_digests replaces send_daily_digest,
# since sending now happens per-group instead of per-Channel. 'monitor' Channels are left out of
# the auto-created group -- they never emailed before this feature existed, so there is nothing
# to preserve for them; an admin opts them into a group manually. Deliberately not folded into
# _migrate_channel_digest_watermarks: that migration only ever touches existing rows in place
# (idempotent even if re-run), whereas this one inserts a brand new email_groups row, so it needs
# its own marker to avoid a duplicate "Default" group if init_schema() ran again.
_DEFAULT_EMAIL_GROUP_MIGRATION_KEY = "default_email_group_migrated_v1"
_DEFAULT_EMAIL_GROUP_NAME = "Default"
_DEFAULT_EMAIL_GROUP_SUBJECT = "Beehive Daily Digest \u00b7 {date}"
_RESEARCH_COMPLETION_BASELINE_MIGRATION_KEY = (
    "research_completion_notifications_baselined_v1"
)

# Indexes whose columns are added by _COLUMNS_TO_ENSURE above rather than existing on a legacy
# table, so they cannot live in schema.sql: init_schema() runs schema.sql's CREATE statements
# BEFORE the column backfill, and building an index on a not-yet-added column would fail on an
# existing database. Created here (IF NOT EXISTS) after the backfill, which also covers fresh
# databases since init_schema() always runs this step.
_INDEXES_TO_ENSURE = [
    (
        "idx_items_source_lifecycle",
        "items(source_id, superseded_at, inactive_at)",
    ),
    # The collector's ranking backlog ("current items this Channel has not scored yet"). A partial
    # index holds only the handful of rows that are actually unranked at any moment, rather than
    # every item ever fetched, so the lookup costs the size of the backlog instead of the size of
    # the table. Measured on 50k items with a 100-item backlog: 4.8ms -> 0.28ms, against +2.8ms
    # per 5000 inserts. Indexing (id) alone rather than (source_id, id) is deliberate -- the wider
    # key made the planner prefer idx_items_source_lifecycle and re-sort, which was slower than
    # having no index at all.
    (
        "idx_items_ranking_backlog",
        "items(id) WHERE ai_score IS NULL AND superseded_at IS NULL",
    ),
    # sources.channel_id is a foreign key that every Channel page, digest and collector cycle
    # filters on, and that ON DELETE CASCADE walks; SQLite does not index foreign keys for you.
    (
        "idx_sources_channel",
        "sources(channel_id)",
    ),
]

_CIVIC_RECEIPT_PAYLOAD_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS civic_delivery_receipts_require_payload_hash
BEFORE INSERT ON civic_delivery_receipts
WHEN NEW.payload_hash IS NULL
BEGIN
    SELECT RAISE(ABORT, 'new Civic Delivery Receipts require payload_hash');
END
"""

# Once-ever (app_state-guarded) rebuild of an existing `channels` table whose kind CHECK still
# only permits ('editorial', 'monitor'). SQLite cannot ALTER a CHECK constraint, so the documented
# 12-step table rebuild is used to widen it to include 'tracker'. The immediately-following data
# migration then reassigns any pre-tracker 'monitor' Channel that owns an all_about_auctions Source
# (an auction tracker mis-stored as a monitor before the kind existed) to 'tracker'. Selection is
# by Source type, never a literal Source id.
_CHANNELS_KIND_TRACKER_MIGRATION_KEY = "channels_kind_tracker_migrated_v1"

# The exact current `channels` shape, kept in lockstep with schema.sql. The rebuild copies every
# existing row into a table with this definition (identical but for the widened kind CHECK). The
# _ensure_column backfill runs first, so a legacy table is guaranteed to have all of these columns
# by the time the rebuild reads them.
_CHANNELS_REBUILD_TABLE_SQL = """
CREATE TABLE channels_kind_migration (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    profile TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'editorial'
        CHECK (kind IN ('editorial', 'monitor', 'tracker')),
    fetch_interval_hours INTEGER NOT NULL DEFAULT 3,
    fetch_schedule_mode TEXT NOT NULL DEFAULT 'interval'
        CHECK (fetch_schedule_mode IN ('interval', 'calendar')),
    fetch_schedule_timezone TEXT NOT NULL DEFAULT 'Pacific/Auckland',
    fetch_schedule_time TEXT NOT NULL DEFAULT '05:00',
    highlight_count INTEGER NOT NULL DEFAULT 8 CHECK (highlight_count BETWEEN 1 AND 50),
    minimum_score INTEGER NOT NULL DEFAULT 0 CHECK (minimum_score BETWEEN 0 AND 100),
    digest_email TEXT,
    last_digest_sent_at TEXT,
    last_digest_date TEXT,
    setup_stage TEXT CHECK (setup_stage IN ('sources', 'rules', 'delivery', 'review')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%S', 'now'))
)
"""
_CHANNELS_REBUILD_COLUMNS = (
    "id, name, profile, kind, fetch_interval_hours, fetch_schedule_mode, "
    "fetch_schedule_timezone, fetch_schedule_time, highlight_count, minimum_score, "
    "digest_email, last_digest_sent_at, last_digest_date, setup_stage, created_at"
)
# Same column order as above, but defensively fills a NULL created_at (a shape older than the
# NOT NULL DEFAULT) so the copy into the rebuilt NOT NULL column can never fail. The schedule
# columns are guaranteed present (and non-NULL) by the _ensure_column backfill that runs first.
_CHANNELS_REBUILD_SELECT = (
    "id, name, profile, kind, fetch_interval_hours, fetch_schedule_mode, "
    "fetch_schedule_timezone, fetch_schedule_time, highlight_count, minimum_score, "
    "digest_email, last_digest_sent_at, last_digest_date, setup_stage, "
    "COALESCE(created_at, strftime('%Y-%m-%dT%H:%M:%S', 'now'))"
)

# Once-ever (app_state-guarded) compaction of the legacy shopify_collection / land_sea_collection
# external_id scheme, which encoded a product's current price ("<product-id>:<price>") so a price
# move looked like a brand-new row. Both connectors now use the bare stable product id, so this
# collapses each Source's historical "<id>:<price>" rows for one stable id down to a single current
# survivor (newest by fetched_at then id, keeping its id / AI ranking / interactions), marks the
# rest superseded_at instead of deleting them, and frees any exact-stable-id collision. Only these
# two monitor connectors are touched -- editorial and auction (all_about_auctions) rows are left
# exactly as they are.
_STABLE_SHOPPING_ID_MIGRATION_KEY = "stable_shopping_external_id_migrated_v1"


_SYNCHRONOUS_ENV = "DB_SYNCHRONOUS"
_SYNCHRONOUS_MODES = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})
# NORMAL is SQLite's recommended setting for WAL mode: the database cannot be corrupted and a
# process crash loses nothing, only an OS crash or power loss may roll back the last few commits.
# FULL (SQLite's default) instead flushes the WAL to disk on every commit, which made each small
# write transaction wait on the filesystem journal.
_DEFAULT_SYNCHRONOUS = "NORMAL"


def _synchronous_mode() -> str:
    mode = os.environ.get(_SYNCHRONOUS_ENV, _DEFAULT_SYNCHRONOUS).strip().upper()
    if mode not in _SYNCHRONOUS_MODES:
        raise ValueError(
            f"{_SYNCHRONOUS_ENV} must be one of {sorted(_SYNCHRONOUS_MODES)}, got {mode!r}")
    return mode


class BeehiveConnection(sqlite3.Connection):
    """A sqlite3 connection that knows how deeply write_transaction() is nested on it. The depth
    has to live on a subclass because the C connection object does not accept new attributes."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.write_depth = 0


def _set_write_depth(conn: sqlite3.Connection, depth: int) -> None:
    if isinstance(conn, BeehiveConnection):
        conn.write_depth = depth


def commit_unless_nested(conn: sqlite3.Connection) -> None:
    """Commit now, unless an enclosing write_transaction() owns the commit."""
    if not getattr(conn, "write_depth", 0):
        conn.commit()


# How long the switch to WAL is retried while other processes are opening the same new file.
_WAL_SWITCH_SECONDS = 5.0
_BUSY_ERRORS = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_PROTOCOL)

_setup_mutex = threading.RLock()
_setup_paths: set[str] = set()


@contextmanager
def _exclusive_setup(conn: sqlite3.Connection) -> Iterator[None]:
    """One process at a time may switch a database to WAL or migrate it. Web, jobs and research can
    all start together on a new or old file, and neither step tolerates a second process halfway
    through it: SQLite refuses the switch outright, and a column checked as missing may exist by
    the time it is added.

    The lock is an flock on `<database>.setup.lock`, dropped by the kernel when its process ends.
    It is only taken when there is something to set up, so opening a current database never touches
    it. An flock also conflicts with another one of the same process, hence the mutex and the
    paths already held: a thread that holds it may open further connections. Where the file cannot
    be created or locked (a read-only directory, a network volume) the setup goes on without it and
    SQLite has the last word."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    with _setup_mutex:
        if not path or path in _setup_paths:
            yield
            return
        try:
            # Read-only is enough for flock, and lets a process of another user share the file.
            lock = os.open(f"{path}.setup.lock", os.O_RDONLY | os.O_CREAT, 0o644)
        except OSError:
            yield
            return
        try:
            with suppress(OSError):
                fcntl.flock(lock, fcntl.LOCK_EX)
            _setup_paths.add(path)
            yield
        finally:
            _setup_paths.discard(path)
            os.close(lock)


def _uses_wal(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    except sqlite3.OperationalError:
        return False  # another process is switching it right now


def _switch_to_wal(conn: sqlite3.Connection) -> None:
    with _exclusive_setup(conn):
        deadline = time.monotonic() + _WAL_SWITCH_SECONDS
        while True:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as exc:
                # The switch needs the file to itself for a moment and does not wait for it, so a
                # process that is merely looking at the journal mode is enough to refuse it. Any
                # other error (a read-only or missing volume) will not pass by waiting.
                busy = exc.sqlite_errorcode & 0xFF in _BUSY_ERRORS
                if not busy or time.monotonic() >= deadline:
                    raise
            time.sleep(0.02)


def connect(db_path: str) -> sqlite3.Connection:
    # FastAPI may enter, use, and finalize one sync dependency on different worker threads.
    # Each request still owns its connection; this only disables sqlite3's thread-affinity guard.
    conn = sqlite3.connect(db_path, check_same_thread=False, factory=BeehiveConnection)
    if not _uses_wal(conn):
        _switch_to_wal(conn)
    conn.execute(f"PRAGMA synchronous={_synchronous_mode()}")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    conn.create_function("search_contains", 2, contains, deterministic=True)
    return conn


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a read-modify-write against the database as one atomic step.

    WAL lets the collector, the scheduler and the web container write the same file at the same
    time (ADR-0004), and sqlite3's default (deferred) transaction only takes the write lock at the
    first *write* statement. So a "SELECT the current row, decide, then UPDATE it" sequence has a
    window where a second process can slip its own write in between: both readers see no row and
    both INSERT (one gets an IntegrityError on UNIQUE(source_id, external_id)), or both read the
    same pre-image and the second silently overwrites the first's decision.

    BEGIN IMMEDIATE takes the write lock up front, so the read and the write see the same
    snapshot. A second writer blocks on it for up to busy_timeout (5s) rather than racing.

    Exiting normally commits; any exception rolls the whole step back, so a partially-applied
    multi-statement change is no longer possible either.

    Nesting is supported on connections from connect(): an inner write_transaction() becomes a
    SAVEPOINT, so the inner step stays atomic on its own while the outermost block commits (or
    rolls back) everything exactly once. A whole snapshot ingest therefore commits once instead of
    once per listing.
    """
    depth = getattr(conn, "write_depth", 0)
    if depth:
        savepoint = f"beehive_write_{depth}"
        conn.execute(f"SAVEPOINT {savepoint}")
        _set_write_depth(conn, depth + 1)
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
            raise
        else:
            conn.execute(f"RELEASE {savepoint}")
        finally:
            _set_write_depth(conn, depth)
        return

    if conn.in_transaction:
        # sqlite3's legacy isolation_level opens a deferred transaction on the caller's behalf at
        # their first write. Flushing it keeps that work durable (which is what the trailing
        # commit in each of these functions used to do) and lets BEGIN IMMEDIATE start cleanly --
        # SQLite has no nested transactions, so "BEGIN inside BEGIN" is an error.
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    _set_write_depth(conn, 1)
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        _set_write_depth(conn, 0)


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, column_type: str) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


def _ensure_index(conn: sqlite3.Connection, name: str, definition: str) -> None:
    conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {definition}")


def _channels_kind_check_allows_tracker(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'channels'").fetchone()
    # A brand-new database (schema.sql) already carries the three-kind CHECK; only a legacy
    # two-kind table needs the rebuild. Detecting on the stored DDL keeps this a no-op for any
    # database already at the current shape, independent of the app_state marker.
    return row is not None and "'tracker'" in row["sql"]


def _rebuild_channels_with_tracker_check(conn: sqlite3.Connection) -> None:
    """Widen the legacy channels.kind CHECK to include 'tracker' via SQLite's documented table
    rebuild (CREATE new, copy, DROP old, RENAME). Foreign keys are disabled for the swap so that
    dropping the old `channels` does not cascade-delete its Sources / email_group_channels, then a
    PRAGMA foreign_key_check verifies every preserved id still resolves before the commit; any
    violation aborts loudly instead of leaving dangling references."""
    conn.commit()  # close any implicit transaction so the foreign_keys pragma takes effect
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        try:
            conn.execute(_CHANNELS_REBUILD_TABLE_SQL)
            conn.execute(
                f"INSERT INTO channels_kind_migration ({_CHANNELS_REBUILD_COLUMNS}) "
                f"SELECT {_CHANNELS_REBUILD_SELECT} FROM channels")
            conn.execute("DROP TABLE channels")
            # Triggers name `channels` and would fail RENAME's schema re-check while the table is
            # briefly missing; the legacy rename skips that check and the name is right after it.
            conn.execute("PRAGMA legacy_alter_table=ON")
            try:
                conn.execute("ALTER TABLE channels_kind_migration RENAME TO channels")
            finally:
                conn.execute("PRAGMA legacy_alter_table=OFF")
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(
                    "channels kind migration would break foreign keys: "
                    f"{[tuple(v) for v in violations]!r}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_channels_kind_to_tracker(conn: sqlite3.Connection) -> None:
    marker = conn.execute(
        "SELECT value FROM app_state WHERE key = ?",
        (_CHANNELS_KIND_TRACKER_MIGRATION_KEY,)).fetchone()
    if marker is not None:
        return

    if not _channels_kind_check_allows_tracker(conn):
        _rebuild_channels_with_tracker_check(conn)

    # Reassign any Channel that predates the 'tracker' kind but already owns an auction Source:
    # selected by Source type, never a literal id, and safe to run even on a fresh database (it
    # simply matches nothing). Runs only after the CHECK permits 'tracker'.
    conn.execute(
        "UPDATE channels SET kind = 'tracker' "
        "WHERE kind = 'monitor' AND id IN "
        "(SELECT channel_id FROM sources WHERE type = 'all_about_auctions')")

    conn.execute(
        "INSERT OR IGNORE INTO app_state (key, value) VALUES (?, '1')",
        (_CHANNELS_KIND_TRACKER_MIGRATION_KEY,))


def _migrate_civic_capacity_deferral_destinations(conn: sqlite3.Connection) -> None:
    """Rebuilds civic_capacity_deferrals when it predates the composite destination key.

    The first cut of this table declared to_run_id and to_batch_id as two independent
    ON DELETE SET NULL references, which its own "either both or neither" CHECK made
    unsatisfiable: deleting the destination Batch would null one column, leave the other, and the
    delete would fail on a constraint rather than doing the obvious thing. CREATE TABLE IF NOT
    EXISTS cannot fix an existing table, so a database created against that definition has to be
    rebuilt -- otherwise a fresh database and an upgraded one would disagree about which deletes
    are legal, which is exactly the divergence tests/db/test_schema_parity.py exists to stop.

    Detected from the stored DDL rather than a marker key, so it is self-correcting and safe to
    run on every start: a table that already carries the composite key is left alone."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("civic_capacity_deferrals",)).fetchone()
    if row is None or (
            "FOREIGN KEY (to_run_id, to_batch_id)" in row[0]
            and "'ai_provenance_stale'" in row[0]
            and "'source_refresh_required'" in row[0]):
        return
    definition = _SCHEMA_PATH.read_text()
    start = definition.index("CREATE TABLE IF NOT EXISTS civic_capacity_deferrals")
    create_sql = definition[start:definition.index(");", start) + 2]
    with write_transaction(conn):
        sequence = _sequence_value(conn, "civic_capacity_deferrals")
        conn.execute("ALTER TABLE civic_capacity_deferrals RENAME TO civic_capacity_migration")
        conn.execute(create_sql)
        conn.execute(
            "INSERT INTO civic_capacity_deferrals (id, watch_id, candidate_id, from_run_id, "
            "from_batch_id, to_run_id, to_batch_id, published_cap, run_mode, reason, "
            "deferred_at, adopted_at) SELECT id, watch_id, candidate_id, from_run_id, "
            "from_batch_id, to_run_id, to_batch_id, published_cap, run_mode, reason, "
            "deferred_at, adopted_at FROM civic_capacity_migration")
        conn.execute("DROP TABLE civic_capacity_migration")
        _restore_sequence(conn, "civic_capacity_deferrals", sequence)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_civic_capacity_deferrals_candidate "
            "ON civic_capacity_deferrals(candidate_id, id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_civic_capacity_deferrals_open "
            "ON civic_capacity_deferrals(watch_id, candidate_id) WHERE adopted_at IS NULL")


def _sequence_value(conn: sqlite3.Connection, table: str) -> int | None:
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone()
    return row[0] if row is not None else None


def _restore_sequence(conn: sqlite3.Connection, table: str, value: int | None) -> None:
    if value is not None:
        updated = conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (value, table))
        if not updated.rowcount:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, value))


def _migrate_civic_ai_revisions(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' "
        "AND name = 'civic_qualifications'").fetchone()
    if "UNIQUE(candidate_id, ai_revision, research_attempts_used)" not in row["sql"]:
        definition = _SCHEMA_PATH.read_text()
        start = definition.index("CREATE TABLE IF NOT EXISTS civic_qualifications")
        create_sql = definition[start:definition.index(");", start) + 2]
        column_names = ", ".join(
            row["name"] for row in conn.execute("PRAGMA table_info(civic_qualifications)"))
        with write_transaction(conn):
            sequence = _sequence_value(conn, "civic_qualifications")
            conn.execute(
                "ALTER TABLE civic_qualifications RENAME TO civic_qualification_revision_migration")
            conn.execute(create_sql)
            conn.execute(
                f"INSERT INTO civic_qualifications ({column_names}) SELECT {column_names} "
                "FROM civic_qualification_revision_migration")
            conn.execute("DROP TABLE civic_qualification_revision_migration")
            _restore_sequence(conn, "civic_qualifications", sequence)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_civic_qualifications_run "
                "ON civic_qualifications(run_id, candidate_id)")
    with write_transaction(conn):
        for suffix, status in (("reserved", "reserved"), ("success", "succeeded")):
            name = f"idx_civic_ai_stages_one_{suffix}"
            index_columns = tuple(
                row["name"] for row in conn.execute(f"PRAGMA index_info({name})"))
            if index_columns and index_columns != ("candidate_id", "stage", "ai_revision"):
                conn.execute(f"DROP INDEX {name}")
            conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {name} "
                f"ON civic_ai_stages(candidate_id, stage, ai_revision) WHERE status = '{status}'")
        trigger = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
            "AND name = 'civic_candidates_ai_revision_guard'").fetchone()
        if (trigger is not None
                and "NEW.ai_refresh_reason IS 'source_capture_changed'" not in trigger["sql"]):
            conn.execute("DROP TRIGGER civic_candidates_ai_revision_guard")
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS civic_candidates_ai_revision_guard
            BEFORE UPDATE OF ai_revision ON civic_candidates
            WHEN NEW.ai_revision != OLD.ai_revision AND (
                NEW.ai_revision != OLD.ai_revision + 1
                OR OLD.sealed_into_batch_at IS NOT NULL
                OR NEW.sealed_into_batch_at IS NOT NULL
                OR NEW.batch_id != OLD.batch_id OR NEW.run_id != OLD.run_id
                OR NEW.watch_id != OLD.watch_id
                OR NOT (
                    (OLD.status IN ('verified', 'verifying') AND NEW.status = 'drafted')
                    OR (
                        NEW.ai_refresh_reason IS 'source_capture_changed'
                        AND OLD.status IN ('drafted', 'researching', 'verifying', 'verified')
                        AND (
                            NEW.status = 'drafted'
                            OR (
                                NEW.status = 'researching'
                                AND OLD.research_attempt_count > (
                                    SELECT COUNT(*) FROM civic_research_attempts
                                    WHERE candidate_id = OLD.id
                                )
                            )
                        )
                    )
                )
                OR NOT EXISTS (
                    SELECT 1 FROM civic_batches
                    WHERE id = OLD.batch_id AND run_id = OLD.run_id
                        AND watch_id = OLD.watch_id AND status = 'building'
                )
            )
            BEGIN
                SELECT RAISE(ABORT, 'AI refresh requires an unsealed candidate and a new revision');
            END
        """)


def _migrate_channel_digest_watermarks(conn: sqlite3.Connection) -> None:
    marker = conn.execute(
        "SELECT value FROM app_state WHERE key = ?",
        (_CHANNEL_DIGEST_MIGRATION_KEY,)).fetchone()
    if marker is not None:
        return

    legacy = conn.execute(
        "SELECT value FROM app_state WHERE key = 'last_digest_sent_at'").fetchone()
    if legacy is not None and legacy["value"]:
        legacy_timestamp = legacy["value"]
        conn.execute(
            "UPDATE channels SET last_digest_sent_at = ?, last_digest_date = ? "
            "WHERE last_digest_sent_at IS NULL",
            (legacy_timestamp, legacy_timestamp[:10]))

    conn.execute(
        "INSERT OR IGNORE INTO app_state (key, value) VALUES (?, '1')",
        (_CHANNEL_DIGEST_MIGRATION_KEY,))


def _migrate_default_email_group(conn: sqlite3.Connection) -> None:
    marker = conn.execute(
        "SELECT value FROM app_state WHERE key = ?",
        (_DEFAULT_EMAIL_GROUP_MIGRATION_KEY,)).fetchone()
    if marker is not None:
        return

    group_id = conn.execute(
        "INSERT INTO email_groups (name, subject_template, send_interval_hours) "
        "VALUES (?, ?, 24)",
        (_DEFAULT_EMAIL_GROUP_NAME, _DEFAULT_EMAIL_GROUP_SUBJECT)).lastrowid
    conn.execute(
        "INSERT INTO email_group_channels (email_group_id, channel_id) "
        "SELECT ?, id FROM channels WHERE kind = 'editorial'",
        (group_id,))

    conn.execute(
        "INSERT OR IGNORE INTO app_state (key, value) VALUES (?, '1')",
        (_DEFAULT_EMAIL_GROUP_MIGRATION_KEY,))


def _migrate_research_completion_notification_baseline(
    conn: sqlite3.Connection,
) -> None:
    marker = conn.execute(
        "SELECT value FROM app_state WHERE key = ?",
        (_RESEARCH_COMPLETION_BASELINE_MIGRATION_KEY,),
    ).fetchone()
    if marker is not None:
        return

    # Completed runs that predate this notification feature must not look newly pending after
    # upgrade. Existing rows, including failed attempts awaiting retry, remain untouched.
    conn.execute(
        """
        INSERT OR IGNORE INTO research_completion_notifications (
            run_id,
            attempted_at,
            sent_at
        )
        SELECT id, completed_at, completed_at
        FROM research_runs
        WHERE status = 'completed'
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO app_state (key, value) VALUES (?, '1')",
        (_RESEARCH_COMPLETION_BASELINE_MIGRATION_KEY,),
    )


def _derive_stable_shopping_id(external_id: str) -> str | None:
    """The stable product id embedded in a legacy "<product-id>:<price>" external_id, or None if
    the trailing colon-delimited suffix is not a numeric price (so the value is already stable, or
    was never in the legacy form and must be left untouched)."""
    prefix, separator, suffix = external_id.rpartition(":")
    if not separator or not prefix:
        return None
    if _LEGACY_PRICE_SUFFIX_RE.fullmatch(suffix) is None:
        return None
    return prefix


def _migrate_stable_shopping_external_ids(conn: sqlite3.Connection) -> None:
    marker = conn.execute(
        "SELECT value FROM app_state WHERE key = ?",
        (_STABLE_SHOPPING_ID_MIGRATION_KEY,)).fetchone()
    if marker is not None:
        return

    rows = conn.execute(
        "SELECT items.id AS id, items.source_id AS source_id, "
        "items.external_id AS external_id, items.fetched_at AS fetched_at "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "WHERE sources.type IN ('shopify_collection', 'land_sea_collection') "
        "ORDER BY items.id").fetchall()

    groups: dict[tuple[int, str], list[dict]] = {}
    for row in rows:
        stable_id = _derive_stable_shopping_id(row["external_id"])
        if stable_id is None:
            continue
        groups.setdefault((row["source_id"], stable_id), []).append(
            {
                "id": row["id"],
                "fetched_at": row["fetched_at"],
                "external_id": row["external_id"],
            })

    for (source_id, stable_id), members in groups.items():
        # A row that already holds the bare stable id (e.g. from a partially-run migration or a
        # post-switch fetch) is part of the same logical listing and must be considered for
        # survivorship AND freed if it loses, so the survivor can claim that exact id.
        collision = conn.execute(
            "SELECT id, fetched_at, external_id FROM items "
            "WHERE source_id = ? AND external_id = ?",
            (source_id, stable_id)).fetchone()
        candidates = list(members)
        if collision is not None:
            candidates.append(
                {
                    "id": collision["id"],
                    "fetched_at": collision["fetched_at"],
                    "external_id": collision["external_id"],
                })

        survivor = max(candidates, key=lambda row: ((row["fetched_at"] or ""), row["id"]))

        for candidate in candidates:
            if candidate["id"] == survivor["id"]:
                continue
            if candidate["external_id"] == stable_id:
                # Free the exact-stable-id slot before the survivor claims it. The sentinel has no
                # colon-delimited price, so a rerun never re-derives it back into this group.
                conn.execute(
                    "UPDATE items SET external_id = ?, "
                    "superseded_at = COALESCE(superseded_at, "
                    "strftime('%Y-%m-%dT%H:%M:%S', 'now')), "
                    "last_seen_at = COALESCE(last_seen_at, fetched_at) WHERE id = ?",
                    (f"{stable_id}#superseded-{candidate['id']}", candidate["id"]))
            else:
                conn.execute(
                    "UPDATE items SET superseded_at = COALESCE(superseded_at, "
                    "strftime('%Y-%m-%dT%H:%M:%S', 'now')), "
                    "last_seen_at = COALESCE(last_seen_at, fetched_at) WHERE id = ?",
                    (candidate["id"],))

        conn.execute(
            "UPDATE items SET external_id = ?, "
            "last_seen_at = COALESCE(last_seen_at, fetched_at) WHERE id = ?",
            (stable_id, survivor["id"]))

    conn.execute(
        "INSERT OR IGNORE INTO app_state (key, value) VALUES (?, '1')",
        (_STABLE_SHOPPING_ID_MIGRATION_KEY,))


def _migrate_email_group_monitor_policies(conn: sqlite3.Connection) -> None:
    """Schema 9 kept the Monitor discount threshold on email_groups, where every group (even a
    news-only one) carried it. Move each threshold that still applies (above 0, with a Monitor
    member) into email_group_monitor_policies, then drop the column.

    The new version is stamped in the same transaction as the drop. Otherwise a migration killed
    in between would leave a file that still says schema 9: rolled back to that release, its code
    would accept the file and then fail on the missing column."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(email_groups)")}
    if "minimum_discount_percent" not in columns:
        return
    with write_transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO email_group_monitor_policies "
            "(email_group_id, minimum_discount_percent) "
            "SELECT email_groups.id, email_groups.minimum_discount_percent FROM email_groups "
            "WHERE email_groups.minimum_discount_percent > 0 AND EXISTS ("
            "SELECT 1 FROM email_group_channels "
            "JOIN channels ON channels.id = email_group_channels.channel_id "
            "WHERE email_group_channels.email_group_id = email_groups.id "
            "AND channels.kind = 'monitor')"
        )
        conn.execute("ALTER TABLE email_groups DROP COLUMN minimum_discount_percent")
        _stamp_schema_version(conn, _MONITOR_POLICY_SCHEMA_VERSION)


def _reconcile_schema(conn: sqlite3.Connection) -> None:
    """Idempotently bring any database, fresh or legacy, to the current shape. Only ever run
    through init_schema(), which skips it once the file is already at SCHEMA_VERSION."""
    conn.executescript(_SCHEMA_PATH.read_text())
    for table, column, column_type in _COLUMNS_TO_ENSURE:
        _ensure_column(conn, table, column, column_type)
    for index_name, index_definition in _INDEXES_TO_ENSURE:
        _ensure_index(conn, index_name, index_definition)
    # Existing receipt rows may legitimately have NULL after the additive column migration.
    # New rows never may: a trigger can enforce that distinction without rebuilding the table.
    conn.execute(_CIVIC_RECEIPT_PAYLOAD_TRIGGER)
    _migrate_channels_kind_to_tracker(conn)
    _migrate_civic_capacity_deferral_destinations(conn)
    _migrate_civic_ai_revisions(conn)
    _migrate_channel_digest_watermarks(conn)
    _migrate_default_email_group(conn)
    _migrate_research_completion_notification_baseline(conn)
    _migrate_stable_shopping_external_ids(conn)
    _migrate_email_group_monitor_policies(conn)
    conn.execute(
        "UPDATE deep_reads SET result_completed_at = completed_at "
        "WHERE status = 'ready' AND result_json IS NOT NULL AND result_completed_at IS NULL"
    )
    conn.commit()


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _stored_compatible_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = ?", (_COMPATIBLE_VERSION_KEY,)).fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row[0]) if row is not None and row[0] is not None else 0


def _stamp_schema_version(conn: sqlite3.Connection, version: int) -> None:
    """Record the version the file is now at, and the oldest code that may still use it. Call it
    inside the write transaction that makes the file unusable for older code."""
    compatible = max(COMPATIBLE_SCHEMA_VERSION, _stored_compatible_version(conn))
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_COMPATIBLE_VERSION_KEY, str(compatible)),
    )
    conn.execute(f"PRAGMA user_version = {int(version)}")


def _needs_migration(conn: sqlite3.Connection) -> bool:
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        required = _stored_compatible_version(conn)
        if required > SCHEMA_VERSION:
            raise SchemaTooNewError(
                f"database schema version {current} requires code at schema version "
                f"{required} or newer, but this build is at {SCHEMA_VERSION}. Deploy a newer "
                "image, or restore a backup taken before the upgrade."
            )
    # A newer, backward-compatible file is used as it is; its version is never lowered.
    return current < SCHEMA_VERSION


def init_schema(conn: sqlite3.Connection) -> None:
    """Bring the database to SCHEMA_VERSION. Safe to call on every process start: a file that is
    already current costs one PRAGMA read. Raises SchemaTooNewError, without writing anything,
    when a newer release has migrated the file past what this code can safely use."""
    if not _needs_migration(conn):
        return
    with _exclusive_setup(conn):
        # Another process may have migrated the file while this one waited for the lock.
        if not _needs_migration(conn):
            return
        _reconcile_schema(conn)
        with write_transaction(conn):
            _stamp_schema_version(conn, SCHEMA_VERSION)
