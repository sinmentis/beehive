from __future__ import annotations

import json
import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any

from beehive.db.connection import commit_unless_nested, write_transaction
from beehive.db.email_groups import group_has_monitor_channels
from beehive.db.sources import reset_fetch_state_by_channel

_UNDO_WINDOW = timedelta(days=7)
_ITEM_TABLES = (
    "votes",
    "deep_reads",
    "auction_watches",
    "item_events",
    "summary_rewrite_log",
)
# What reset_fetch_state_by_channel clears, and so all that undoing a clear puts back on a Source.
_FETCH_STATE_COLUMNS = (
    "last_fetch_at",
    "last_fetch_error",
    "last_fetch_raw_count",
    "last_fetch_new_count",
    "last_attempt_at",
    "last_fetch_status",
    "last_scheduled_slot_at",
    "last_scheduled_error_at",
    "consecutive_failures",
    "last_fetch_error_kind",
    "retire_hold_at",
    "retire_hold_count",
)
# The saved brief of a deep read, which outlives a newer attempt that has not finished one.
_DEEP_READ_RESULT_COLUMNS = (
    "result_json",
    "language_code",
    "warning_code",
    "result_completed_at",
)


class UndoRefusedError(ValueError):
    """An Undo that cannot run. `code` names the reason for the admin page."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rows(
    conn: sqlite3.Connection,
    table: str,
    where: str,
    params: tuple[Any, ...],
) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(f"SELECT * FROM {table} WHERE {where}", params)
    ]


def _item_snapshot(
    conn: sqlite3.Connection,
    source_ids: list[int],
) -> dict[str, list[dict[str, Any]]]:
    if not source_ids:
        return {"items": [], **{table: [] for table in _ITEM_TABLES}}
    placeholders = ", ".join("?" for _ in source_ids)
    where = f"source_id IN ({placeholders})"
    snapshot = {"items": _rows(conn, "items", where, tuple(source_ids))}
    for table in _ITEM_TABLES:
        # A subquery rather than one variable per Item: SQLite's default limit is 32,766.
        snapshot[table] = _rows(
            conn,
            table,
            f"item_id IN (SELECT id FROM items WHERE {where})",
            tuple(source_ids),
        )
    return snapshot


def _channel_snapshot(conn: sqlite3.Connection, channel_id: int) -> dict[str, Any]:
    channels = _rows(conn, "channels", "id = ?", (channel_id,))
    if not channels:
        raise ValueError("Channel not found")
    sources = _rows(conn, "sources", "channel_id = ?", (channel_id,))
    source_ids = [int(source["id"]) for source in sources]
    return {
        "channels": channels,
        "sources": sources,
        "email_group_channels": _rows(
            conn,
            "email_group_channels",
            "channel_id = ?",
            (channel_id,),
        ),
        # Removing a group's last Monitor channel drops that group's Monitor policy (see the
        # schema trigger), so undo needs the policy back along with the membership.
        "email_group_monitor_policies": _rows(
            conn,
            "email_group_monitor_policies",
            "email_group_id IN (SELECT email_group_id FROM email_group_channels "
            "WHERE channel_id = ?)",
            (channel_id,),
        ),
        **_item_snapshot(conn, source_ids),
    }


def _source_snapshot(conn: sqlite3.Connection, source_id: int) -> dict[str, Any]:
    sources = _rows(conn, "sources", "id = ?", (source_id,))
    if not sources:
        raise ValueError("Source not found")
    return {
        "sources": sources,
        **_item_snapshot(conn, [source_id]),
    }


def _pack(payload: dict[str, Any]) -> bytes:
    # The fastest level: this runs under the write lock, and level 6 held it twice as long for a
    # copy that is hardly smaller.
    return zlib.compress(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode(),
        level=1,
    )


def _unpack(payload: bytes) -> dict[str, Any]:
    value = json.loads(zlib.decompress(payload))
    if not isinstance(value, dict):
        raise ValueError("Invalid admin recovery payload")
    return value


def _record_action(
    conn: sqlite3.Connection,
    *,
    action_type: str,
    target_type: str,
    target_id: int | None,
    target_label: str,
    detail: dict[str, Any],
    undo_payload: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> int:
    created_at = (now or _utc_now()).astimezone(timezone.utc)
    cursor = conn.execute(
        """
        INSERT INTO admin_actions (
            action_type, target_type, target_id, target_label, detail_json,
            undo_payload, undo_expires_at, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            action_type,
            target_type,
            target_id,
            target_label,
            json.dumps(detail, separators=(",", ":"), ensure_ascii=True),
            _pack(undo_payload) if undo_payload is not None else None,
            (
                (created_at + _UNDO_WINDOW).isoformat()
                if undo_payload is not None
                else None
            ),
            created_at.isoformat(),
        ),
    )
    return int(cursor.lastrowid)


