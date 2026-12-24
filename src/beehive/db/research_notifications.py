from __future__ import annotations

import sqlite3

# Emails tried for one completed run before it is left alone.
MAX_COMPLETION_EMAIL_ATTEMPTS = 3


def list_pending_completion_notifications(
    conn: sqlite3.Connection,
    *,
    completed_after: str | None = None,
    limit: int = 25,
) -> list[dict]:
    """Completed runs whose email was not sent and may still be tried, oldest first."""
    rows = conn.execute(
        """
        SELECT
            research_runs.id AS run_id,
            research_runs.session_id,
            research_runs.completed_at,
            research_sessions.question
        FROM research_runs
        JOIN research_sessions ON research_sessions.id = research_runs.session_id
        LEFT JOIN research_completion_notifications
            ON research_completion_notifications.run_id = research_runs.id
        WHERE research_runs.status = 'completed'
          AND research_completion_notifications.sent_at IS NULL
          AND COALESCE(research_completion_notifications.attempt_count, 0) < ?
          AND (? IS NULL OR research_runs.completed_at >= ?)
        ORDER BY research_runs.completed_at, research_runs.id
        LIMIT ?
        """,
        (MAX_COMPLETION_EMAIL_ATTEMPTS, completed_after, completed_after, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def mark_completion_notification_attempted(
    conn: sqlite3.Connection,
    run_id: int,
    attempted_at: str,
) -> int:
    """Counts one attempt before the email is sent. Returns how many there have been."""
    attempt_count = conn.execute(
        """
        INSERT INTO research_completion_notifications (run_id, attempted_at, attempt_count)
        VALUES (?, ?, 1)
        ON CONFLICT(run_id) DO UPDATE
        SET attempted_at = excluded.attempted_at,
            attempt_count = attempt_count + 1
        RETURNING attempt_count
        """,
        (run_id, attempted_at),
    ).fetchone()[0]
    conn.commit()
    return attempt_count


def mark_completion_notification_sent(
    conn: sqlite3.Connection,
    run_id: int,
    sent_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO research_completion_notifications (run_id, attempted_at, sent_at)
        VALUES (?, ?, ?)
        ON CONFLICT(run_id) DO UPDATE
        SET attempted_at = excluded.attempted_at,
            sent_at = excluded.sent_at
        """,
        (run_id, sent_at, sent_at),
    )
    conn.commit()
