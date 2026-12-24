"""INSERT OR IGNORE against the UNIQUE(source_id, external_id) constraint is the dedup
enforcement point: a duplicate fetch is silently dropped at the DB layer, never
re-scored. Ordering by ai_score DESC puts NULL (not-yet-ranked) rows last for free — SQLite
sorts NULL as the smallest value, so DESC naturally pushes them to the bottom without needing
NULLS LAST syntax.

Two persistence models share this table. The editorial APPEND model inserts a row once and never
mutates it (insert_new). The monitor/tracker MUTABLE_SNAPSHOT model refetches the same stable
external_id every cycle and refreshes one current row in place (upsert_mutable_item), tracking a
listing's life with last_seen_at / inactive_at and collapsing history with superseded_at. Every
normal "current items" read filters superseded_at IS NULL by default; migration/audit callers opt
back in with include_superseded=True."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from beehive.connectors.base import RawItem
from beehive.db.connection import commit_unless_nested, write_transaction
from beehive.text_search import fold, is_chinese

# How often the AI may fail to rank one item on its own before the collector stops retrying it.
MAX_RANKING_FAILURES = 5
# SQLite binds at most 32,766 values per statement; stay well under it.
_ID_CHUNK = 900


def _serialize_metadata(raw_metadata: dict) -> str:
    return json.dumps(raw_metadata, sort_keys=True, separators=(",", ":"))


def _sql_now(conn: sqlite3.Connection) -> str:
    """One SQLite-formatted UTC timestamp (matching schema.sql's strftime DEFAULTs, so it stays
    lexicographically comparable with fetched_at and the isoformat strings used elsewhere)."""
    return conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%S', 'now')").fetchone()[0]


def _ranking_metadata_changed(
    before_metadata: dict,
    after_metadata: dict,
    ranking_metadata_keys: frozenset[str] | None,
) -> bool:
    """True when any of ranking_metadata_keys differs between two decoded raw_metadata dicts. A
    missing key reads as None on either side, so gaining or losing one of the watched keys counts
    as a change while a move confined to keys outside the set (e.g. an image URL) does not."""
    if not ranking_metadata_keys:
        return False
    return any(
        before_metadata.get(key) != after_metadata.get(key)
        for key in ranking_metadata_keys
    )


def insert_new(conn: sqlite3.Connection, source_id: int, raw_item: RawItem) -> bool:
    """Insert one APPEND-model item, or drop it silently when (source_id, external_id) already
    exists. Returns True only when a genuinely new row was written. Use insert_new_returning_id
    for the same write when the caller also needs the new row's id (e.g. to stage a discovered
    event for it)."""
    return insert_new_returning_id(conn, source_id, raw_item) is not None


def insert_new_returning_id(
    conn: sqlite3.Connection, source_id: int, raw_item: RawItem
) -> int | None:
    """INSERT OR IGNORE one APPEND-model item and return the new row's id, or None when the
    (source_id, external_id) already existed so the insert was ignored. rowcount -- not lastrowid --
    is the authority on whether a row was actually written: lastrowid can still report a previously
    inserted row after an ignored insert, so it is only trusted when rowcount confirms the write."""
    with write_transaction(conn):
        return _insert_new_locked(conn, source_id, raw_item)


def _insert_new_locked(
    conn: sqlite3.Connection, source_id: int, raw_item: RawItem
) -> int | None:
    """insert_new_returning_id's write, for callers that already hold the write transaction."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO items (source_id, external_id, title, url, body, "
        "created_at, raw_metadata) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            source_id,
            raw_item.external_id,
            raw_item.title,
            raw_item.url,
            raw_item.body,
            raw_item.created_at.isoformat() if raw_item.created_at else None,
            _serialize_metadata(raw_item.raw_metadata),
        ),
    )
    return cur.lastrowid if cur.rowcount > 0 else None


def upsert_refreshable_item(
    conn: sqlite3.Connection, source_id: int, raw_item: RawItem
) -> bool:
    """Legacy in-place refresh for a stable item, kept as a thin compatibility path for the
    auction (tracker) collector until it moves to upsert_mutable_item. Returns True if the row was
    inserted or changed, False if a re-fetch found it identical. Unlike upsert_mutable_item it
    resets is_read on any change and does not maintain last_seen_at / inactive_at -- callers that
    need the full MUTABLE_SNAPSHOT lifecycle must use upsert_mutable_item instead."""
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT id, title, url, body, created_at, raw_metadata FROM items "
            "WHERE source_id = ? AND external_id = ?",
            (source_id, raw_item.external_id),
        ).fetchone()
        if existing is None:
            return _insert_new_locked(conn, source_id, raw_item) is not None

        created_at = raw_item.created_at.isoformat() if raw_item.created_at else None
        raw_metadata = _serialize_metadata(raw_item.raw_metadata)
        unchanged = (
            existing["title"] == raw_item.title
            and existing["url"] == raw_item.url
            and existing["body"] == raw_item.body
            and existing["created_at"] == created_at
            and existing["raw_metadata"] == raw_metadata
        )
        if unchanged:
            return False

        conn.execute(
            "UPDATE items SET title = ?, url = ?, body = ?, created_at = ?, "
            "raw_metadata = ?, fetched_at = strftime('%Y-%m-%dT%H:%M:%S', 'now'), "
            "ai_score = NULL, ai_summary = NULL, ai_rationale = NULL, ranking_failures = 0, "
            "is_read = 0 "
            "WHERE id = ?",
            (
                raw_item.title,
                raw_item.url,
                raw_item.body,
                created_at,
                raw_metadata,
                existing["id"],
            ),
        )
        return True


