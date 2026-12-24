import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from beehive.connectors.base import RawItem
from beehive.db.admin_actions import (
    _FETCH_STATE_COLUMNS,
    _pack,
    _unpack,
    clear_channel_with_undo,
    delete_channel_with_undo,
    delete_email_group_with_undo,
    delete_source_with_undo,
    list_admin_actions,
    record_admin_action,
    undo_admin_action,
)
from beehive.db.channels import create_channel
from beehive.db.connection import connect, init_schema
from beehive.db.email_groups import (
    assign_channel,
    create_email_group,
    get_monitor_minimum_discount,
    set_monitor_minimum_discount,
)
from beehive.db.items import insert_new
from beehive.db.sources import (
    create_source,
    delete_source,
    get_source,
    record_fetch_error,
    record_fetch_success,
    reset_fetch_state_by_channel,
    set_source_paused,
    set_retire_hold,
    update_source,
)


@pytest.fixture
def conn(tmp_path):
    connection = connect(str(tmp_path / "test.db"))
    init_schema(connection)
    return connection


def _channel_content(conn):
    channel_id = create_channel(conn, "News", "profile")
    source_id = create_source(
        conn,
        channel_id,
        "reddit_subreddit",
        {"subreddit": "nz"},
    )
    insert_new(
        conn,
        source_id,
        RawItem(
            external_id="one",
            title="One",
            url="https://example.com/one",
        ),
    )
    item_id = conn.execute(
        "SELECT id FROM items WHERE source_id = ?",
        (source_id,),
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO votes (item_id, value) VALUES (?, 1)",
        (item_id,),
    )
    conn.execute(
        """
        INSERT INTO deep_reads (item_id, status, request_version, requested_at)
        VALUES (?, 'pending', 1, ?)
        """,
        (item_id, "2026-07-01T00:00:00+00:00"),
    )
    group_id = create_email_group(conn, "Daily", "owner@example.com", 24)
    assign_channel(conn, group_id, channel_id)
    conn.commit()
    return channel_id, source_id, item_id


def test_channel_delete_can_restore_cascading_content(conn):
    channel_id, source_id, item_id = _channel_content(conn)

    action_id = delete_channel_with_undo(
        conn,
        channel_id,
        target_label="News",
    )

    assert conn.execute(
        "SELECT 1 FROM channels WHERE id = ?", (channel_id,)
    ).fetchone() is None
    action = list_admin_actions(conn)[0]
    assert action["id"] == action_id
    assert action["detail"]["items"] == 1
    assert action["can_undo"] is True

    undo_admin_action(conn, action_id)

    assert conn.execute(
        "SELECT 1 FROM channels WHERE id = ?", (channel_id,)
    ).fetchone()
    assert conn.execute(
        "SELECT 1 FROM sources WHERE id = ?", (source_id,)
    ).fetchone()
    assert conn.execute(
        "SELECT 1 FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    assert conn.execute(
        "SELECT value FROM votes WHERE item_id = ?", (item_id,)
    ).fetchone()["value"] == 1
    assert conn.execute(
        "SELECT 1 FROM deep_reads WHERE item_id = ?", (item_id,)
    ).fetchone()
    assert conn.execute(
        "SELECT 1 FROM email_group_channels WHERE channel_id = ?",
        (channel_id,),
    ).fetchone()
    assert list_admin_actions(conn)[0]["can_undo"] is False


def test_clear_channel_restores_items_and_source_fetch_state(conn):
    channel_id, source_id, item_id = _channel_content(conn)
    record_fetch_success(conn, source_id, "2026-07-02T00:00:00+00:00", 12, 3)

    action_id, cleared = clear_channel_with_undo(
        conn,
        channel_id,
        target_label="News",
    )

    assert cleared == 1
    assert conn.execute(
        "SELECT 1 FROM items WHERE id = ?", (item_id,)
    ).fetchone() is None
    assert conn.execute(
        "SELECT last_fetch_at FROM sources WHERE id = ?", (source_id,)
    ).fetchone()["last_fetch_at"] is None

    undo_admin_action(conn, action_id)

    assert conn.execute(
        "SELECT 1 FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    source = conn.execute(
        "SELECT last_fetch_at, last_fetch_status FROM sources WHERE id = ?",
        (source_id,),
    ).fetchone()
    assert source["last_fetch_at"] == "2026-07-02T00:00:00+00:00"
    assert source["last_fetch_status"] == "ok"


