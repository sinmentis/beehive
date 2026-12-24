"""last_fetch_at is only touched by record_fetch_success (a successful cycle) — this is
what powers the Dashboard's "fetched Nh ago" freshness line. last_fetch_raw_count and
last_fetch_new_count share that same success-only lifecycle (both written by
record_fetch_success, left untouched on failure) and back the per-fetch stats line.
last_fetch_error is set by
record_fetch_error and cleared by the next successful fetch, and is what the digest reads
to render the "this source is currently failing" warning line (per the per-Source failure
isolation in ADR-0002 — a failure never touches last_fetch_at). last_attempt_at and
last_fetch_status add a success-independent view of those SAME two calls: every attempt stamps
last_attempt_at and sets last_fetch_status to 'ok' or 'error', so the Channel editor can show
"attempted Nm ago, last succeeded Nh ago" even while a Source keeps failing. The one deliberate
exception to all of the above is reset_fetch_state_by_channel, which blanks every one of these
fetch fields at once as part of the admin "clear channel data" action.

last_scheduled_slot_at is schedule state rather than freshness state: for a Channel on a calendar
fetch schedule it holds the intended wall-clock slot that a scheduled run last completed
successfully, so the next slot is computed from the calendar and not from how long the previous
run took. record_fetch_success only writes it when the caller passes the slot it was serving --
a manual "fetch now" and every interval-mode Channel leave it untouched (see
beehive/scheduling.py and collector/run_cycle.py).

last_scheduled_error_at is the retry-backoff checkpoint for automatic failures only. A manual
failure still updates the visible error, attempt time, and status, but leaves this field untouched
so it cannot delay the next automatic slot; any successful fetch clears it. consecutive_failures
follows the same rule: automatic failures increment it, manual ones do not, and any success resets
it. last_fetch_error_kind classifies the latest failure (see source_health.py).

baseline_pending says that a Monitor Source's stored listings do not belong to what it fetches
now: its type or config was edited, or its first fetch returned nothing. The next complete snapshot
with listings in it is then recorded silently, like a first fetch, instead of announcing a whole
catalogue as new (see channels/collection.py, which clears it).

paused_at and name are lifecycle/display state that outlive a fetch: paused_at, when set, takes a
Source out of every collector cycle (see collector/run_cycle.py) and every warning summary without
touching its config or history, and name is an optional Owner display label. Neither is cleared by
reset_fetch_state_by_channel — clearing a Channel's fetched data must not silently resume a paused
Source or forget its name."""
from __future__ import annotations

import json
import sqlite3

from beehive.channels import require_channel_kind
from beehive.channels.source_policy import assert_source_allowed
from beehive.db.connection import commit_unless_nested
from beehive.domain.channels import ChannelKind

FETCH_STATUS_OK = "ok"
FETCH_STATUS_ERROR = "error"


def _normalized_name(name: str | None) -> str | None:
    """Collapse a blank/whitespace-only display name to NULL so "unnamed" is one canonical state."""
    if name is None:
        return None
    stripped = name.strip()
    return stripped or None