class MutableUpsertOutcome(str, Enum):
    """Whether upsert_mutable_item created, changed, or merely re-saw a listing. Distinct from a
    bare bool so a caller can tell a first sighting (INSERTED) apart from a state change (UPDATED)
    apart from an unchanged re-fetch (UNCHANGED) -- the three drive different downstream events."""

    INSERTED = "inserted"
    UPDATED = "updated"
    UNCHANGED = "unchanged"


@dataclass(frozen=True)
class MutableUpsertResult:
    """The full outcome of one MUTABLE_SNAPSHOT upsert. before_metadata/after_metadata are the
    decoded raw_metadata on either side of the write (before is None for an insert), so later
    event detection can compare price/availability even when the change did not warrant an AI
    rerank. ranking_reset is True only when ranking-relevant content changed and the AI fields were
    cleared; reappeared is True when a previously inactive listing was seen again (a back-in-stock
    signal)."""

    outcome: MutableUpsertOutcome
    item_id: int
    ranking_reset: bool
    reappeared: bool
    before_metadata: dict | None
    after_metadata: dict


def upsert_mutable_item(
    conn: sqlite3.Connection,
    source_id: int,
    raw_item: RawItem,
    *,
    now_iso: str | None = None,
    ranking_metadata_keys: frozenset[str] | None = None,
) -> MutableUpsertResult:
    """Refresh the single current row for a stable (source_id, external_id), or insert it.

    Every call bumps last_seen_at and clears inactive_at (the listing is present in this snapshot).
    Read state is preserved -- unlike the editorial refresh, a monitor/tracker item is a state
    snapshot, not a "signal to read", so is_read is never forced back to 0. The AI fields are reset
    (the listing re-enters the ranking backlog) ONLY when ranking-relevant content changes; any
    other move refreshes raw_metadata in place, keeps the existing score, and is surfaced to the
    caller through before_metadata/after_metadata so event detection can still act on it.

    "Ranking-relevant" is always title/url/body. ranking_metadata_keys optionally extends it with
    the raw_metadata keys the caller's ranker actually consumes (a Channel-level concern the caller
    supplies -- this module never hard-codes which listing fields matter): a change to any of those
    keys also resets ranking, while a change confined to keys outside the set (e.g. an image URL)
    refreshes in place without reranking. Omitting it keeps the historical title/url/body-only
    behavior for direct callers."""
    if now_iso is None:
        now_iso = _sql_now(conn)

    after_metadata = dict(raw_item.raw_metadata)
    after_metadata_json = _serialize_metadata(raw_item.raw_metadata)
    created_at = raw_item.created_at.isoformat() if raw_item.created_at else None

    with write_transaction(conn):
        existing = conn.execute(
            "SELECT id, title, url, body, created_at, raw_metadata, inactive_at FROM items "
            "WHERE source_id = ? AND external_id = ?",
            (source_id, raw_item.external_id),
        ).fetchone()

        if existing is None:
            cur = conn.execute(
                "INSERT INTO items (source_id, external_id, title, url, body, created_at, "
                "raw_metadata, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    raw_item.external_id,
                    raw_item.title,
                    raw_item.url,
                    raw_item.body,
                    created_at,
                    after_metadata_json,
                    now_iso,
                ),
            )
            return MutableUpsertResult(
                outcome=MutableUpsertOutcome.INSERTED,
                item_id=cur.lastrowid,
                ranking_reset=False,
                reappeared=False,
                before_metadata=None,
                after_metadata=after_metadata,
            )

        before_metadata = json.loads(existing["raw_metadata"])
        reappeared = existing["inactive_at"] is not None
        ranking_relevant_changed = (
            existing["title"] != raw_item.title
            or existing["url"] != raw_item.url
            or existing["body"] != raw_item.body
            or _ranking_metadata_changed(
                before_metadata, after_metadata, ranking_metadata_keys
            )
        )
        content_changed = (
            ranking_relevant_changed
            or existing["created_at"] != created_at
            or existing["raw_metadata"] != after_metadata_json
        )

        set_clauses = [
            "title = ?",
            "url = ?",
            "body = ?",
            "created_at = ?",
            "raw_metadata = ?",
            "last_seen_at = ?",
            "inactive_at = NULL",
        ]
        params: list = [
            raw_item.title,
            raw_item.url,
            raw_item.body,
            created_at,
            after_metadata_json,
            now_iso,
        ]
        if ranking_relevant_changed:
            # Only a change to what the listing *is* re-enters the ranking backlog (ai_* NULL) and
            # counts as freshly fetched. A price/stock move keeps its score and its fetched_at.
            set_clauses += [
                "ai_score = NULL",
                "ai_summary = NULL",
                "ai_rationale = NULL",
                "ranking_failures = 0",
                "fetched_at = ?",
            ]
            params.append(now_iso)

        conn.execute(
            f"UPDATE items SET {', '.join(set_clauses)} WHERE id = ?",
            [*params, existing["id"]],
        )

        outcome = (
            MutableUpsertOutcome.UPDATED
            if (content_changed or reappeared)
            else MutableUpsertOutcome.UNCHANGED
        )
        return MutableUpsertResult(
            outcome=outcome,
            item_id=existing["id"],
            ranking_reset=ranking_relevant_changed,
            reappeared=reappeared,
            before_metadata=before_metadata,
            after_metadata=after_metadata,
        )


