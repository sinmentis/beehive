"""Records every admin login attempt (success and failure) for the forensic audit log (spec
section 7) and feeds auth/rate_limit.py's lockout check. success is stored as 0/1 (SQLite has no
native boolean)."""
from __future__ import annotations

import sqlite3

from beehive.db.connection import commit_unless_nested


def record_attempt(conn: sqlite3.Connection, ip: str | None, country: str | None,
                   success: bool, attempted_at: str) -> int:
    cursor = conn.execute(
        "INSERT INTO admin_login_attempts (ip, country, success, attempted_at) "
        "VALUES (?, ?, ?, ?)",
        (ip, country, int(success), attempted_at))
    commit_unless_nested(conn)
    return int(cursor.lastrowid)


def mark_attempt_succeeded(conn: sqlite3.Connection, attempt_id: int) -> None:
    conn.execute("UPDATE admin_login_attempts SET success = 1 WHERE id = ?", (attempt_id,))
    conn.commit()


def count_recent_failures(conn: sqlite3.Connection, ip: str, since_iso: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM admin_login_attempts "
        "WHERE ip = ? AND success = 0 AND attempted_at > ?",
        (ip, since_iso)).fetchone()
    return row[0]


def count_recent_failures_all(conn: sqlite3.Connection, since_iso: str) -> int:
    """Failures across every source address, for the global ceiling in auth/rate_limit.py -- a
    per-IP count alone is defeated by simply rotating the source address."""
    row = conn.execute(
        "SELECT COUNT(*) FROM admin_login_attempts WHERE success = 0 AND attempted_at > ?",
        (since_iso,)).fetchone()
    return row[0]


def get_most_recent_attempt(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT * FROM admin_login_attempts ORDER BY attempted_at DESC, id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None
