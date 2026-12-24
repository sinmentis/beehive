"""Schema versioning: init_schema() is gated on PRAGMA user_version, so it must stamp fresh and
legacy files, skip current ones, accept a newer file that declares itself compatible, and refuse a
newer file that does not. The fingerprint test is what keeps the gate honest: a schema change
without a SCHEMA_VERSION bump would leave every already-versioned database (production included)
on the old shape, because init_schema skips the reconcile once user_version matches."""
from __future__ import annotations

import hashlib
import itertools
import multiprocessing
import shutil
import sqlite3
import threading

import pytest

from beehive.db.connection import (
    COMPATIBLE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    BeehiveConnection,
    SchemaTooNewError,
    _exclusive_setup,
    connect,
    init_schema,
    schema_version,
)

# Fingerprint of a fresh database at each SCHEMA_VERSION. When the test below fails: bump
# SCHEMA_VERSION in db/connection.py and add the new fingerprint as a new entry. Never edit an
# existing entry -- a released version's shape is fixed.
_FINGERPRINTS = {
    1: "a96625c34c919e76d390bc58d9b0023eff8ef6ce0cab3bc58a95823c07ee9380",
    2: "a575cdcd7a913bcbf512b2b01595fb096cc45c24a814dacaf5affb4645e310f6",
    3: "29cf7c0842653dda73c9341eb37fc2e347f88702843645fc779debc5c9d2a750",
    4: "db77e1552a75aa61e515ae2a71faca130d39293271adac067d8300ce30f93d2d",
    5: "16c1cda6559fc9703e6607aa2bf83757204fc60629d6e539ae4ce478d76693bd",
    6: "05f544b1e62d427055a97ead3759cc35cb54037483392a39c30bb1d18519290c",
    7: "e3b8fbd4fed14bcb06e6bfb201fc0c9dcdf016a479d9c94d2ad4f94fd52c10de",
    8: "b580791410dfe47a1c26b6b04777d4b1f984662efd02bf0eb39031b4e74a273f",
    9: "7ec8f3b2f484860a4a3f45c3049ba549a657a97088591d592da11d5a7c5522b8",
    10: "8be0eefa68564ff9f760b453cb57555be857b291e385f9adb73cabc3bf4e35e3",
    11: "b79ab6c0bd792579196f674e1ef9aaaef304a5f0dccbdb816369b48bf467d8fe",
}


def _fingerprint(conn) -> str:
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    digest = hashlib.sha256()
    for kind, name, sql in rows:
        digest.update(f"{kind}\0{name}\0{' '.join(sql.split())}\n".encode())
    return digest.hexdigest()


def _compatible_version(conn) -> int:
    row = conn.execute(
        "SELECT value FROM app_state WHERE key = 'schema_compatible_version'").fetchone()
    return int(row["value"])


@pytest.fixture
def conn(tmp_path):
    connection = connect(str(tmp_path / "test.db"))
    yield connection
    connection.close()


def test_schema_changes_come_with_a_version_bump(conn):
    init_schema(conn)
    assert SCHEMA_VERSION in _FINGERPRINTS, (
        f"SCHEMA_VERSION {SCHEMA_VERSION} has no recorded fingerprint; add "
        f"{_fingerprint(conn)!r} to _FINGERPRINTS"
    )
    assert _fingerprint(conn) == _FINGERPRINTS[SCHEMA_VERSION], (
        "The schema changed without a SCHEMA_VERSION bump. Bump SCHEMA_VERSION in "
        f"db/connection.py and record {_fingerprint(conn)!r} as its fingerprint."
    )


def test_fresh_database_is_stamped_with_the_current_version(conn):
    init_schema(conn)
    assert schema_version(conn) == SCHEMA_VERSION
    assert _compatible_version(conn) == COMPATIBLE_SCHEMA_VERSION