def test_clear_channel_resets_source_health_and_undo_restores_it(conn):
    channel_id, source_id, _ = _channel_content(conn)
    for attempt in ("2026-07-02T00:00:00+00:00", "2026-07-03T00:00:00+00:00"):
        record_fetch_error(conn, source_id, "HTTP 429", attempt, error_kind="transient")
    set_retire_hold(conn, source_id, held_at="2026-07-03T00:00:00+00:00", count=40)

    action_id, _ = clear_channel_with_undo(conn, channel_id, target_label="News")

    source = get_source(conn, source_id)
    # A cleared Channel starts fresh: no long backoff, no hold pointing at deleted listings.
    assert source["consecutive_failures"] == 0
    assert source["last_fetch_error_kind"] is None
    assert source["retire_hold_at"] is None
    assert source["retire_hold_count"] is None

    undo_admin_action(conn, action_id)

    source = get_source(conn, source_id)
    assert source["consecutive_failures"] == 2
    assert source["last_fetch_error_kind"] == "transient"
    assert source["retire_hold_count"] == 40


def test_source_delete_can_restore_source_and_items(conn):
    _, source_id, item_id = _channel_content(conn)

    action_id = delete_source_with_undo(
        conn,
        source_id,
        target_label="r/nz",
    )
    assert conn.execute(
        "SELECT 1 FROM sources WHERE id = ?", (source_id,)
    ).fetchone() is None

    undo_admin_action(conn, action_id)

    assert conn.execute(
        "SELECT 1 FROM sources WHERE id = ?", (source_id,)
    ).fetchone()
    assert conn.execute(
        "SELECT 1 FROM items WHERE id = ?", (item_id,)
    ).fetchone()


def test_email_group_delete_restores_group_and_memberships(conn):
    channel_id, _, _ = _channel_content(conn)
    group_id = conn.execute(
        "SELECT email_group_id FROM email_group_channels WHERE channel_id = ?",
        (channel_id,),
    ).fetchone()["email_group_id"]

    action_id = delete_email_group_with_undo(
        conn,
        group_id,
        target_label="Daily",
    )
    assert conn.execute(
        "SELECT 1 FROM email_groups WHERE id = ?",
        (group_id,),
    ).fetchone() is None

    undo_admin_action(conn, action_id)

    assert conn.execute(
        "SELECT 1 FROM email_groups WHERE id = ?",
        (group_id,),
    ).fetchone()
    assert conn.execute(
        """
        SELECT 1
        FROM email_group_channels
        WHERE email_group_id = ? AND channel_id = ?
        """,
        (group_id, channel_id),
    ).fetchone()


@pytest.mark.parametrize("deleted", ["group", "channel"])
def test_undo_restores_the_monitor_policy_its_delete_removed(conn, deleted):
    group_id = create_email_group(conn, "Deals")
    store = create_channel(conn, "Store", "", kind="monitor")
    assign_channel(conn, group_id, store)
    set_monitor_minimum_discount(conn, group_id, 30)

    if deleted == "group":
        action_id = delete_email_group_with_undo(conn, group_id, target_label="Deals")
    else:
        action_id = delete_channel_with_undo(conn, store, target_label="Store")
    assert get_monitor_minimum_discount(conn, group_id) is None

    undo_admin_action(conn, action_id)

    assert get_monitor_minimum_discount(conn, group_id) == 30


def test_undo_of_a_schema_9_group_delete_skips_the_dropped_discount_column(conn):
    group_id = create_email_group(conn, "Old")
    action_id = delete_email_group_with_undo(conn, group_id, target_label="Old")
    packed = conn.execute(
        "SELECT undo_payload FROM admin_actions WHERE id = ?", (action_id,)).fetchone()[0]
    payload = _unpack(packed)
    payload["email_groups"][0]["minimum_discount_percent"] = 30
    payload.pop("email_group_monitor_policies")
    conn.execute(
        "UPDATE admin_actions SET undo_payload = ? WHERE id = ?", (_pack(payload), action_id))
    conn.commit()

    undo_admin_action(conn, action_id)

    assert conn.execute("SELECT 1 FROM email_groups WHERE id = ?", (group_id,)).fetchone()