def record_admin_action(
    conn: sqlite3.Connection,
    *,
    action_type: str,
    target_type: str,
    target_id: int | None,
    target_label: str,
    detail: dict[str, Any] | None = None,
) -> int:
    action_id = _record_action(
        conn,
        action_type=action_type,
        target_type=target_type,
        target_id=target_id,
        target_label=target_label,
        detail=detail or {},
    )
    commit_unless_nested(conn)
    return action_id


def delete_channel_with_undo(
    conn: sqlite3.Connection,
    channel_id: int,
    *,
    target_label: str,
) -> int:
    # The snapshot is read under the write lock, so nothing another process writes can be
    # deleted here without also being in the undo copy.
    with write_transaction(conn):
        snapshot = _channel_snapshot(conn, channel_id)
        item_count = len(snapshot["items"])
        action_id = _record_action(
            conn,
            action_type="channel_deleted",
            target_type="channel",
            target_id=channel_id,
            target_label=target_label,
            detail={
                "sources": len(snapshot["sources"]),
                "items": item_count,
                "votes": len(snapshot["votes"]),
                "deep_reads": len(snapshot["deep_reads"]),
                "watches": len(snapshot["auction_watches"]),
                "events": len(snapshot["item_events"]),
            },
            undo_payload=snapshot,
        )
        conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
    return action_id


def delete_source_with_undo(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    target_label: str,
) -> int:
    with write_transaction(conn):
        snapshot = _source_snapshot(conn, source_id)
        action_id = _record_action(
            conn,
            action_type="source_deleted",
            target_type="source",
            target_id=source_id,
            target_label=target_label,
            detail={
                "items": len(snapshot["items"]),
                "votes": len(snapshot["votes"]),
                "deep_reads": len(snapshot["deep_reads"]),
                "watches": len(snapshot["auction_watches"]),
                "events": len(snapshot["item_events"]),
            },
            undo_payload=snapshot,
        )
        conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    return action_id


def clear_channel_with_undo(
    conn: sqlite3.Connection,
    channel_id: int,
    *,
    target_label: str,
) -> tuple[int, int]:
    with write_transaction(conn):
        snapshot = _channel_snapshot(conn, channel_id)
        payload = {
            key: value
            for key, value in snapshot.items()
            if key not in {"channels", "email_group_channels", "email_group_monitor_policies"}
        }
        item_count = len(payload["items"])
        action_id = _record_action(
            conn,
            action_type="channel_data_cleared",
            target_type="channel",
            target_id=channel_id,
            target_label=target_label,
            detail={
                "items": item_count,
                "votes": len(payload["votes"]),
                "deep_reads": len(payload["deep_reads"]),
                "watches": len(payload["auction_watches"]),
                "events": len(payload["item_events"]),
            },
            undo_payload=payload,
        )
        source_ids = [int(source["id"]) for source in payload["sources"]]
        if source_ids:
            placeholders = ", ".join("?" for _ in source_ids)
            conn.execute(
                f"DELETE FROM items WHERE source_id IN ({placeholders})",
                source_ids,
            )
        # The same reset as the non-undo path, so a column added to the fetch state (the failure
        # streak, a held retirement) can never survive a clear here. Undo puts the same columns
        # back from the snapshot above.
        reset_fetch_state_by_channel(conn, channel_id)
    return action_id, item_count


def delete_email_group_with_undo(
    conn: sqlite3.Connection,
    group_id: int,
    *,
    target_label: str,
) -> int:
    with write_transaction(conn):
        groups = _rows(conn, "email_groups", "id = ?", (group_id,))
        if not groups:
            raise ValueError("Email group not found")
        memberships = _rows(
            conn,
            "email_group_channels",
            "email_group_id = ?",
            (group_id,),
        )
        policies = _rows(
            conn,
            "email_group_monitor_policies",
            "email_group_id = ?",
            (group_id,),
        )
        action_id = _record_action(
            conn,
            action_type="email_group_deleted",
            target_type="email_group",
            target_id=group_id,
            target_label=target_label,
            detail={"channels": len(memberships)},
            undo_payload={
                "email_groups": groups,
                "email_group_channels": memberships,
                "email_group_monitor_policies": policies,
            },
        )
        conn.execute("DELETE FROM email_groups WHERE id = ?", (group_id,))
    return action_id