def absent_active_item_ids(
    conn: sqlite3.Connection,
    source_id: int,
    present_external_ids: list[str],
) -> list[int]:
    """Ids of the Source's current, active listings whose external_id is missing from one complete
    snapshot. Changes nothing; mark_items_inactive applies the result."""
    # A temp table (rather than a NOT IN (?, ?, ...) list) keeps a large snapshot well clear of
    # SQLite's bound-parameter limit and lets the empty-snapshot case fall out naturally.
    with write_transaction(conn):
        conn.execute("DROP TABLE IF EXISTS _reconcile_present")
        conn.execute("CREATE TEMP TABLE _reconcile_present (external_id TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT OR IGNORE INTO _reconcile_present (external_id) VALUES (?)",
            [(external_id,) for external_id in present_external_ids],
        )
        absent = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM items WHERE source_id = ? AND superseded_at IS NULL "
                "AND inactive_at IS NULL "
                "AND external_id NOT IN (SELECT external_id FROM _reconcile_present)",
                (source_id,),
            ).fetchall()
        ]
        conn.execute("DROP TABLE _reconcile_present")
    return absent


def mark_items_inactive(
    conn: sqlite3.Connection, item_ids: list[int], *, now_iso: str | None = None
) -> None:
    """Retire the given listings (inactive_at = now), never deleting them. Already-inactive rows
    keep their original inactive_at."""
    if not item_ids:
        return
    if now_iso is None:
        now_iso = _sql_now(conn)
    with write_transaction(conn):
        conn.executemany(
            "UPDATE items SET inactive_at = ? WHERE id = ? AND inactive_at IS NULL",
            [(now_iso, item_id) for item_id in item_ids],
        )


def count_active_items(conn: sqlite3.Connection, source_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM items WHERE source_id = ? "
        "AND superseded_at IS NULL AND inactive_at IS NULL",
        (source_id,),
    ).fetchone()[0]


def count_active_items_by_channel(conn: sqlite3.Connection, channel_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM items JOIN sources ON sources.id = items.source_id "
        "WHERE sources.channel_id = ? AND sources.paused_at IS NULL "
        "AND items.superseded_at IS NULL AND items.inactive_at IS NULL",
        (channel_id,),
    ).fetchone()[0]


def count_current_item_state_for_channels(
    conn: sqlite3.Connection, channel_ids: list[int],
) -> dict[str, int]:
    """Current inventory and its unscored subset, using the delivery query's item lifecycle gate.

    Read state and Source pause state do not remove existing items from that gate.
    Closed or absent events do not remove their items from these inventory counts.
    """
    if not channel_ids:
        return {"current_item_count": 0, "unranked_count": 0}
    placeholders = ", ".join("?" for _ in channel_ids)
    row = conn.execute(
        "SELECT COUNT(*) AS current_item_count, "
        "COALESCE(SUM(items.ai_score IS NULL), 0) AS unranked_count "
        "FROM items JOIN sources ON sources.id = items.source_id "
        f"WHERE sources.channel_id IN ({placeholders}) "
        "AND items.superseded_at IS NULL AND items.inactive_at IS NULL",
        channel_ids,
    ).fetchone()
    return dict(row)


def mark_absent_items_inactive(
    conn: sqlite3.Connection,
    source_id: int,
    present_external_ids: list[str],
    *,
    now_iso: str | None = None,
) -> list[int]:
    """Reconcile a Source's current listings against one complete, successful snapshot: every
    active (superseded_at IS NULL, inactive_at IS NULL) row whose external_id is absent from
    present_external_ids is marked inactive_at = now and never deleted, so its id, ranking, and
    interactions survive and it can be revived later by upsert_mutable_item. Returns the ids just
    marked inactive. An empty present_external_ids means the snapshot legitimately contained
    nothing, so every currently-active listing for the Source goes inactive."""
    if now_iso is None:
        now_iso = _sql_now(conn)
    with write_transaction(conn):
        affected = absent_active_item_ids(conn, source_id, present_external_ids)
        mark_items_inactive(conn, affected, now_iso=now_iso)
    return affected


def update_ai_ranking(
    conn: sqlite3.Connection,
    source_id: int,
    external_id: str,
    score: float,
    summary: str,
    rationale: str,
) -> None:
    conn.execute(
        "UPDATE items SET ai_score = ?, ai_summary = ?, ai_rationale = ?, ranking_failures = 0 "
        "WHERE source_id = ? AND external_id = ?",
        (score, summary, rationale, source_id, external_id),
    )
    conn.commit()


def update_ai_ranking_by_id(
    conn: sqlite3.Connection, item_id: int, score: float, summary: str, rationale: str
) -> None:
    conn.execute(
        "UPDATE items SET ai_score = ?, ai_summary = ?, ai_rationale = ?, ranking_failures = 0 "
        "WHERE id = ?",
        (score, summary, rationale, item_id),
    )
    commit_unless_nested(conn)


def record_ranking_failure(conn: sqlite3.Connection, item_id: int) -> int:
    """Count one failed attempt to rank this item on its own while the model was answering, and
    return the new count. At MAX_RANKING_FAILURES the item leaves the ranking backlog until its
    content changes or the Owner applies the Channel's rules."""
    row = conn.execute(
        "UPDATE items SET ranking_failures = ranking_failures + 1 WHERE id = ? "
        "RETURNING ranking_failures",
        (item_id,),
    ).fetchone()
    commit_unless_nested(conn)
    return row[0] if row is not None else 0