def test_undo_rejects_expired_action(conn):
    channel_id, _, _ = _channel_content(conn)
    action_id = delete_channel_with_undo(conn, channel_id, target_label="News")
    conn.execute(
        "UPDATE admin_actions SET undo_expires_at = ? WHERE id = ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), action_id),
    )
    conn.commit()

    with pytest.raises(ValueError, match="expired"):
        undo_admin_action(conn, action_id)
    assert list_admin_actions(conn)[0]["can_undo"] is False


def test_undo_rejects_already_recovered_action(conn):
    channel_id, _, _ = _channel_content(conn)
    action_id = delete_channel_with_undo(conn, channel_id, target_label="News")
    undo_admin_action(conn, action_id)

    with pytest.raises(ValueError, match="already undone"):
        undo_admin_action(conn, action_id)


def test_restore_conflict_rolls_back_every_partial_write(conn):
    channel_id, source_id, _ = _channel_content(conn)
    action_id = delete_channel_with_undo(conn, channel_id, target_label="News")

    replacement_channel_id = create_channel(conn, "Replacement", "profile")
    conflicting_source_id = create_source(
        conn,
        replacement_channel_id,
        "reddit_subreddit",
        {"subreddit": "replacement"},
    )
    conn.execute(
        "UPDATE sources SET id = ? WHERE id = ?",
        (source_id, conflicting_source_id),
    )
    conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        undo_admin_action(conn, action_id)

    assert conn.execute(
        "SELECT 1 FROM channels WHERE id = ?",
        (channel_id,),
    ).fetchone() is None
    conflict = conn.execute(
        "SELECT channel_id FROM sources WHERE id = ?",
        (source_id,),
    ).fetchone()
    assert conflict["channel_id"] == replacement_channel_id
    assert list_admin_actions(conn)[0]["can_undo"] is True


def _item_id(conn, source_id, external_id):
    row = conn.execute(
        "SELECT id FROM items WHERE source_id = ? AND external_id = ?", (source_id, external_id)
    ).fetchone()
    return row["id"] if row else None


def _collect(conn, source_id, *external_ids):
    for external_id in external_ids:
        insert_new(
            conn,
            source_id,
            RawItem(
                external_id=external_id, title=external_id, url=f"https://example.com/{external_id}"
            ),
        )


def test_clear_can_be_undone_after_the_same_stories_were_collected_again(conn):
    channel_id, source_id, item_id = _channel_content(conn)
    conn.execute(
        "INSERT INTO auction_watches (item_id, watched_at) VALUES (?, '2026-07-01T00:00:00+00:00')",
        (item_id,),
    )
    conn.commit()
    action_id, _ = clear_channel_with_undo(conn, channel_id, target_label="News")
    _collect(conn, source_id, "one", "new")

    result = undo_admin_action(conn, action_id)

    assert result["not_restored"] == []
    assert _item_id(conn, source_id, "one") == item_id
    assert _item_id(conn, source_id, "new") is not None
    for table in ("votes", "deep_reads", "auction_watches"):
        assert conn.execute(
            f"SELECT 1 FROM {table} WHERE item_id = ?", (item_id,)
        ).fetchone(), table


def test_what_the_owner_did_after_the_clear_wins_over_the_undo_copy(conn):
    channel_id, source_id, item_id = _channel_content(conn)
    conn.execute(
        "UPDATE deep_reads SET status = 'ready', result_json = '{\"old\": 1}' WHERE item_id = ?",
        (item_id,),
    )
    conn.commit()
    action_id, _ = clear_channel_with_undo(conn, channel_id, target_label="News")
    _collect(conn, source_id, "one")
    copy_id = _item_id(conn, source_id, "one")
    conn.execute("INSERT INTO votes (item_id, value, reason) VALUES (?, -1, 'no')", (copy_id,))
    conn.execute(
        "INSERT INTO deep_reads (item_id, status, request_version, requested_at) "
        "VALUES (?, 'failed', 3, '2026-07-05T00:00:00+00:00')",
        (copy_id,),
    )
    conn.execute(
        "INSERT INTO auction_watches (item_id, watched_at) VALUES (?, '2026-07-05T00:00:00+00:00')",
        (copy_id,),
    )
    conn.execute("UPDATE items SET is_read = 1 WHERE id = ?", (copy_id,))
    conn.commit()

    undo_admin_action(conn, action_id)

    assert _item_id(conn, source_id, "one") == item_id
    vote = conn.execute("SELECT * FROM votes WHERE item_id = ?", (item_id,)).fetchone()
    assert (vote["value"], vote["reason"]) == (-1, "no")
    deep_read = conn.execute("SELECT * FROM deep_reads WHERE item_id = ?", (item_id,)).fetchone()
    # The newer attempt never finished a brief, so the saved one is not thrown away with it.
    assert (deep_read["status"], deep_read["request_version"]) == ("failed", 3)
    assert deep_read["result_json"] == '{"old": 1}'
    assert conn.execute(
        "SELECT 1 FROM auction_watches WHERE item_id = ?", (item_id,)).fetchone()
    assert conn.execute(
        "SELECT is_read FROM items WHERE id = ?", (item_id,)).fetchone()["is_read"] == 1