def list_admin_actions(
    conn: sqlite3.Connection,
    *,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """The newest actions, plus every older one that can still be undone."""
    if limit < 1:
        raise ValueError("limit must be positive")
    now_iso = _utc_now().isoformat()
    rows = conn.execute(
        """
        SELECT id, action_type, target_type, target_id, target_label, detail_json,
               undo_payload IS NOT NULL AS has_undo, undo_expires_at, undone_at,
               created_at
        FROM admin_actions
        WHERE id IN (SELECT id FROM admin_actions ORDER BY id DESC LIMIT ?)
           OR (undo_payload IS NOT NULL AND undone_at IS NULL AND undo_expires_at > ?)
        ORDER BY id DESC
        """,
        (limit, now_iso),
    ).fetchall()
    actions: list[dict[str, Any]] = []
    for row in rows:
        action = dict(row)
        action["detail"] = json.loads(action.pop("detail_json"))
        action["can_undo"] = bool(
            action.pop("has_undo")
            and action["undone_at"] is None
            and action["undo_expires_at"]
            and action["undo_expires_at"] > now_iso
        )
        actions.append(action)
    return actions


def _insert_rows(
    conn: sqlite3.Connection,
    table: str,
    rows: list[dict[str, Any]],
) -> None:
    # A payload recorded by an older release may name a column a later schema dropped (schema 10
    # moved email_groups.minimum_discount_percent into its own table); restore what still exists.
    existing = {info[1] for info in conn.execute(f"PRAGMA table_info({table})")}
    for row in rows:
        columns = [column for column in row if column in existing]
        placeholders = ", ".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
            tuple(row[column] for column in columns),
        )


def _existing_ids(conn: sqlite3.Connection, table: str) -> set[int]:
    return {int(row[0]) for row in conn.execute(f"SELECT id FROM {table}")}


def _restore_cleared_channel(
    conn: sqlite3.Connection,
    channel_id: int,
    payload: dict[str, Any],
) -> bool:
    """Put a cleared Channel's stories back without undoing what happened since.

    The clear makes the Sources due at once, so by now the same stories may have been collected
    again. The snapshot's row replaces such a copy (its id, scores and history are the ones worth
    keeping), but a vote, deep read, watch or read mark the Owner made on the copy wins over the
    snapshot's. Stories that were not in the snapshot stay.

    Only fetch bookkeeping returns to the Sources: their name, settings and pause state are never
    changed by a clear, so whatever they hold now is newer. A Source removed since the clear stays
    removed. Returns False when that left some of the snapshot out."""
    if conn.execute("SELECT 1 FROM channels WHERE id = ?", (channel_id,)).fetchone() is None:
        raise UndoRefusedError("conflict", "The channel no longer exists")
    columns = [info[1] for info in conn.execute("PRAGMA table_info(sources)")]
    current_sources = {
        int(row[0])
        for row in conn.execute("SELECT id FROM sources WHERE channel_id = ?", (channel_id,))
    }
    for source in payload["sources"]:
        restored = [
            column for column in _FETCH_STATE_COLUMNS if column in source and column in columns
        ]
        assignments = ", ".join(f"{column} = ?" for column in restored)
        conn.execute(
            f"UPDATE sources SET {assignments} WHERE id = ?",
            (*[source[column] for column in restored], source["id"]),
        )

    items = [item for item in payload["items"] if int(item["source_id"]) in current_sources]
    copies = {
        (int(row["source_id"]), row["external_id"]): dict(row)
        for source_id in current_sources
        for row in conn.execute(
            "SELECT id, source_id, external_id, is_read, opened_at FROM items "
            "WHERE source_id = ?",
            (source_id,),
        )
    }
    dependents = {
        table: {} for table in ("votes", "deep_reads", "auction_watches")
    }
    replaced: dict[int, int] = {}
    for item in items:
        copy = copies.get((int(item["source_id"]), item["external_id"]))
        if copy is None:
            continue
        replaced[int(copy["id"])] = int(item["id"])
        if copy["is_read"]:
            item["is_read"] = 1
        item["opened_at"] = copy["opened_at"] or item["opened_at"]
        for table, newer in dependents.items():
            row = conn.execute(
                f"SELECT * FROM {table} WHERE item_id = ?", (copy["id"],)
            ).fetchone()
            if row is not None:
                newer[int(item["id"])] = {**dict(row), "item_id": int(item["id"])}
    conn.executemany("DELETE FROM items WHERE id = ?", [(copy_id,) for copy_id in replaced])

    _insert_rows(conn, "items", items)
    restored_ids = {int(item["id"]) for item in items}
    for table in _ITEM_TABLES:
        rows = [row for row in payload.get(table, []) if int(row["item_id"]) in restored_ids]
        newer = dependents.get(table, {})
        if table == "deep_reads":
            for row in rows:
                kept = newer.get(int(row["item_id"]))
                if kept is not None and kept["result_json"] is None:
                    kept.update({column: row[column] for column in _DEEP_READ_RESULT_COLUMNS})
        rows = [row for row in rows if int(row["item_id"]) not in newer]
        _insert_rows(conn, table, [*rows, *newer.values()])
    return all(int(source["id"]) in current_sources for source in payload["sources"])