def test_unversioned_legacy_database_is_upgraded_and_keeps_its_data(conn):
    init_schema(conn)
    conn.execute("INSERT INTO channels (name, profile) VALUES ('Legacy', '')")
    conn.execute("DELETE FROM app_state WHERE key = 'schema_compatible_version'")
    conn.execute("PRAGMA user_version = 0")
    conn.commit()

    init_schema(conn)

    assert schema_version(conn) == SCHEMA_VERSION
    assert conn.execute("SELECT name FROM channels").fetchone()["name"] == "Legacy"


def test_current_database_skips_the_reconcile(conn):
    init_schema(conn)
    # A reconcile would recreate this table from schema.sql; skipping it leaves it absent.
    conn.execute("DROP TABLE votes")
    conn.commit()

    init_schema(conn)

    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'votes'"
    ).fetchone() is None


def _make_schema_9(conn) -> None:
    """A database as release 1.3 left it, with a threshold on three groups."""
    init_schema(conn)
    conn.execute("DROP TABLE email_group_monitor_policies")
    conn.execute(
        "ALTER TABLE email_groups ADD COLUMN minimum_discount_percent INTEGER NOT NULL DEFAULT 0 "
        "CHECK (minimum_discount_percent BETWEEN 0 AND 100)"
    )
    conn.execute("INSERT INTO channels (name, profile, kind) VALUES ('Store', '', 'monitor')")
    conn.execute("INSERT INTO channels (name, profile, kind) VALUES ('News', '', 'editorial')")
    conn.execute(
        "INSERT INTO email_groups (name, minimum_discount_percent, subject_template) "
        "VALUES ('Deals', 30, 'Saved subject'), ('Daily', 40, ''), ('Off', 0, '')"
    )
    conn.execute(
        "INSERT INTO email_group_channels (email_group_id, channel_id) "
        "SELECT g.id, c.id FROM email_groups g, channels c "
        "WHERE (g.name, c.name) IN (VALUES ('Deals', 'Store'), ('Daily', 'News'))"
    )
    conn.execute("DELETE FROM app_state WHERE key = 'schema_compatible_version'")
    conn.execute("PRAGMA user_version = 9")
    conn.commit()


def test_upgrade_moves_discount_threshold_into_monitor_policy(conn):
    """Schema 9 stored the threshold on every group. Schema 10 keeps it only where a Monitor
    channel can use it, and drops the column so no news-only group carries it again."""
    _make_schema_9(conn)

    init_schema(conn)

    columns = {row[1] for row in conn.execute("PRAGMA table_info(email_groups)")}
    assert "minimum_discount_percent" not in columns
    policies = dict(conn.execute(
        "SELECT g.name, p.minimum_discount_percent FROM email_group_monitor_policies p "
        "JOIN email_groups g ON g.id = p.email_group_id"
    ).fetchall())
    assert policies == {"Deals": 30}
    assert conn.execute(
        "SELECT subject_template FROM email_groups WHERE name = 'Deals'"
    ).fetchone()[0] == "Saved subject"


@pytest.mark.parametrize("old_version", [0, 5])
def test_upgrade_adds_setup_and_ranking_without_changing_existing_channels(conn, old_version):
    init_schema(conn)
    conn.execute("INSERT INTO channels (name, profile) VALUES ('Existing', 'Saved rules')")
    conn.execute("INSERT INTO sources (channel_id, type) VALUES (1, 'rss')")
    conn.execute("INSERT INTO items (source_id, external_id, title, url, ai_score, is_read) "
                 "VALUES (1, 'old', 'Kept item', 'https://example.com', 81, 1)")
    conn.execute("DROP TABLE ranking_request_items")
    conn.execute("DROP TABLE ranking_requests")
    conn.execute("ALTER TABLE channels DROP COLUMN setup_stage")
    conn.execute(f"PRAGMA user_version = {old_version}")
    conn.commit()

    init_schema(conn)

    channel = dict(conn.execute("SELECT * FROM channels").fetchone())
    assert channel["setup_stage"] is None
    assert channel["profile"] == "Saved rules"
    item = dict(conn.execute("SELECT * FROM items").fetchone())
    assert (item["id"], item["ai_score"], item["is_read"]) == (1, 81, 1)
    assert conn.execute("SELECT COUNT(*) FROM ranking_requests").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM ranking_request_items").fetchone()[0] == 0
    assert schema_version(conn) == SCHEMA_VERSION
    assert _compatible_version(conn) == COMPATIBLE_SCHEMA_VERSION
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE channels SET setup_stage = 'invalid'")
    conn.rollback()