def test_undoing_a_clear_keeps_later_source_edits(conn):
    channel_id, source_id, _ = _channel_content(conn)
    record_fetch_success(conn, source_id, "2026-07-02T00:00:00+00:00", 12, 3)
    action_id, _ = clear_channel_with_undo(conn, channel_id, target_label="News")
    update_source(conn, source_id, "reddit_subreddit", {"subreddit": "newzealand"}, name="NZ")
    set_source_paused(conn, source_id, True, now_iso="2026-07-03T00:00:00+00:00")

    undo_admin_action(conn, action_id)

    source = get_source(conn, source_id)
    assert source["name"] == "NZ"
    assert source["config"] == '{"subreddit": "newzealand"}'
    assert source["paused_at"] == "2026-07-03T00:00:00+00:00"
    assert source["last_fetch_at"] == "2026-07-02T00:00:00+00:00"


def test_undoing_a_clear_does_not_bring_back_a_source_removed_since(conn):
    channel_id, source_id, item_id = _channel_content(conn)
    other_id = create_source(conn, channel_id, "reddit_subreddit", {"subreddit": "other"})
    _collect(conn, other_id, "two")
    action_id, _ = clear_channel_with_undo(conn, channel_id, target_label="News")
    delete_source(conn, other_id)

    result = undo_admin_action(conn, action_id)

    assert result["not_restored"] == ["sources"]
    assert list_admin_actions(conn)[0]["detail"]["not_restored"] == ["sources"]
    assert get_source(conn, other_id) is None
    assert _item_id(conn, source_id, "one") == item_id


def test_undo_restores_every_fetch_column_a_clear_resets(conn):
    channel_id, source_id, _ = _channel_content(conn)
    conn.execute(
        f"UPDATE sources SET {', '.join(f'{column} = 7' for column in _FETCH_STATE_COLUMNS)}")
    conn.commit()
    before = dict(get_source(conn, source_id))

    reset_fetch_state_by_channel(conn, channel_id)

    after = get_source(conn, source_id)
    changed = {column for column in before if before[column] != after[column]}
    assert changed - {"baseline_pending"} == set(_FETCH_STATE_COLUMNS)


def test_undoing_a_clear_of_a_deleted_channel_is_refused_and_stays_available(conn):
    channel_id, _, item_id = _channel_content(conn)
    clear_id, _ = clear_channel_with_undo(conn, channel_id, target_label="News")
    delete_id = delete_channel_with_undo(conn, channel_id, target_label="News")

    with pytest.raises(ValueError, match="no longer exists"):
        undo_admin_action(conn, clear_id)
    undo_admin_action(conn, delete_id)
    undo_admin_action(conn, clear_id)

    assert conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone()


def test_undoing_a_channel_delete_after_its_group_was_deleted(conn):
    group_id = create_email_group(conn, "Deals")
    store = create_channel(conn, "Store", "", kind="monitor")
    assign_channel(conn, group_id, store)
    set_monitor_minimum_discount(conn, group_id, 30)
    channel_action = delete_channel_with_undo(conn, store, target_label="Store")
    group_action = delete_email_group_with_undo(conn, group_id, target_label="Deals")

    result = undo_admin_action(conn, channel_action)

    assert result["not_restored"] == ["group"]
    assert conn.execute("SELECT 1 FROM channels WHERE id = ?", (store,)).fetchone()
    assert undo_admin_action(conn, group_action)["not_restored"] == []