# ============================================================================
# Summary-only rewrite (collector/summary_rewrite.py): candidate lookup + rollback support for
# the unread-summary rewrite tool. Eligibility is exactly is_read = 0 AND ai_score IS NOT NULL
# AND ai_summary IS NOT NULL -- an item that was never ranked (ai_score/ai_summary still NULL)
# is not "rewritten", it is still awaiting its first ranking pass, so it must never be touched
# here. Only ai_summary is ever read/written by this section; score, rationale, votes,
# best_comment_summary, is_read and opened_at are never referenced, let alone written.
#
# The actual rewrite WRITE (re-checking this same eligibility) lives in
# db/summary_rewrites.py's apply_summary_rewrite, not here -- it has to happen in the same
# transaction as that module's summary_rewrite_log INSERT, which a standalone,
# separately-committing function in this file could not guarantee (a prior revision here,
# update_ai_summary_if_unread, committed independently of its caller's later log insert,
# which is exactly the crash/failure gap apply_summary_rewrite's single seam closes).
# ============================================================================


def list_unread_rewrite_candidates(
    conn: sqlite3.Connection,
    high_water_item_id: int,
    after_id: int = 0,
    limit: int = 20,
) -> list[dict]:
    """Deterministic oldest-first page of rewrite candidates, keyset-paginated on `items.id`
    (the autoincrement PK, so ascending id IS oldest-first) rather than LIMIT/OFFSET -- an
    OFFSET page would silently skip or repeat rows if an earlier item's is_read flips between
    two pages of the same run, while `id > after_id` only ever walks forward. `high_water_item_id`
    is the caller-supplied pre-deployment watermark: any item with a newer (larger) id than
    this was never touched by the old prompt contract, so it is excluded from candidacy
    entirely, not just from being rewritten."""
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "WHERE items.is_read = 0 AND items.ai_score IS NOT NULL AND items.ai_summary IS NOT NULL "
        "AND items.superseded_at IS NULL "
        "AND items.id > ? AND items.id <= ? "
        "ORDER BY items.id ASC LIMIT ?",
        (after_id, high_water_item_id, limit),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def revert_ai_summary_if_unchanged(
    conn: sqlite3.Connection,
    item_id: int,
    expected_current_summary: str,
    restored_summary: str,
) -> bool:
    """Rollback's write half: restores ai_summary to its pre-rewrite value, but only if the
    row's ai_summary still equals exactly what this run wrote (`expected_current_summary`) --
    guarding against clobbering a later, unrelated edit (e.g. a further rewrite run, or a
    manual admin fix) that happened to land on this same item after this run touched it."""
    cur = conn.execute(
        "UPDATE items SET ai_summary = ? WHERE id = ? AND ai_summary = ?",
        (restored_summary, item_id, expected_current_summary),
    )
    conn.commit()
    return cur.rowcount > 0


def mark_item_opened(conn: sqlite3.Connection, item_id: int) -> None:
    conn.execute(
        "UPDATE items SET opened_at = strftime('%Y-%m-%dT%H:%M:%S', 'now') "
        "WHERE id = ? AND opened_at IS NULL",
        (item_id,),
    )
    conn.commit()


def update_best_comment(conn: sqlite3.Connection, item_id: int, summary: str) -> None:
    conn.execute(
        "UPDATE items SET best_comment_summary = ? WHERE id = ?", (summary, item_id)
    )
    conn.commit()


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["raw_metadata"] = json.loads(d["raw_metadata"])
    return d


def _publication_time_filters(
    published_from: str | None, published_to: str | None,
) -> tuple[list[str], list]:
    publication_time = "COALESCE(datetime(items.created_at), datetime(items.fetched_at))"
    where, params = [], []
    if published_from is not None:
        where.append(f"{publication_time} >= datetime(?)")
        params.append(published_from)
    if published_to is not None:
        where.append(f"{publication_time} < datetime(?)")
        params.append(published_to)
    return where, params


def list_by_channel(
    conn: sqlite3.Connection, channel_id: int, *, include_superseded: bool = False,
    published_from: str | None = None, published_to: str | None = None,
) -> list[dict]:
    """Every item in the Channel, highest AI score first. Superseded history rows (older mutable
    duplicates collapsed by the stable-id compaction) are hidden by default; include_superseded is
    the explicit opt-in used by migration/audit callers that need to see the collapsed rows.
    Optional bounds use publication time, falling back to the first collection time."""
    superseded_filter = "" if include_superseded else "AND items.superseded_at IS NULL "
    window_where, window_params = _publication_time_filters(published_from, published_to)
    window_filter = " AND " + " AND ".join(window_where) if window_where else ""
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "channels.kind AS channel_kind, "
        "votes.value AS vote_value, votes.reason AS vote_reason "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        f"WHERE sources.channel_id = ? {superseded_filter}{window_filter} "
        "ORDER BY items.ai_score DESC, items.id ASC",
        [channel_id, *window_params],
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_unranked_by_channel(conn: sqlite3.Connection, channel_id: int) -> list[dict]:
    """The Channel's ranking backlog: current items the AI has not scored yet, except those it
    failed on MAX_RANKING_FAILURES times on their own.

    Same shape as list_by_channel, but the ai_score IS NULL filter runs in SQL. The collector
    used to load every item in the Channel (decoding each one's raw_metadata JSON) and then throw
    away everything already scored -- which is nearly all of them on a steady-state Channel, since
    an item is only unranked between being fetched and being ranked."""
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "channels.kind AS channel_kind, "
        "votes.value AS vote_value, votes.reason AS vote_reason "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        "WHERE sources.channel_id = ? AND items.superseded_at IS NULL "
        "AND items.ai_score IS NULL AND items.ranking_failures < ? "
        "ORDER BY items.id ASC",
        (channel_id, MAX_RANKING_FAILURES),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def count_unread_by_channel(
    conn: sqlite3.Connection, channel_id: int, minimum_score: int
) -> int:
    """How many of the Channel's visible items are still unread, counted in SQL.

    The dashboard's sidebar shows this badge for every Channel, and used to get it by loading
    every item of every Channel into Python (bodies, JSON-decoded raw_metadata and all) purely to
    run `sum(1 for item in items if not item["is_read"])`. That made one page render cost a full
    scan of the items table -- for a number."""
    return conn.execute(
        "SELECT COUNT(*) FROM items JOIN sources ON sources.id = items.source_id "
        "WHERE sources.channel_id = ? AND items.superseded_at IS NULL "
        "AND items.is_read = 0 "
        "AND (items.ai_score IS NULL OR items.ai_score >= ?)",
        (channel_id, minimum_score),
    ).fetchone()[0]