def test_newer_but_compatible_database_is_used_without_downgrading(conn):
    init_schema(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()

    init_schema(conn)

    assert schema_version(conn) == SCHEMA_VERSION + 1


def test_upgrade_preserves_the_successful_brief_and_its_generation_time(conn):
    init_schema(conn)
    conn.execute("INSERT INTO channels (name) VALUES ('Existing')")
    conn.execute("INSERT INTO sources (channel_id,type) VALUES (1,'rss_feed')")
    conn.execute("INSERT INTO items (source_id,external_id,title,url) "
                 "VALUES (1,'old','Kept item','https://example.com')")
    conn.execute(
        "INSERT INTO deep_reads (item_id,status,requested_at,completed_at,result_json,language_code) "
        "VALUES (1,'ready','2026-07-01T00:00:00+00:00','2026-07-01T00:01:00+00:00',"
        "'{\"summary\":\"kept\"}','en')"
    )
    conn.execute("ALTER TABLE deep_reads DROP COLUMN result_completed_at")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()

    init_schema(conn)

    row = conn.execute("SELECT * FROM deep_reads WHERE item_id=1").fetchone()
    assert row["result_json"] == '{"summary":"kept"}'
    assert row["language_code"] == "en"
    assert row["result_completed_at"] == row["completed_at"] == "2026-07-01T00:01:00+00:00"
    assert schema_version(conn) == SCHEMA_VERSION
    assert _compatible_version(conn) == COMPATIBLE_SCHEMA_VERSION


def test_newer_incompatible_database_is_refused_without_writing(conn):
    init_schema(conn)
    conn.execute(
        "UPDATE app_state SET value = ? WHERE key = 'schema_compatible_version'",
        (str(SCHEMA_VERSION + 1),),
    )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    changes_before = conn.total_changes

    with pytest.raises(SchemaTooNewError, match="requires code at schema version"):
        init_schema(conn)

    assert conn.total_changes == changes_before
    assert schema_version(conn) == SCHEMA_VERSION + 1


class _Killed(BaseException):
    """The process dies here."""


class _DyingConnection(BeehiveConnection):
    """Runs a given number of statements and commits, then dies."""

    steps_left: int | None = None

    def _step(self) -> None:
        if self.steps_left is None:
            return
        if self.steps_left == 0:
            raise _Killed
        self.steps_left -= 1

    def execute(self, *args):
        self._step()
        return super().execute(*args)

    def executescript(self, *args):
        self._step()
        return super().executescript(*args)

    def commit(self):
        self._step()
        super().commit()


def test_a_killed_upgrade_never_leaves_a_file_schema_9_code_would_accept(tmp_path, monkeypatch):
    original = str(tmp_path / "v9.db")
    conn = connect(original)
    _make_schema_9(conn)
    conn.close()
    monkeypatch.setattr("beehive.db.connection.BeehiveConnection", _DyingConnection)

    dropped_early = 0
    for steps in itertools.count():
        path = str(tmp_path / "copy.db")
        shutil.copy(original, path)
        conn = connect(path)
        conn.steps_left = steps
        try:
            init_schema(conn)
        except _Killed:
            finished = False
        else:
            finished = True
        conn.close()

        conn = sqlite3.connect(path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(email_groups)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if "minimum_discount_percent" not in columns:
            # Schema 9 code refuses a file with a higher version and compatible version.
            assert version > 9, f"killed after {steps} steps"
            assert int(conn.execute(
                "SELECT value FROM app_state WHERE key = 'schema_compatible_version'"
            ).fetchone()[0]) == COMPATIBLE_SCHEMA_VERSION
            dropped_early += not finished
        conn.close()
        # Whatever the kill left behind, the next start finishes the upgrade.
        conn = connect(path)
        init_schema(conn)
        assert schema_version(conn) == SCHEMA_VERSION
        conn.close()
        if finished:
            break

    assert dropped_early  # some kill points do lie between the drop and the end of the upgrade


# ---------------------------------------------------------------------------
# Several processes starting together
# ---------------------------------------------------------------------------


def _start_on_each(paths, barrier, errors) -> None:
    for path in paths:
        barrier.wait(timeout=30)
        try:
            connection = connect(path)
            init_schema(connection)
            connection.close()
        except Exception as exc:  # noqa: BLE001 -- reported to the test
            errors.put(f"{type(exc).__name__}: {exc}")
    errors.put(None)


def test_processes_starting_together_on_a_new_or_old_database_all_succeed(tmp_path):
    paths = [str(tmp_path / f"{n}.db") for n in range(12)]
    for path in paths[6:]:
        old = connect(path)
        init_schema(old)
        old.execute("ALTER TABLE items DROP COLUMN ranking_failures")
        old.execute("ALTER TABLE deep_reads DROP COLUMN attempt_count")
        old.execute("PRAGMA user_version = 10")
        old.commit()
        old.close()
    context = multiprocessing.get_context("spawn")
    barrier, errors = context.Barrier(3), context.Queue()
    processes = [
        context.Process(target=_start_on_each, args=(paths, barrier, errors)) for _ in range(3)
    ]
    for process in processes:
        process.start()
    reported = [errors.get(timeout=60) for _ in processes]
    while reported.count(None) < len(processes):
        reported.append(errors.get(timeout=60))
    for process in processes:
        process.join(timeout=30)

    assert [error for error in reported if error is not None] == []
    for path in paths:
        connection = connect(path)
        assert schema_version(connection) == SCHEMA_VERSION
        connection.close()


def test_a_current_database_needs_no_setup_lock(tmp_path):
    path = tmp_path / "current.db"
    first = connect(str(path))
    init_schema(first)
    lock = tmp_path / "current.db.setup.lock"
    lock.unlink()

    second = connect(str(path))
    init_schema(second)

    assert not lock.exists()


def test_the_process_holding_the_setup_lock_can_open_more_connections(tmp_path):
    path = str(tmp_path / "new.db")
    done = threading.Event()

    def open_nested():
        outer = sqlite3.connect(path)
        with _exclusive_setup(outer):
            init_schema(connect(path))
        done.set()

    threading.Thread(target=open_nested, daemon=True).start()
    assert done.wait(timeout=20)


def test_a_setup_lock_that_cannot_be_created_does_not_stop_the_start(tmp_path):
    (tmp_path / "test.db.setup.lock").mkdir()

    connection = connect(str(tmp_path / "test.db"))
    init_schema(connection)

    assert schema_version(connection) == SCHEMA_VERSION


def test_a_file_system_without_locks_does_not_stop_the_start(tmp_path, monkeypatch):
    def refuse(*args):
        raise OSError("no locks available")

    monkeypatch.setattr("beehive.db.connection.fcntl.flock", refuse)

    connection = connect(str(tmp_path / "test.db"))
    init_schema(connection)

    assert schema_version(connection) == SCHEMA_VERSION


def test_a_database_that_cannot_be_opened_is_reported_at_once(tmp_path, monkeypatch):
    def no_waiting(seconds):
        raise AssertionError("waiting does not make a missing volume appear")

    monkeypatch.setattr("beehive.db.connection.time.sleep", no_waiting)

    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        connect(str(tmp_path / "missing" / "test.db"))