def test_undoing_a_group_delete_leaves_a_moved_channel_in_its_newer_group(conn):
    group_id = create_email_group(conn, "Deals")
    moved = create_channel(conn, "Moved", "", kind="monitor")
    kept = create_channel(conn, "Kept", "")
    assign_channel(conn, group_id, moved)
    assign_channel(conn, group_id, kept)
    set_monitor_minimum_discount(conn, group_id, 30)
    action_id = delete_email_group_with_undo(conn, group_id, target_label="Deals")
    newer = create_email_group(conn, "Newer")
    assign_channel(conn, newer, moved)

    result = undo_admin_action(conn, action_id)

    assert result["not_restored"] == ["group_channels", "discount"]
    memberships = {
        row["channel_id"]: row["email_group_id"]
        for row in conn.execute("SELECT * FROM email_group_channels")
    }
    assert memberships == {moved: newer, kept: group_id}


@pytest.mark.parametrize("operation", ["channel", "clear", "source", "group"])
def test_nothing_can_be_written_between_the_undo_copy_and_the_delete(
    conn, tmp_path, monkeypatch, operation
):
    channel_id, source_id, _ = _channel_content(conn)
    group_id = conn.execute("SELECT id FROM email_groups").fetchone()["id"]
    other = connect(str(tmp_path / "test.db"))
    other.execute("PRAGMA busy_timeout=0")
    blocked = []

    def pack_while_another_process_writes(payload):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            _collect(other, source_id, "late")
        blocked.append(operation)
        return _pack(payload)

    monkeypatch.setattr(
        "beehive.db.admin_actions._pack", pack_while_another_process_writes)
    run = {
        "channel": lambda: delete_channel_with_undo(conn, channel_id, target_label="News"),
        "clear": lambda: clear_channel_with_undo(conn, channel_id, target_label="News"),
        "source": lambda: delete_source_with_undo(conn, source_id, target_label="r/nz"),
        "group": lambda: delete_email_group_with_undo(conn, group_id, target_label="Daily"),
    }[operation]
    run()

    assert blocked == [operation]
    other.close()


def test_an_action_that_can_be_undone_stays_listed_behind_newer_ones(conn):
    channel_id, _, _ = _channel_content(conn)
    deleted = delete_channel_with_undo(conn, channel_id, target_label="News")
    for index in range(30):
        record_admin_action(
            conn, action_type="channel_updated", target_type="channel",
            target_id=index, target_label=str(index),
        )

    actions = list_admin_actions(conn)
    assert len(actions) == 26
    assert actions[-1]["id"] == deleted and actions[-1]["can_undo"] is True

    undo_admin_action(conn, deleted)
    assert deleted not in {action["id"] for action in list_admin_actions(conn)}


@pytest.mark.parametrize("remove", [clear_channel_with_undo, delete_channel_with_undo])
def test_a_channel_with_more_items_than_sqlite_binds_values_can_be_removed_and_restored(
    conn, remove
):
    channel_id, source_id, _ = _channel_content(conn)
    _collect(conn, source_id, *(f"more-{index}" for index in range(50)))
    before = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 40)

    result = remove(conn, channel_id, target_label="News")
    undo_admin_action(conn, result[0] if isinstance(result, tuple) else result)

    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM votes").fetchone()[0] == 1


@pytest.mark.parametrize("remove", [clear_channel_with_undo, delete_channel_with_undo])
def test_an_undo_copy_made_before_the_schema_11_upgrade_still_restores(conn, remove):
    channel_id, source_id, item_id = _channel_content(conn)
    result = remove(conn, channel_id, target_label="News")
    action_id = result[0] if isinstance(result, tuple) else result
    payload = _unpack(conn.execute(
        "SELECT undo_payload FROM admin_actions WHERE id = ?", (action_id,)).fetchone()[0])
    for table, column in (
        ("sources", "baseline_pending"), ("items", "ranking_failures"),
        ("deep_reads", "attempt_count"),
    ):
        assert payload[table]
        for row in payload[table]:
            del row[column]
    conn.execute(
        "UPDATE admin_actions SET undo_payload = ? WHERE id = ?", (_pack(payload), action_id))
    conn.commit()

    undo_admin_action(conn, action_id)

    assert get_source(conn, source_id)["baseline_pending"] == 0
    assert conn.execute(
        "SELECT ranking_failures FROM items WHERE id = ?", (item_id,)).fetchone()[0] == 0
    assert conn.execute(
        "SELECT attempt_count FROM deep_reads WHERE item_id = ?", (item_id,)).fetchone()[0] == 0