def list_new_since(
    conn: sqlite3.Connection, channel_id: int, since_iso: str
) -> list[dict]:
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "channels.kind AS channel_kind "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "WHERE sources.channel_id = ? AND items.superseded_at IS NULL "
        "AND items.fetched_at > ? "
        "ORDER BY items.ai_score DESC, items.id ASC",
        (channel_id, since_iso),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_item(conn: sqlite3.Connection, item_id: int) -> dict | None:
    row = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "sources.channel_id AS channel_id, channels.kind AS channel_kind, "
        "votes.value AS vote_value, votes.reason AS vote_reason "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        "WHERE items.id = ?",
        (item_id,),
    ).fetchone()
    return _row_to_dict(row) if row else None


def mark_read(conn: sqlite3.Connection, item_id: int) -> None:
    conn.execute("UPDATE items SET is_read = 1 WHERE id = ?", (item_id,))
    conn.commit()


def mark_unread(conn: sqlite3.Connection, item_id: int) -> None:
    conn.execute("UPDATE items SET is_read = 0 WHERE id = ?", (item_id,))
    conn.commit()


def mark_items_read(conn: sqlite3.Connection, item_ids: Sequence[int]) -> list[int]:
    """Marks these items read, returning the ids that were unread for batch recovery."""
    marked: list[int] = []
    with write_transaction(conn):
        for start in range(0, len(item_ids), _ID_CHUNK):
            chunk = item_ids[start : start + _ID_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            marked += (row[0] for row in conn.execute(
                "UPDATE items SET is_read = 1 WHERE is_read = 0 "
                f"AND id IN ({placeholders}) RETURNING id",
                chunk,
            ).fetchall())
    return marked


def mark_channel_read(
    conn: sqlite3.Connection, channel_id: int, *,
    published_from: str | None = None, published_to: str | None = None,
) -> list[int]:
    """Marks unread items in the selected window, returning ids for batch recovery."""
    window_where, window_params = _publication_time_filters(published_from, published_to)
    window_filter = " AND " + " AND ".join(window_where) if window_where else ""
    rows = conn.execute(
        "UPDATE items SET is_read = 1 WHERE is_read = 0 AND source_id IN "
        f"(SELECT id FROM sources WHERE channel_id = ?){window_filter} RETURNING id",
        [channel_id, *window_params],
    ).fetchall()
    conn.commit()
    return [row[0] for row in rows]


def delete_by_channel(conn: sqlite3.Connection, channel_id: int) -> int:
    """Wipes every item fetched under this Channel (e.g. so an admin can re-test a changed
    ranking profile against a clean slate). Votes, deep-read state, and summary-rewrite log
    rows all cascade away with their parent item via ON DELETE CASCADE. Returns the number of
    items removed so the caller can surface it in a confirmation message."""
    cur = conn.execute(
        "DELETE FROM items WHERE source_id IN "
        "(SELECT id FROM sources WHERE channel_id = ?)",
        (channel_id,),
    )
    conn.commit()
    return cur.rowcount


def _text_where(term: str, *columns: str) -> tuple[str, list]:
    """A filter for the rows where any of `columns` contains `term`, whatever its case or accents."""
    folded = fold(term)
    # SQLite's own substring test is ten times faster, and right where there is nothing to fold.
    matches = "instr({}, ?)" if is_chinese(folded) else "search_contains({}, ?)"
    any_column = " OR ".join(matches.format(column) for column in columns)
    return f"({any_column})", [folded] * len(columns)


def _items_by_id(conn: sqlite3.Connection, item_ids: Sequence[int]) -> list[dict]:
    """One page of items with what a story row shows, in the order given."""
    placeholders = ",".join("?" * len(item_ids))
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "channels.name AS channel_name, channels.id AS item_channel_id, "
        "channels.kind AS channel_kind, "
        "votes.value AS vote_value, votes.reason AS vote_reason "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        f"WHERE items.id IN ({placeholders})",
        list(item_ids),
    ).fetchall()
    found = {row["id"]: _row_to_dict(row) for row in rows}
    return [found[item_id] for item_id in item_ids if item_id in found]


