"""Periodic digest emails are organized into custom groups (see schema.sql's email_groups /
email_group_channels tables) instead of a single fixed once-daily send. Each group owns its own
recipient, subject template, and send cadence; a Channel (editorial or monitor, either kind)
belongs to at most one group at a time. assign_channel() is therefore always a *move*: it drops
any previous membership row before inserting the new one, mirroring the DB-level guarantee from
email_group_channels.channel_id being UNIQUE.

A group carries no content rules of its own. Rules that only fit one Channel kind are typed
policies (today only the Monitor discount threshold, email_group_monitor_policies) that apply to
that kind's members and exist only while the group has such members."""
from __future__ import annotations

import sqlite3

from beehive.db.connection import commit_unless_nested


def create_email_group(conn: sqlite3.Connection, name: str, subject_template: str = "",
                        recipient_email: str | None = None,
                        send_interval_hours: int = 24, *,
                        schedule_mode: str = "interval",
                        schedule_timezone: str = "Pacific/Auckland",
                        schedule_time: str = "09:00",
                        schedule_weekdays: str = "0,1,2,3,4,5,6") -> int:
    cur = conn.execute(
        """
        INSERT INTO email_groups (
            name, subject_template, recipient_email, send_interval_hours,
            schedule_mode, schedule_timezone, schedule_time, schedule_weekdays
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            name,
            subject_template,
            recipient_email or None,
            send_interval_hours,
            schedule_mode,
            schedule_timezone,
            schedule_time,
            schedule_weekdays,
        ),
    )
    commit_unless_nested(conn)
    return cur.lastrowid


def get_email_group(conn: sqlite3.Connection, group_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM email_groups WHERE id = ?", (group_id,)).fetchone()
    return dict(row) if row else None


def list_email_groups(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM email_groups ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def update_email_group(conn: sqlite3.Connection, group_id: int, name: str,
                        subject_template: str, recipient_email: str | None,
                        send_interval_hours: int, *,
                        schedule_mode: str = "interval",
                        schedule_timezone: str = "Pacific/Auckland",
                        schedule_time: str = "09:00",
                        schedule_weekdays: str = "0,1,2,3,4,5,6") -> None:
    conn.execute(
        """
        UPDATE email_groups
        SET name = ?,
            subject_template = ?,
            recipient_email = ?,
            send_interval_hours = ?,
            schedule_mode = ?,
            schedule_timezone = ?,
            schedule_time = ?,
            schedule_weekdays = ?
        WHERE id = ?
        """,
        (
            name,
            subject_template,
            recipient_email or None,
            send_interval_hours,
            schedule_mode,
            schedule_timezone,
            schedule_time,
            schedule_weekdays,
            group_id,
        ),
    )
    commit_unless_nested(conn)


def group_has_monitor_channels(conn: sqlite3.Connection, group_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM email_group_channels "
        "JOIN channels ON channels.id = email_group_channels.channel_id "
        "WHERE email_group_channels.email_group_id = ? AND channels.kind = 'monitor' LIMIT 1",
        (group_id,),
    ).fetchone() is not None


def get_monitor_minimum_discount(conn: sqlite3.Connection, group_id: int) -> int | None:
    """The group's Monitor discount threshold, or None when no threshold applies."""
    row = conn.execute(
        "SELECT minimum_discount_percent FROM email_group_monitor_policies "
        "WHERE email_group_id = ?",
        (group_id,),
    ).fetchone()
    return int(row[0]) if row else None


def set_monitor_minimum_discount(
    conn: sqlite3.Connection, group_id: int, minimum_discount_percent: int | None,
) -> None:
    """Set or clear (None or 0) the group's Monitor discount threshold. Raises ValueError for a
    value outside 0..100, or for a threshold on a group with no Monitor Channel, where it could
    never apply."""
    if minimum_discount_percent is not None and (
        type(minimum_discount_percent) is not int or not 0 <= minimum_discount_percent <= 100
    ):
        raise ValueError("minimum_discount_percent must be an integer between 0 and 100")
    if not minimum_discount_percent:
        conn.execute(
            "DELETE FROM email_group_monitor_policies WHERE email_group_id = ?", (group_id,))
        commit_unless_nested(conn)
        return
    if not group_has_monitor_channels(conn, group_id):
        raise ValueError("minimum_discount_percent needs a Monitor channel in the group")
    conn.execute(
        "INSERT INTO email_group_monitor_policies (email_group_id, minimum_discount_percent) "
        "VALUES (?, ?) ON CONFLICT(email_group_id) DO UPDATE "
        "SET minimum_discount_percent = excluded.minimum_discount_percent",
        (group_id, minimum_discount_percent),
    )
    commit_unless_nested(conn)


def delete_email_group(conn: sqlite3.Connection, group_id: int) -> None:
    conn.execute("DELETE FROM email_groups WHERE id = ?", (group_id,))
    conn.commit()


def assign_channel(conn: sqlite3.Connection, group_id: int, channel_id: int) -> None:
    """Moves channel_id into group_id, leaving whatever group (if any) it previously belonged
    to -- a Channel is only ever a member of one group at a time. A Channel already in the group
    is left alone: taking its membership out and putting it back would drop the discount policy
    of a group whose only Monitor Channel it is (see the schema trigger)."""
    if conn.execute(
        "SELECT 1 FROM email_group_channels WHERE email_group_id = ? AND channel_id = ?",
        (group_id, channel_id),
    ).fetchone() is not None:
        return
    conn.execute("DELETE FROM email_group_channels WHERE channel_id = ?", (channel_id,))
    conn.execute(
        "INSERT INTO email_group_channels (email_group_id, channel_id) VALUES (?, ?)",
        (group_id, channel_id))
    commit_unless_nested(conn)


def unassign_channel(conn: sqlite3.Connection, channel_id: int) -> None:
    conn.execute("DELETE FROM email_group_channels WHERE channel_id = ?", (channel_id,))
    commit_unless_nested(conn)


def list_member_channels(conn: sqlite3.Connection, group_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT channels.* FROM channels "
        "JOIN email_group_channels ON email_group_channels.channel_id = channels.id "
        "WHERE email_group_channels.email_group_id = ? ORDER BY channels.id",
        (group_id,)).fetchall()
    return [dict(r) for r in rows]


def get_channel_group(conn: sqlite3.Connection, channel_id: int) -> dict | None:
    row = conn.execute(
        "SELECT email_groups.* FROM email_groups "
        "JOIN email_group_channels ON email_group_channels.email_group_id = email_groups.id "
        "WHERE email_group_channels.channel_id = ?",
        (channel_id,)).fetchone()
    return dict(row) if row else None


def mark_sent(conn: sqlite3.Connection, group_id: int, sent_at: str) -> None:
    conn.execute(
        """
        UPDATE email_groups
        SET last_sent_at = ?,
            last_checked_at = ?,
            last_error = NULL,
            last_error_at = NULL,
            send_attempts = 0
        WHERE id = ?
        """,
        (sent_at, sent_at, group_id),
    )
    commit_unless_nested(conn)


def mark_checked(conn: sqlite3.Connection, group_id: int, checked_at: str) -> None:
    conn.execute(
        """
        UPDATE email_groups
        SET last_checked_at = ?,
            last_error = NULL,
            last_error_at = NULL,
            send_attempts = 0
        WHERE id = ?
        """,
        (checked_at, group_id),
    )
    commit_unless_nested(conn)


def record_send_attempt(conn: sqlite3.Connection, group_id: int) -> int:
    """Count one more send attempt for the due slot and commit it before the send starts, so an
    attempt the jobs worker kills mid-send is still counted. Returns the new count."""
    row = conn.execute(
        "UPDATE email_groups SET send_attempts = send_attempts + 1 WHERE id = ? "
        "RETURNING send_attempts",
        (group_id,),
    ).fetchone()
    conn.commit()
    return int(row[0]) if row else 0


def mark_abandoned(
    conn: sqlite3.Connection,
    group_id: int,
    *,
    checked_at: str,
    error: str,
) -> None:
    """Give up on the due slot: advance last_checked_at so the group waits for its next slot, and
    keep the error so the admin pages show the alert. Undelivered events stay pending for the next
    email."""
    conn.execute(
        """
        UPDATE email_groups
        SET last_checked_at = ?,
            last_error = ?,
            last_error_at = ?,
            send_attempts = 0
        WHERE id = ?
        """,
        (checked_at, error, checked_at, group_id),
    )
    conn.commit()


def mark_error(
    conn: sqlite3.Connection,
    group_id: int,
    *,
    error: str,
    failed_at: str,
) -> None:
    conn.execute(
        """
        UPDATE email_groups
        SET last_error = ?, last_error_at = ?
        WHERE id = ?
        """,
        (error, failed_at, group_id),
    )
    conn.commit()