def _assert_source_allowed_for_channel(conn: sqlite3.Connection, channel_id: int,
                                       type: str) -> None:
    """Load the target Channel's kind and gate the Source type through the shared fail-closed
    policy. A missing Channel or an incompatible Source type raises ValueError, so an incompatible
    Source can never reach the table regardless of which caller (create or update) asks for it."""
    row = conn.execute(
        "SELECT kind FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if row is None:
        raise ValueError(f"cannot persist Source: Channel {channel_id} does not exist")
    assert_source_allowed(type, require_channel_kind(row["kind"]))


def create_source(conn: sqlite3.Connection, channel_id: int, type: str, config: dict,
                  name: str | None = None, *, paused_at: str | None = None) -> int:
    """Persist a Source, gating on Source/Channel compatibility first (the persistence safety
    seam): the target Channel's kind is loaded and the shared policy must allow this Source type
    before the INSERT. A missing Channel or an incompatible Source type raises ValueError, so an
    incompatible Source can never reach the table regardless of which caller (admin UI, channel
    duplication, a test) asks for it."""
    _assert_source_allowed_for_channel(conn, channel_id, type)
    cur = conn.execute(
        "INSERT INTO sources (channel_id, type, config, name, paused_at) VALUES (?, ?, ?, ?, ?)",
        (channel_id, type, json.dumps(config), _normalized_name(name), paused_at))
    commit_unless_nested(conn)
    return cur.lastrowid


def _stored_config(text: str) -> object:
    """A stored config decoded, or None when it is corrupt (editing the Source is the repair)."""
    try:
        return json.loads(text)
    except ValueError:
        return None


def update_source(conn: sqlite3.Connection, source_id: int, type: str, config: dict,
                  name: str | None = None) -> None:
    """Re-point an existing Source at a (possibly different but still compatible) type/config,
    re-running the same fail-closed compatibility gate as create_source against the Source's own
    Channel. Fetch bookkeeping is deliberately left untouched: an edit changes what a Source
    fetches, not the record of what it last did. A Monitor Source that now fetches something else
    gets baseline_pending, so the stock it finds there is not announced as new."""
    row = conn.execute(
        "SELECT sources.channel_id, sources.type, sources.config, channels.kind AS channel_kind "
        "FROM sources JOIN channels ON channels.id = sources.channel_id WHERE sources.id = ?",
        (source_id,)).fetchone()
    if row is None:
        raise ValueError(f"cannot update Source: Source {source_id} does not exist")
    _assert_source_allowed_for_channel(conn, row["channel_id"], type)
    retargeted = row["channel_kind"] == ChannelKind.MONITOR.value and (
        row["type"] != type or _stored_config(row["config"]) != config)
    conn.execute(
        "UPDATE sources SET type = ?, config = ?, name = ?, "
        "baseline_pending = MAX(baseline_pending, ?) WHERE id = ?",
        (type, json.dumps(config), _normalized_name(name), int(retargeted), source_id))
    conn.commit()


def find_duplicate_source(conn: sqlite3.Connection, channel_id: int, type: str, config: dict,
                          *, exclude_source_id: int | None = None) -> int | None:
    """The id of an existing Source in the same Channel that would fetch exactly the same thing
    (same type and same config), or None. Config equality is key-order independent — the stored
    JSON is parsed back to a dict and compared by value, so ``{"a": 1, "b": 2}`` and
    ``{"b": 2, "a": 1}`` are the same Source. exclude_source_id skips one row so an edit that leaves
    a Source's target unchanged is never flagged as a duplicate of itself."""
    rows = conn.execute(
        "SELECT id, config FROM sources WHERE channel_id = ? AND type = ?",
        (channel_id, type)).fetchall()
    for row in rows:
        if exclude_source_id is not None and row["id"] == exclude_source_id:
            continue
        if json.loads(row["config"]) == config:
            return row["id"]
    return None


def list_by_channel(conn: sqlite3.Connection, channel_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM sources WHERE channel_id = ? ORDER BY id", (channel_id,)).fetchall()
    return [dict(r) for r in rows]


def get_source(conn: sqlite3.Connection, source_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    return dict(row) if row else None


def set_source_paused(conn: sqlite3.Connection, source_id: int, paused: bool,
                      *, now_iso: str | None = None) -> None:
    """Pause (paused_at = now) or resume (paused_at = NULL) a Source. A paused Source keeps its
    config, items, and fetch history intact; it is simply skipped by every collector cycle and left
    out of every warning summary until resumed. now_iso is required to pause (the moment it went
    dormant) and ignored when resuming."""
    if paused:
        if now_iso is None:
            raise ValueError("pausing a Source needs a timestamp")
        conn.execute(
            "UPDATE sources SET paused_at = ? WHERE id = ?", (now_iso, source_id))
    else:
        conn.execute("UPDATE sources SET paused_at = NULL WHERE id = ?", (source_id,))
    conn.commit()


def record_fetch_success(conn: sqlite3.Connection, source_id: int, fetched_at: str,
                          raw_count: int = 0, new_count: int = 0,
                          *, scheduled_slot_at: str | None = None) -> None:
    """Record a successful fetch, and -- only when the run was serving a calendar slot -- advance
    the schedule anchor to that slot. scheduled_slot_at is None for an interval-mode Channel (which
    schedules off last_fetch_at) and for every manual "fetch now", so running a Channel by hand
    never moves its future automatic schedule. Any success also clears the automatic-run failure
    checkpoint used for retry backoff. The anchor is the intended slot, not `fetched_at`, so a run
    that started late still leaves tomorrow's slot exactly where it was."""
    if scheduled_slot_at is None:
        conn.execute(
            "UPDATE sources SET last_fetch_at = ?, last_fetch_error = NULL, "
            "last_fetch_raw_count = ?, last_fetch_new_count = ?, "
            "last_attempt_at = ?, last_fetch_status = ?, "
            "last_scheduled_error_at = NULL, consecutive_failures = 0, "
            "last_fetch_error_kind = NULL WHERE id = ?",
            (fetched_at, raw_count, new_count, fetched_at, FETCH_STATUS_OK, source_id))
    else:
        conn.execute(
            "UPDATE sources SET last_fetch_at = ?, last_fetch_error = NULL, "
            "last_fetch_raw_count = ?, last_fetch_new_count = ?, "
            "last_attempt_at = ?, last_fetch_status = ?, last_scheduled_slot_at = ?, "
            "last_scheduled_error_at = NULL, consecutive_failures = 0, "
            "last_fetch_error_kind = NULL WHERE id = ?",
            (
                fetched_at,
                raw_count,
                new_count,
                fetched_at,
                FETCH_STATUS_OK,
                scheduled_slot_at,
                source_id,
            ))
    conn.commit()


def record_fetch_error(conn: sqlite3.Connection, source_id: int, error: str,
                        attempted_at: str, *, scheduled: bool = True,
                        error_kind: str = "error") -> None:
    """Record a visible failed attempt. Only an automatic failure advances the retry checkpoint
    and the failure streak; a manual failure must not postpone the Channel's next scheduled slot."""
    if scheduled:
        conn.execute(
            "UPDATE sources SET last_fetch_error = ?, last_attempt_at = ?, "
            "last_fetch_status = ?, last_scheduled_error_at = ?, "
            "consecutive_failures = consecutive_failures + 1, "
            "last_fetch_error_kind = ? WHERE id = ?",
            (error, attempted_at, FETCH_STATUS_ERROR, attempted_at, error_kind, source_id))
    else:
        conn.execute(
            "UPDATE sources SET last_fetch_error = ?, last_attempt_at = ?, "
            "last_fetch_status = ?, last_fetch_error_kind = ? WHERE id = ?",
            (error, attempted_at, FETCH_STATUS_ERROR, error_kind, source_id))
    conn.commit()


def get_retire_hold(conn: sqlite3.Connection, source_id: int) -> str | None:
    """When a held mass retirement started for this Source, or None when nothing is held."""
    row = conn.execute(
        "SELECT retire_hold_at FROM sources WHERE id = ?", (source_id,)).fetchone()
    return None if row is None else row["retire_hold_at"]


def set_retire_hold(
    conn: sqlite3.Connection, source_id: int, *, held_at: str, count: int
) -> None:
    conn.execute(
        "UPDATE sources SET retire_hold_at = ?, retire_hold_count = ? WHERE id = ?",
        (held_at, count, source_id))
    commit_unless_nested(conn)


def clear_retire_hold(conn: sqlite3.Connection, source_id: int) -> None:
    conn.execute(
        "UPDATE sources SET retire_hold_at = NULL, retire_hold_count = NULL WHERE id = ?",
        (source_id,))
    commit_unless_nested(conn)


def require_baseline(conn: sqlite3.Connection, source_id: int) -> None:
    """Record the Source's next snapshot with listings in it silently."""
    conn.execute("UPDATE sources SET baseline_pending = 1 WHERE id = ?", (source_id,))
    commit_unless_nested(conn)


def clear_baseline(
    conn: sqlite3.Connection, source_id: int, *, fetched_config: str | None = None
) -> None:
    """The Source has its baseline. fetched_config is the stored config that snapshot was fetched
    with: a Source edited while the fetch ran still needs one for its new target."""
    conn.execute(
        "UPDATE sources SET baseline_pending = 0 WHERE id = ? AND config = COALESCE(?, config)",
        (source_id, fetched_config))
    commit_unless_nested(conn)


def delete_source(conn: sqlite3.Connection, source_id: int) -> None:
    conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    conn.commit()


def source_impact_counts(conn: sqlite3.Connection, source_id: int) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT
            COUNT(DISTINCT items.id) AS items,
            COUNT(DISTINCT votes.item_id) AS votes,
            COUNT(DISTINCT deep_reads.item_id) AS deep_reads,
            COUNT(DISTINCT auction_watches.item_id) AS watches,
            COUNT(DISTINCT item_events.id) AS events
        FROM sources
        LEFT JOIN items ON items.source_id = sources.id
        LEFT JOIN votes ON votes.item_id = items.id
        LEFT JOIN deep_reads ON deep_reads.item_id = items.id
        LEFT JOIN auction_watches ON auction_watches.item_id = items.id
        LEFT JOIN item_events ON item_events.item_id = items.id
        WHERE sources.id = ?
        """,
        (source_id,),
    ).fetchone()
    return {key: int(row[key]) for key in row.keys()}


def reset_fetch_state_by_channel(conn: sqlite3.Connection, channel_id: int) -> None:
    """Clears every Source's fetch bookkeeping for this Channel, pairing with
    items.delete_by_channel so a "clear channel data" admin action leaves no stale
    last_fetch_*/error/count/attempt/status/slot fields behind -- the next fetch (manual or
    scheduled) starts as if the Sources were freshly added. Deliberately does NOT touch paused_at
    or name: clearing fetched data must not resume a paused Source or forget its display name."""
    conn.execute(
        "UPDATE sources SET last_fetch_at = NULL, last_fetch_error = NULL, "
        "last_fetch_raw_count = NULL, last_fetch_new_count = NULL, "
        "last_attempt_at = NULL, last_fetch_status = NULL, "
        "last_scheduled_slot_at = NULL, last_scheduled_error_at = NULL, "
        "consecutive_failures = 0, last_fetch_error_kind = NULL, "
        "retire_hold_at = NULL, retire_hold_count = NULL WHERE channel_id = ?",
        (channel_id,))
    commit_unless_nested(conn)
