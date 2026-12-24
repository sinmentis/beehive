import sqlite3

import pytest

from beehive.db.channels import create_channel
from beehive.db.connection import connect, init_schema
from beehive.db.email_groups import (assign_channel, create_email_group, delete_email_group,
                                      get_channel_group, get_email_group,
                                      get_monitor_minimum_discount, list_email_groups,
                                      list_member_channels, mark_checked, mark_sent,
                                      set_monitor_minimum_discount, unassign_channel,
                                      update_email_group)


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "test.db"))
    init_schema(c)
    return c


def test_create_and_get_email_group(conn):
    group_id = create_email_group(
        conn, "Weekly roundup", subject_template="Weekly · {date}",
        recipient_email="owner@example.com", send_interval_hours=168)
    group = get_email_group(conn, group_id)
    assert group["name"] == "Weekly roundup"
    assert group["subject_template"] == "Weekly · {date}"
    assert group["recipient_email"] == "owner@example.com"
    assert group["send_interval_hours"] == 168
    assert group["last_sent_at"] is None


def test_create_email_group_defaults(conn):
    group_id = create_email_group(conn, "Weekly roundup")
    group = get_email_group(conn, group_id)
    assert group["subject_template"] == ""
    assert group["recipient_email"] is None
    assert group["send_interval_hours"] == 24


def test_get_email_group_returns_none_for_missing_group(conn):
    assert get_email_group(conn, 999) is None


def test_list_email_groups_orders_by_id(conn):
    # A fresh DB already contains one migration-created "Default" email group (see
    # _migrate_default_email_group) -- assert only that newly created groups are appended
    # after whatever already exists, in id order.
    existing_ids = [g["id"] for g in list_email_groups(conn)]
    first = create_email_group(conn, "A")
    second = create_email_group(conn, "B")
    groups = list_email_groups(conn)
    assert [g["id"] for g in groups] == existing_ids + [first, second]


def test_update_email_group_changes_fields(conn):
    group_id = create_email_group(conn, "Weekly roundup", send_interval_hours=24)
    update_email_group(
        conn, group_id, "Renamed", "New subject · {date}", "new@example.com", 168)
    group = get_email_group(conn, group_id)
    assert group["name"] == "Renamed"
    assert group["subject_template"] == "New subject · {date}"
    assert group["recipient_email"] == "new@example.com"
    assert group["send_interval_hours"] == 168


def test_update_email_group_blank_recipient_clears_override(conn):
    group_id = create_email_group(conn, "Weekly roundup", recipient_email="owner@example.com")
    update_email_group(conn, group_id, "Weekly roundup", "", "", 24)
    assert get_email_group(conn, group_id)["recipient_email"] is None


def _monitor_group(conn, name="Deals"):
    group_id = create_email_group(conn, name)
    channel_id = create_channel(conn, f"{name} monitor", "", kind="monitor")
    assign_channel(conn, group_id, channel_id)
    return group_id, channel_id


def test_monitor_discount_is_a_separate_policy_that_survives_group_edits(conn):
    group_id, _ = _monitor_group(conn)
    set_monitor_minimum_discount(conn, group_id, 30)
    update_email_group(conn, group_id, "Renamed", "", None, 24)
    assert get_monitor_minimum_discount(conn, group_id) == 30
    assert "minimum_discount_percent" not in get_email_group(conn, group_id)

    set_monitor_minimum_discount(conn, group_id, 0)
    assert get_monitor_minimum_discount(conn, group_id) is None


@pytest.mark.parametrize("value", [-1, 101, 30.5, True, "30"])
def test_monitor_discount_rejects_invalid_values(conn, value):
    group_id, _ = _monitor_group(conn)
    set_monitor_minimum_discount(conn, group_id, 30)
    with pytest.raises(ValueError, match="minimum_discount_percent"):
        set_monitor_minimum_discount(conn, group_id, value)
    assert get_monitor_minimum_discount(conn, group_id) == 30


def test_text_only_group_cannot_hold_a_monitor_policy(conn):
    group_id = create_email_group(conn, "Daily news")
    assign_channel(conn, group_id, create_channel(conn, "News", "", kind="editorial"))
    with pytest.raises(ValueError, match="Monitor channel"):
        set_monitor_minimum_discount(conn, group_id, 30)
    # The schema holds the rule for writers that skip the API.
    with pytest.raises(sqlite3.IntegrityError, match="Monitor channel"):
        conn.execute(
            "INSERT INTO email_group_monitor_policies VALUES (?, 30)", (group_id,))
    conn.rollback()
    set_monitor_minimum_discount(conn, group_id, 0)
    assert get_monitor_minimum_discount(conn, group_id) is None


