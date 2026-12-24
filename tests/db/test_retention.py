"""What the daily retention pass removes, and what it must leave alone."""
from datetime import datetime, timedelta, timezone

import pytest

from beehive.collector.jobs import run_retention_job
from beehive.connectors.base import RawItem
from beehive.db.admin_actions import clear_channel_with_undo, list_admin_actions
from beehive.db.channels import create_channel
from beehive.db.connection import connect, init_schema
from beehive.db.items import insert_new_returning_id, update_ai_ranking_by_id
from beehive.db.ranking_requests import (
    cancel_ranking_request,
    create_ranking_request,
    get_ranking_request,
)
from beehive.db.retention import prune
from beehive.db.sessions import create_session, get_session
from beehive.db.sources import create_source

NOW = datetime.now(timezone.utc)


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "test.db"))
    init_schema(c)
    return c


def _channel(conn, items=1):
    channel_id = create_channel(conn, f"News {items}", "profile")
    source_id = create_source(conn, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for n in range(items):
        item_id = insert_new_returning_id(
            conn, source_id, RawItem(external_id=str(n), title="t", url="https://x"))
        update_ai_ranking_by_id(conn, item_id, 90, "s", "r")
    return channel_id


def _payloads(conn):
    return [row[0] is not None for row in conn.execute(
        "SELECT undo_payload FROM admin_actions ORDER BY id")]


def test_undo_copies_go_once_their_seven_days_are_over(conn):
    clear_channel_with_undo(conn, _channel(conn), target_label="News")

    assert prune(conn, NOW + timedelta(days=6)).undo_copies == 0
    assert _payloads(conn) == [True]
    assert prune(conn, NOW + timedelta(days=8)).undo_copies == 1
    assert _payloads(conn) == [False]
    # The action itself stays in the admin's log.
    [action] = list_admin_actions(conn)
    assert action["can_undo"] is False


def test_items_of_old_finished_rule_jobs_go_in_batches_and_the_job_stays(conn):
    old, waiting = _channel(conn, items=450), _channel(conn, items=2)
    finished = create_ranking_request(conn, old, mode="apply", profile="profile", now=NOW)
    cancel_ranking_request(conn, finished["id"], NOW)
    queued = create_ranking_request(conn, waiting, mode="apply", profile="profile", now=NOW)
    pauses = []

    assert prune(conn, NOW + timedelta(days=29)).ranking_items == 0
    assert prune(conn, NOW + timedelta(days=31), pause=pauses.append).ranking_items == 450

    assert len(pauses) == 2  # 200 + 200 + 50 rows
    assert get_ranking_request(conn, finished["id"])["status"] == "cancelled"
    assert conn.execute(
        "SELECT COUNT(*) FROM ranking_request_items WHERE request_id = ?", (queued["id"],)
    ).fetchone()[0] == 2


def test_the_job_removes_expired_sessions_and_keeps_live_ones(conn, tmp_path):
    create_session(conn, "old", "csrf", (NOW - timedelta(hours=1)).isoformat())
    create_session(conn, "live", "csrf", (NOW + timedelta(days=1)).isoformat())

    run_retention_job(str(tmp_path / "test.db"))

    assert get_session(conn, "old") is None
    assert get_session(conn, "live") is not None