def _archive_where(
    *,
    channel_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    read_state: str | None = None,
    search: str | None = None,
    fetched_from: str | None = None,
    fetched_before: str | None = None,
    keep_item_id: int | None = None,
) -> tuple[str, list]:
    # date(...) truncates fetched_at's full ISO-T timestamp to just its date part before
    # comparing, so a bare "YYYY-MM-DD" date_to/date_from correctly includes/excludes an
    # entire day — comparing the raw timestamp strings directly would make date_to exclude
    # every item fetched ON that day (e.g. "2026-07-01T08:00:00" <= "2026-07-01" is False,
    # since the longer string with a matching prefix sorts as greater).
    where = ["1=1"]
    params: list = []
    where.append("channels.kind = 'editorial'")
    # Superseded history rows (older mutable duplicates) are never part of the archive's
    # current-item view.
    where.append("items.superseded_at IS NULL")
    if channel_id is not None:
        where.append("sources.channel_id = ?")
        params.append(channel_id)
    if date_from is not None:
        where.append("date(items.fetched_at) >= date(?)")
        params.append(date_from)
    if date_to is not None:
        where.append("date(items.fetched_at) <= date(?)")
        params.append(date_to)
    if fetched_from is not None:
        where.append("datetime(items.fetched_at) >= datetime(?)")
        params.append(fetched_from)
    if fetched_before is not None:
        where.append("datetime(items.fetched_at) < datetime(?)")
        params.append(fetched_before)
    # A kept story stays whatever its read state: the Owner has just judged it, so it does not
    # vanish from under its reason field.
    read_filter = {"read": "items.is_read = 1", "unread": "items.is_read = 0"}.get(read_state or "")
    if read_filter is not None and keep_item_id is None:
        where.append(read_filter)
    elif read_filter is not None:
        where.append(f"({read_filter} OR items.id = ?)")
        params.append(keep_item_id)
    term = (search or "").strip()
    if term:
        # A blank form field means "no search filter", not "match nothing".
        text_where, text_params = _text_where(
            term, "items.title", "items.ai_summary", "items.body")
        where.append(text_where)
        params.extend(text_params)
    return " AND ".join(where), params


def list_archive(
    conn: sqlite3.Connection,
    channel_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    read_state: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 30,
    fetched_from: str | None = None,
    fetched_before: str | None = None,
    keep_item_id: int | None = None,
) -> tuple[list[dict], int]:
    """`date_from`/`date_to` compare the stored (UTC) date; `fetched_from`/`fetched_before`
    bound the fetch time itself, so a caller can filter by the host's local days.
    `keep_item_id` lists that story whatever its read state."""
    where_clause, params = _archive_where(
        channel_id=channel_id,
        date_from=date_from,
        date_to=date_to,
        read_state=read_state,
        search=search,
        fetched_from=fetched_from,
        fetched_before=fetched_before,
        keep_item_id=keep_item_id,
    )

    # Matching a search is the slow part, so it runs once: every match here, then the page's rows.
    matches = [row[0] for row in conn.execute(
        f"SELECT items.id FROM items JOIN sources ON sources.id = items.source_id "
        f"JOIN channels ON channels.id = sources.channel_id "
        f"WHERE {where_clause} ORDER BY items.fetched_at DESC, items.id DESC",
        params,
    )]
    offset = (page - 1) * page_size
    return _items_by_id(conn, matches[offset : offset + page_size]), len(matches)


def count_archive_by_day(
    conn: sqlite3.Connection,
    days: Sequence[tuple[str, str, str]],
    *,
    channel_id: int | None = None,
    read_state: str | None = None,
    search: str | None = None,
    keep_item_id: int | None = None,
) -> dict[str, int]:
    """Archive stories per day under the same filters as `list_archive`, in one pass. Each day
    is (key, start, end): its UTC fetch-time bounds, start inclusive, so a caller can count the
    host's local days."""
    if not days:
        return {}
    where_clause, params = _archive_where(
        channel_id=channel_id,
        read_state=read_state,
        search=search,
        fetched_from=min(start for _, start, _ in days),
        fetched_before=max(end for _, _, end in days),
        keep_item_id=keep_item_id,
    )
    cases = " ".join(
        "WHEN datetime(items.fetched_at) >= datetime(?) "
        "AND datetime(items.fetched_at) < datetime(?) THEN ?"
        for _ in days
    )
    case_params = [value for key, start, end in days for value in (start, end, key)]
    rows = conn.execute(
        f"SELECT CASE {cases} END AS day, COUNT(*) FROM items "
        f"JOIN sources ON sources.id = items.source_id "
        f"JOIN channels ON channels.id = sources.channel_id "
        f"WHERE {where_clause} GROUP BY day",
        case_params + params,
    ).fetchall()
    return {day: count for day, count in rows if day is not None}


def _search_where(term: str) -> tuple[str, list]:
    text_where, params = _text_where(
        term, "items.title", "items.ai_summary", "items.ai_rationale", "items.body")
    return f"items.superseded_at IS NULL AND {text_where}", params


def list_search_results(
    conn: sqlite3.Connection,
    *,
    search: str,
    page: int = 1,
    page_size: int = 30,
) -> tuple[list[dict], dict[int, int]]:
    """One page of hits, newest first, and how many hits each Channel id has in all."""
    term = search.strip()
    if not term:
        return [], {}
    where_clause, params = _search_where(term)
    # The text is compared once per story, for the counts and the page together.
    hits = conn.execute(
        "SELECT items.id, sources.channel_id FROM items "
        "JOIN sources ON sources.id = items.source_id "
        f"WHERE {where_clause} ORDER BY items.fetched_at DESC, items.id DESC",
        params,
    ).fetchall()
    totals = dict(Counter(channel_id for _, channel_id in hits))
    offset = (page - 1) * page_size
    return _items_by_id(conn, [item_id for item_id, _ in hits[offset : offset + page_size]]), totals