@pytest.mark.parametrize("remove", ["unassign", "move", "delete_channel"])
def test_policy_goes_with_the_last_monitor_channel(conn, remove):
    group_id, channel_id = _monitor_group(conn)
    assign_channel(conn, group_id, create_channel(conn, "News", "", kind="editorial"))
    set_monitor_minimum_discount(conn, group_id, 30)
    if remove == "unassign":
        unassign_channel(conn, channel_id)
    elif remove == "move":
        assign_channel(conn, create_email_group(conn, "Other"), channel_id)
    else:
        conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        conn.commit()
    assert get_monitor_minimum_discount(conn, group_id) is None


def test_policy_stays_while_another_monitor_channel_remains(conn):
    group_id, channel_id = _monitor_group(conn)
    assign_channel(conn, group_id, create_channel(conn, "Second", "", kind="monitor"))
    set_monitor_minimum_discount(conn, group_id, 30)
    unassign_channel(conn, channel_id)
    assert get_monitor_minimum_discount(conn, group_id) == 30


def test_delete_email_group_removes_it(conn):
    group_id = create_email_group(conn, "Weekly roundup")
    delete_email_group(conn, group_id)
    assert get_email_group(conn, group_id) is None


def test_delete_email_group_leaves_member_channels_intact(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    group_id = create_email_group(conn, "Weekly roundup")
    assign_channel(conn, group_id, channel_id)

    delete_email_group(conn, group_id)

    assert get_channel_group(conn, channel_id) is None
    conn.execute("SELECT 1 FROM channels WHERE id = ?", (channel_id,)).fetchone()


def test_assign_channel_adds_membership(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    group_id = create_email_group(conn, "Weekly roundup")
    assign_channel(conn, group_id, channel_id)
    assert get_channel_group(conn, channel_id)["id"] == group_id
    assert [c["id"] for c in list_member_channels(conn, group_id)] == [channel_id]


def test_assign_channel_moves_between_groups(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    first_group = create_email_group(conn, "Weekly roundup")
    second_group = create_email_group(conn, "Monthly digest")
    assign_channel(conn, first_group, channel_id)

    assign_channel(conn, second_group, channel_id)

    assert get_channel_group(conn, channel_id)["id"] == second_group
    assert list_member_channels(conn, first_group) == []
    assert [c["id"] for c in list_member_channels(conn, second_group)] == [channel_id]


def test_unassign_channel_removes_membership(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    group_id = create_email_group(conn, "Weekly roundup")
    assign_channel(conn, group_id, channel_id)

    unassign_channel(conn, channel_id)

    assert get_channel_group(conn, channel_id) is None
    assert list_member_channels(conn, group_id) == []


def test_get_channel_group_returns_none_when_unassigned(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    assert get_channel_group(conn, channel_id) is None


def test_deleting_a_channel_removes_its_group_membership(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    group_id = create_email_group(conn, "Weekly roundup")
    assign_channel(conn, group_id, channel_id)

    conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
    conn.commit()

    assert list_member_channels(conn, group_id) == []


def test_mark_sent_updates_last_sent_at(conn):
    group_id = create_email_group(conn, "Weekly roundup")
    mark_sent(conn, group_id, "2026-07-13T20:00:00+00:00")
    group = get_email_group(conn, group_id)
    assert group["last_sent_at"] == "2026-07-13T20:00:00+00:00"
    assert group["last_checked_at"] == "2026-07-13T20:00:00+00:00"


def test_mark_checked_does_not_claim_an_email_was_sent(conn):
    group_id = create_email_group(conn, "Weekly roundup")

    mark_checked(conn, group_id, "2026-07-13T20:00:00+00:00")

    group = get_email_group(conn, group_id)
    assert group["last_checked_at"] == "2026-07-13T20:00:00+00:00"
    assert group["last_sent_at"] is None


def test_reassigning_a_channel_to_its_own_group_keeps_the_discount_policy(conn):
    """Taking the group's only Monitor Channel out and putting it back fired the trigger that
    drops the policy, so saving an unchanged delivery form reset the discount."""
    channel_id = create_channel(conn, "Deals", "deals", kind="monitor")
    group_id = create_email_group(conn, "Weekly")
    assign_channel(conn, group_id, channel_id)
    set_monitor_minimum_discount(conn, group_id, 30)

    assign_channel(conn, group_id, channel_id)

    assert get_monitor_minimum_discount(conn, group_id) == 30
    assert [row["id"] for row in list_member_channels(conn, group_id)] == [channel_id]
