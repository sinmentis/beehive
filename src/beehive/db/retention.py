"""What Beehive stops keeping once it has no use any more: the undo copies of admin actions whose
undo window is over, the per-item snapshots of rule jobs that ended long ago, and expired sign-in
sessions. The records themselves stay: an action keeps its place in the admin's log and a rule job
its counts and outcome.

Everything goes in small batches with a pause after each, because the other processes share the
database's one write lock. SQLite reuses the freed space; the file itself does not shrink."""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from beehive.db.connection import write_transaction

RANKING_ITEMS_KEPT = timedelta(days=30)
_BATCH_ROWS = 200
_BATCH_PAUSE_SECONDS = 0.05


@dataclass(frozen=True)
class Pruned:
    undo_copies: int
    ranking_items: int
    sessions: int


def _in_batches(
    conn: sqlite3.Connection, sql: str, params: tuple, *, rows: int, pause: Callable[[float], None]
) -> int:
    """Runs `sql`, whose last parameter limits it to `rows` rows, until it changes nothing."""
    total = 0
    while True:
        with write_transaction(conn):
            changed = conn.execute(sql, (*params, rows)).rowcount
        total += changed
        if changed < rows:
            return total
        pause(_BATCH_PAUSE_SECONDS)


def prune(
    conn: sqlite3.Connection, now: datetime, *, pause: Callable[[float], None] = time.sleep
) -> Pruned:
    """Removes everything past its retention period. Safe to stop at any point and run again."""
    return Pruned(
        # One at a time: a single copy can hold a whole Channel.
        undo_copies=_in_batches(
            conn,
            "UPDATE admin_actions SET undo_payload = NULL WHERE id IN ("
            "SELECT id FROM admin_actions "
            "WHERE undo_payload IS NOT NULL AND undo_expires_at <= ? LIMIT ?)",
            (now.isoformat(),), rows=1, pause=pause),
        ranking_items=_in_batches(
            conn,
            "DELETE FROM ranking_request_items WHERE rowid IN ("
            "SELECT entry.rowid FROM ranking_requests AS request "
            "JOIN ranking_request_items AS entry ON entry.request_id = request.id "
            "WHERE request.status IN ('completed', 'failed', 'cancelled') "
            "AND request.finished_at <= ? LIMIT ?)",
            ((now - RANKING_ITEMS_KEPT).isoformat(),), rows=_BATCH_ROWS, pause=pause),
        sessions=_in_batches(
            conn,
            "DELETE FROM sessions WHERE rowid IN ("
            "SELECT rowid FROM sessions WHERE expires_at <= ? LIMIT ?)",
            (now.isoformat(),), rows=_BATCH_ROWS, pause=pause),
    )