def list_dashboard_highlights(
    conn: sqlite3.Connection,
    limit: int = 5,
    offset: int = 0,
    minimum_score: float | None = None,
    published_from: str | None = None,
    published_to: str | None = None,
    read_state: str = "all",
    channel_id: int | None = None,
    unread_first: bool = False,
    keep_item_id: int | None = None,
) -> list[dict]:
    """Featured stories, highest AI score first. `channel_id` keeps one Channel's stories;
    `unread_first` puts every unread story ahead of the read ones, each group still by score;
    `keep_item_id` lists that story whatever its read state or vote."""
    where, params = _dashboard_signal_filters(
        minimum_score=minimum_score,
        published_from=published_from,
        published_to=published_to,
        read_state=read_state,
        channel_id=channel_id,
        keep_item_id=keep_item_id,
    )
    read_order = "items.is_read ASC, " if unread_first else ""
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "channels.name AS channel_name, channels.id AS item_channel_id, "
        "votes.value AS vote_value, votes.reason AS vote_reason "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        f"WHERE {' AND '.join(where)} "
        f"ORDER BY {read_order}items.ai_score DESC, items.id ASC LIMIT ? OFFSET ?",
        params + [limit, offset],
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def count_dashboard_signals_by_channel(
    conn: sqlite3.Connection,
    *,
    published_from: str | None = None,
    published_to: str | None = None,
    high_score: float = 90,
) -> dict[int, dict[str, int]]:
    """Featured stories per Channel in one pass: {channel_id: {"all", "unread", "high"}}, where
    "high" counts stories scoring at least `high_score`. The home page adds these up for its own
    totals, so one scan of the window serves the whole page. A Channel with nothing featured is
    absent, so callers default it to zero."""
    where, params = _dashboard_signal_filters(
        minimum_score=None,
        published_from=published_from,
        published_to=published_to,
        read_state="all",
    )
    rows = conn.execute(
        "SELECT channels.id AS channel_id, COUNT(*) AS total, "
        "SUM(CASE WHEN items.is_read = 0 THEN 1 ELSE 0 END) AS unread, "
        "SUM(CASE WHEN items.ai_score >= ? THEN 1 ELSE 0 END) AS high "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        f"WHERE {' AND '.join(where)} "
        "GROUP BY channels.id",
        [high_score, *params],
    ).fetchall()
    return {
        row["channel_id"]: {"all": row["total"], "unread": row["unread"], "high": row["high"]}
        for row in rows
    }


def count_desk_inventory(
    conn: sqlite3.Connection, channel_ids: list[int], published_from: str, published_to: str,
) -> dict[int, dict[str, int]]:
    """Explain empty desk sections without building their complete channel views."""
    if not channel_ids:
        return {}
    recent = (
        "COALESCE(datetime(items.created_at), datetime(items.fetched_at)) >= datetime(?) "
        "AND COALESCE(datetime(items.created_at), datetime(items.fetched_at)) < datetime(?)"
    )
    placeholders = ",".join("?" for _ in channel_ids)
    rows = conn.execute(
        "SELECT sources.channel_id, COUNT(*) AS total, "
        f"SUM(CASE WHEN {recent} THEN 1 ELSE 0 END) AS recent, "
        f"SUM(CASE WHEN {recent} AND (items.ai_score IS NULL OR items.ai_summary IS NULL) "
        "THEN 1 ELSE 0 END) AS unranked_recent, "
        "SUM(CASE WHEN items.inactive_at IS NULL AND json_valid(items.raw_metadata) "
        "AND json_extract(items.raw_metadata, '$.available') = 1 THEN 1 ELSE 0 END) AS available "
        "FROM items JOIN sources ON sources.id = items.source_id "
        f"WHERE sources.channel_id IN ({placeholders}) AND items.superseded_at IS NULL "
        "GROUP BY sources.channel_id",
        [published_from, published_to, published_from, published_to, *channel_ids],
    ).fetchall()
    return {row["channel_id"]: dict(row) for row in rows}


# A score as the channel pages show, sort and filter it: Python's round(), half to even, of the
# non-negative raw score (channels/views.py `_opt_score`). CAST truncates, which is floor here.
# SQLite's own ROUND() rounds halves away from zero, so it would not match.
_DISPLAY_SCORE = (
    "(CASE WHEN items.ai_score - CAST(items.ai_score AS INTEGER) > 0.5 "
    "THEN CAST(items.ai_score AS INTEGER) + 1 "
    "WHEN items.ai_score - CAST(items.ai_score AS INTEGER) < 0.5 "
    "THEN CAST(items.ai_score AS INTEGER) "
    "ELSE CAST(items.ai_score AS INTEGER) + CAST(items.ai_score AS INTEGER) % 2 END)"
)


# A Monitor listing is live when it is still listed and in stock -- the channel page's Active
# section (channels/views.py). Connectors store `available` as a JSON boolean, which
# json_extract reads as 1 or 0. Unranked listings stay in, as they do on the channel page, and
# a ranked one must reach its Channel's minimum score.
_ACTIVE_MONITOR_LISTING = (
    "items.superseded_at IS NULL AND items.inactive_at IS NULL "
    "AND json_extract(items.raw_metadata, '$.available') = 1 "
    "AND (items.ai_score IS NULL OR items.ai_score >= channels.minimum_score)"
)