def _restore_memberships(
    conn: sqlite3.Connection, memberships: list[dict[str, Any]]
) -> bool:
    """Put Channels back in their Email Groups, keeping any newer arrangement: a membership whose
    group or Channel is gone, or whose Channel has joined another group since, is left out.
    Returns False when that happened."""
    groups = _existing_ids(conn, "email_groups")
    channels = _existing_ids(conn, "channels")
    enrolled = {
        int(row[0]) for row in conn.execute("SELECT channel_id FROM email_group_channels")
    }
    possible = [
        row
        for row in memberships
        if row["email_group_id"] in groups
        and row["channel_id"] in channels
        and row["channel_id"] not in enrolled
    ]
    _insert_rows(conn, "email_group_channels", possible)
    return len(possible) == len(memberships)


def _restore_monitor_policies(
    conn: sqlite3.Connection, policies: list[dict[str, Any]]
) -> bool:
    """Put back discount thresholds that can still apply. One set in the meantime (or kept in
    place by another Monitor Channel) stays as it is. Returns False when one was left out."""
    complete = True
    for policy in policies:
        if not group_has_monitor_channels(conn, policy["email_group_id"]):
            complete = False
            continue
        conn.execute(
            "INSERT OR IGNORE INTO email_group_monitor_policies "
            "(email_group_id, minimum_discount_percent) VALUES (?, ?)",
            (policy["email_group_id"], policy["minimum_discount_percent"]),
        )
    return complete


def undo_admin_action(conn: sqlite3.Connection, action_id: int) -> dict[str, Any]:
    """Undo one recorded action, all or nothing.

    Raises UndoRefusedError when the action cannot be undone (any more), and lets
    sqlite3.IntegrityError out when something newer occupies its place, such as a Channel with the
    same name. "not_restored" in the result (also kept with the action) names the parts a newer
    arrangement displaced: "sources", "group", "group_channels" or "discount"."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM admin_actions WHERE id = ?",
            (action_id,),
        ).fetchone()
        if row is None:
            raise UndoRefusedError("not_found", "Admin action not found")
        if row["undone_at"] is not None:
            raise UndoRefusedError("already_undone", "Admin action was already undone")
        # Checked before the payload, which is removed once the window has closed.
        if row["undo_expires_at"] and row["undo_expires_at"] <= _utc_now().isoformat():
            raise UndoRefusedError("expired", "Admin action undo window has expired")
        if row["undo_payload"] is None:
            raise UndoRefusedError("not_undoable", "Admin action cannot be undone")

        payload = _unpack(row["undo_payload"])
        action_type = row["action_type"]
        not_restored: list[str] = []
        if action_type == "channel_data_cleared":
            if not _restore_cleared_channel(conn, int(row["target_id"]), payload):
                not_restored.append("sources")
        elif action_type in {"channel_deleted", "source_deleted", "email_group_deleted"}:
            for table in ("channels", "email_groups", "sources", "items", *_ITEM_TABLES):
                _insert_rows(conn, table, payload.get(table, []))
            memberships_complete = _restore_memberships(
                conn, payload.get("email_group_channels", []))
            policies_complete = _restore_monitor_policies(
                conn, payload.get("email_group_monitor_policies", []))
            if not memberships_complete:
                not_restored.append(
                    "group_channels" if action_type == "email_group_deleted" else "group")
            if not policies_complete and action_type == "email_group_deleted":
                not_restored.append("discount")
        else:
            raise UndoRefusedError("not_undoable", "Unsupported admin action recovery")

        undone_at = _utc_now().isoformat()
        detail = json.loads(row["detail_json"])
        if not_restored:
            detail["not_restored"] = not_restored
        conn.execute(
            "UPDATE admin_actions SET undone_at = ?, detail_json = ? WHERE id = ?",
            (
                undone_at,
                json.dumps(detail, separators=(",", ":"), ensure_ascii=True),
                action_id,
            ),
        )
        conn.commit()
        return {
            "id": action_id,
            "action_type": action_type,
            "target_label": row["target_label"],
            "undone_at": undone_at,
            "not_restored": not_restored,
        }
    except BaseException:
        conn.rollback()
        raise