def list_active_monitor_listings(
    conn: sqlite3.Connection, channel_id: int, *, limit: int
) -> list[dict]:
    """A Monitor Channel's best live listings in the channel page's score order: highest
    displayed score first, unranked last, then by id. The filter and the limit run in SQL, so a
    short list never decodes the whole catalogue."""
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "channels.kind AS channel_kind, "
        "votes.value AS vote_value, votes.reason AS vote_reason "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        f"WHERE sources.channel_id = ? AND {_ACTIVE_MONITOR_LISTING} "
        f"ORDER BY items.ai_score IS NULL, {_DISPLAY_SCORE} DESC, items.id ASC LIMIT ?",
        (channel_id, limit),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def count_active_monitor_listings_by_channel(
    conn: sqlite3.Connection, channel_ids: list[int]
) -> dict[int, int]:
    """Live listings per Monitor Channel in one grouped query: {channel_id: count}. A Channel
    with none is absent, so callers default it to zero."""
    if not channel_ids:
        return {}
    placeholders = ", ".join("?" for _ in channel_ids)
    rows = conn.execute(
        "SELECT sources.channel_id AS channel_id, COUNT(*) AS total "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        f"WHERE sources.channel_id IN ({placeholders}) AND {_ACTIVE_MONITOR_LISTING} "
        "GROUP BY sources.channel_id",
        list(channel_ids),
    ).fetchall()
    return {row["channel_id"]: row["total"] for row in rows}


def list_listed_lots_scoring(
    conn: sqlite3.Connection, channel_id: int, *, minimum_score: int
) -> list[dict]:
    """A Tracker Channel's current, still-listed items that pass its own minimum score (on the
    raw score, as the channel page applies it) and show at least `minimum_score` (on the
    displayed score, as the channel page's score filter applies it), highest first. Lots can
    only be open while they are listed, so this is the short candidate list the adapter's
    deadline facts then narrow to the lots still open."""
    rows = conn.execute(
        "SELECT items.*, sources.type AS source_type, sources.config AS source_config, "
        "channels.kind AS channel_kind, "
        "votes.value AS vote_value, votes.reason AS vote_reason "
        "FROM items JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        "WHERE sources.channel_id = ? AND items.superseded_at IS NULL "
        "AND items.inactive_at IS NULL AND items.ai_score >= channels.minimum_score "
        f"AND {_DISPLAY_SCORE} >= ? "
        "ORDER BY items.ai_score DESC, items.id ASC",
        (channel_id, minimum_score),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def mark_dashboard_signals_read(
    conn: sqlite3.Connection,
    *,
    minimum_score: float | None = None,
    published_from: str | None = None,
    published_to: str | None = None,
    read_state: str = "all",
) -> list[int]:
    """Marks the matching featured stories read and returns their ids."""
    where, params = _dashboard_signal_filters(
        minimum_score=minimum_score,
        published_from=published_from,
        published_to=published_to,
        read_state=read_state,
    )
    rows = conn.execute(
        "UPDATE items SET is_read = 1 WHERE is_read = 0 AND id IN ("
        "SELECT items.id FROM items "
        "JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        f"WHERE {' AND '.join(where)}) RETURNING id",
        params,
    ).fetchall()
    conn.commit()
    return [row[0] for row in rows]


def count_dashboard_signals(
    conn: sqlite3.Connection,
    minimum_score: float | None = None,
    published_from: str | None = None,
    published_to: str | None = None,
    read_state: str = "all",
    channel_id: int | None = None,
    keep_item_id: int | None = None,
) -> int:
    where, params = _dashboard_signal_filters(
        minimum_score=minimum_score,
        published_from=published_from,
        published_to=published_to,
        read_state=read_state,
        channel_id=channel_id,
        keep_item_id=keep_item_id,
    )
    return conn.execute(
        "SELECT COUNT(*) FROM items "
        "JOIN sources ON sources.id = items.source_id "
        "JOIN channels ON channels.id = sources.channel_id "
        "LEFT JOIN votes ON votes.item_id = items.id "
        f"WHERE {' AND '.join(where)}",
        params,
    ).fetchone()[0]


def _dashboard_signal_filters(
    *,
    minimum_score: float | None,
    published_from: str | None,
    published_to: str | None,
    read_state: str,
    channel_id: int | None = None,
    keep_item_id: int | None = None,
) -> tuple[list[str], list]:
    where = [
        "channels.kind = 'editorial'",
        "items.superseded_at IS NULL",
        "items.ai_summary IS NOT NULL",
        "items.ai_score >= channels.minimum_score",
    ]
    params: list = []
    if channel_id is not None:
        where.append("channels.id = ?")
        params.append(channel_id)
    if minimum_score is not None:
        where.append("items.ai_score >= ?")
        params.append(minimum_score)
    window_where, window_params = _publication_time_filters(published_from, published_to)
    where.extend(window_where)
    params.extend(window_params)
    # What the Owner has dealt with drops out: a story judged not relevant, and a read or unread
    # one outside the chosen state. A kept story stays for the render right after the Owner
    # judged it, so it does not vanish from under its reason field.
    state = ["(votes.value IS NULL OR votes.value != -1)"]
    if read_state == "read":
        state.append("items.is_read = 1")
    elif read_state == "unread":
        state.append("items.is_read = 0")
    if keep_item_id is None:
        where.extend(state)
    else:
        where.append(f"(({' AND '.join(state)}) OR items.id = ?)")
        params.append(keep_item_id)
    return where, params
