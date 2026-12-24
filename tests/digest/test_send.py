"""End-to-end tests for the event-driven Email Group send. Content comes only from ready,
unsuppressed, undelivered item_events -- never from an item's fetched_at watermark -- so a
deployment can never backfill historical rows into an email. Each due group sends at most one
email covering every member Channel with something to say, marks exactly the included event ids
delivered, and advances its checkpoints; an empty evaluation advances only last_checked_at."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import beehive.connectors.builtin  # noqa: F401 (registers the tracker adapters)
from beehive.channels.collection import ChannelCollection
from beehive.connectors.base import RawItem
from beehive.db.channels import create_channel, get_channel
from beehive.db.connection import connect, init_schema
from beehive.db.deep_reads import claim_deep_read, complete_deep_read_success, request_deep_read
from beehive.db.email_groups import (
    assign_channel, create_email_group, get_email_group, mark_sent, set_monitor_minimum_discount,
)
from beehive.db.item_events import (
    mark_events_delivered,
    mark_item_events_ready,
    record_or_coalesce_event,
    suppress_item_events,
)
from beehive.db.items import insert_new, insert_new_returning_id, update_ai_ranking_by_id
from beehive.db.sources import (
    create_source,
    record_fetch_error,
    record_fetch_success,
    set_retire_hold,
    set_source_paused,
)
from beehive.digest.send import (
    build_email_group_delivery_status,
    build_email_group_digest_preview,
    send_email_group_digests,
)
from beehive.email_routing import ResolvedRecipient
from beehive.localization import localizer_for
from beehive.site_links import save_site_url

DEFAULT_RECIPIENT = ResolvedRecipient("default@example.com", "database")
RUN_TIME = datetime(2026, 7, 13, 20, 0, tzinfo=timezone.utc)
_SENT_AT = RUN_TIME.isoformat()
_EN = localizer_for("en")
_ZH = localizer_for("zh-CN")

_REDDIT = ("reddit_subreddit", {"subreddit": "x"})
_SHOPIFY = ("shopify_collection", {"collection_url": "https://s.example.com/collections/outlet"})
_AUCTIONS = ("all_about_auctions", {"url": "https://auctions.example.com"})


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "test.db"))
    init_schema(c)
    return c


def _make_group(conn, *channel_ids, name="Group", subject_template="Digest \u00b7 {date}",
                recipient_email=None, send_interval_hours=24, minimum_discount_percent=0):
    group_id = create_email_group(
        conn, name, subject_template=subject_template,
        recipient_email=recipient_email, send_interval_hours=send_interval_hours)
    for channel_id in channel_ids:
        assign_channel(conn, group_id, channel_id)
    set_monitor_minimum_discount(conn, group_id, minimum_discount_percent)
    return group_id


def _stage_event(conn, source_id, external_id, *, title="Item", url="https://x",
                 raw_metadata=None, event_type="discovered", payload=None,
                 score=90, summary="summary", observed_at="2026-07-13T00:00:00",
                 ready=True, ready_at="2026-07-13T01:00:00"):
    """Mirror the collector: insert an item, record its AI score, stage one actionable event, and
    (by default) settle it ready as AI scoring would. Returns (item_id, event_id)."""
    item_id = insert_new_returning_id(
        conn, source_id,
        RawItem(external_id=external_id, title=title, url=url,
                raw_metadata=raw_metadata or {}))
    update_ai_ranking_by_id(conn, item_id, score=score, summary=summary, rationale="r")
    event_id = record_or_coalesce_event(conn, item_id, event_type, payload or {}, observed_at)
    if ready:
        mark_item_events_ready(conn, item_id, ready_at)
    return item_id, event_id


def _group_row(conn, group_id):
    return conn.execute(
        "SELECT last_sent_at, last_checked_at, last_error, last_error_at "
        "FROM email_groups WHERE id = ?",
        (group_id,)).fetchone()


def _delivered_at(conn, event_id):
    return conn.execute(
        "SELECT delivered_at FROM item_events WHERE id = ?", (event_id,)).fetchone()["delivered_at"]


def test_a_changed_cutoff_filters_ready_mail_consistently_in_preview_and_delivery(conn):
    channel_id = create_channel(conn, "News", "profile", minimum_score=0, highlight_count=1)
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, high = _stage_event(conn, source_id, "high", score=90, summary="Included item")
    _, low = _stage_event(conn, source_id, "low", score=70, summary="Below current cutoff")
    group_id = _make_group(conn, channel_id)
    conn.execute("UPDATE channels SET minimum_score = 80 WHERE id = ?", (channel_id,))
    conn.commit()
    before = [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")]

    preview = build_email_group_digest_preview(
        conn, get_email_group(conn, group_id), _EN, now=RUN_TIME,
    )

    assert preview.event_count == 1
    assert preview.below_cutoff_count == 1
    assert "Included item" in preview.plain_text
    assert "Below current cutoff" not in preview.plain_text
    assert "more" not in preview.plain_text
    assert [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")] == before
    notifier = MagicMock()
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)
    assert notifier.send.call_args.args[1] == preview.plain_text
    assert _delivered_at(conn, high) == _SENT_AT
    assert _delivered_at(conn, low) is None


def test_group_discount_filters_preview_and_send_without_changing_inventory(conn):
    monitor = create_channel(conn, "Deals", "profile", kind="monitor", highlight_count=1)
    news = create_channel(conn, "News", "profile")
    shop = create_source(conn, monitor, *_SHOPIFY)
    feed = create_source(conn, news, *_REDDIT)
    record_fetch_success(conn, shop, _SENT_AT)
    events = [
        _stage_event(
            conn, shop, name, summary=name, score=score,
            raw_metadata=metadata,
        )[1]
        for name, score, metadata in [
            ("Below threshold", 99, {"price": 70.01, "compare_at_price": 100}),
            ("Unknown discount", 95, {}),
            ("Exactly thirty", 90, {"price": 70, "compare_at_price": 100}),
        ]
    ]
    _, news_event = _stage_event(conn, feed, "news", summary="News without prices")
    group_id = _make_group(conn, monitor, news, minimum_discount_percent=30)
    group = get_email_group(conn, group_id)
    inventory_before = [tuple(row) for row in conn.execute("SELECT * FROM items ORDER BY id")]
    events_before = [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")]

    preview = build_email_group_digest_preview(conn, group, _EN, now=RUN_TIME)
    status = build_email_group_delivery_status(conn, group, now=RUN_TIME)

    assert preview.event_count == 2
    assert status["below_discount_count"] == 2
    assert status["capped_count"] == 0
    assert "Exactly thirty" in preview.plain_text
    assert "News without prices" in preview.plain_text
    for excluded in ("Below threshold", "Unknown discount"):
        assert excluded not in preview.plain_text
        assert excluded not in preview.html
    assert [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")] == events_before
    notifier = MagicMock()
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)
    assert notifier.send.call_args.args[1:] == (preview.plain_text, preview.html)
    assert [_delivered_at(conn, event_id) for event_id in events] == [None, None, _SENT_AT]
    assert _delivered_at(conn, news_event) == _SENT_AT
    assert [tuple(row) for row in conn.execute("SELECT * FROM items ORDER BY id")] == inventory_before


def test_all_discount_filtered_updates_stay_pending_and_lowering_gate_releases_them(conn):
    channel = create_channel(conn, "Deals", "profile", kind="monitor")
    source = create_source(conn, channel, *_SHOPIFY)
    record_fetch_success(conn, source, _SENT_AT)
    _, event = _stage_event(
        conn, source, "discount", raw_metadata={"price": 80, "compare_at_price": 100},
    )
    group_id = _make_group(conn, channel, minimum_discount_percent=30)
    group = get_email_group(conn, group_id)
    notifier = MagicMock()

    assert build_email_group_digest_preview(conn, group, _EN, now=RUN_TIME) is None
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    assert _delivered_at(conn, event) is None
    assert _group_row(conn, group_id)["last_checked_at"] == _SENT_AT
    assert _group_row(conn, group_id)["last_sent_at"] is None
    set_monitor_minimum_discount(conn, group_id, 20)
    preview = build_email_group_digest_preview(
        conn, get_email_group(conn, group_id), _EN, now=RUN_TIME,
    )
    assert preview.event_count == 1


def test_configured_links_and_fifty_item_cap_match_preview_and_actual_delivery(conn):
    channel_id = create_channel(conn, "Deals", "deals", highlight_count=50)
    source_id = create_source(conn, channel_id, *_REDDIT)
    items_and_events = [
        _stage_event(
            conn, source_id, f"offer-{index}", title=f"Offer {index}",
            url=f"https://shop.example/{index}", summary=f"Offer {index}: 30% off",
        )
        for index in range(50)
    ]
    group_id = _make_group(conn, channel_id)
    save_site_url(conn, "https://news.example/portal")
    item_id = items_and_events[0][0]
    request_deep_read(conn, item_id, RUN_TIME)
    claim = claim_deep_read(conn, item_id, RUN_TIME, lease_seconds=600)
    complete_deep_read_success(
        conn, item_id, claim.request_version, claim.claim_token,
        json.dumps({
            "item_id": str(item_id), "bottom_line": "A saved result", "key_findings": ["Evidence"],
            "important_figures": [], "why_it_matters": "Useful", "limitations": "Synthetic",
        }),
        "en", RUN_TIME,
    )
    request_deep_read(conn, item_id, RUN_TIME, regenerate=True)
    before = [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")]
    preview = build_email_group_digest_preview(conn, get_email_group(conn, group_id), _EN, now=RUN_TIME)
    assert preview.event_count == 50
    assert preview.site_url_configured
    assert preview.html.count('href="https://shop.example/') == 50
    assert f"/items/{item_id}/brief?origin=channel&amp;channel_id={channel_id}" in preview.html
    assert [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")] == before
    notifier = MagicMock()
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)
    assert notifier.send.call_args.args[1:] == (preview.plain_text, preview.html)
    assert all(_delivered_at(conn, event_id) == _SENT_AT for _, event_id in items_and_events)


def test_all_ready_mail_below_the_current_cutoff_sends_nothing(conn):
    channel_id = create_channel(conn, "News", "profile", minimum_score=95)
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, event_id = _stage_event(conn, source_id, "low", score=90)
    group_id = _make_group(conn, channel_id)
    notifier = MagicMock()

    assert build_email_group_delivery_status(conn, get_email_group(conn, group_id), RUN_TIME) == {
        "current_item_count": 1, "unranked_count": 0, "eligible_count": 0,
        "below_cutoff_count": 1, "below_discount_count": 0, "expired_count": 0, "held_count": 0,
        "unscored_count": 0, "capped_count": 0, "duplicate_count": 0, "warning_count": 0,
    }
    assert build_email_group_digest_preview(
        conn, get_email_group(conn, group_id), _EN, now=RUN_TIME,
    ) is None
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    assert _delivered_at(conn, event_id) is None
    assert _group_row(conn, group_id)["last_checked_at"] == _SENT_AT
    assert _group_row(conn, group_id)["last_sent_at"] is None


@pytest.mark.parametrize("has_history", [False, True])
def test_delivery_status_without_events_reports_counts_without_inventing_a_baseline(conn, has_history):
    channel_id = create_channel(conn, "News", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    group_id = _make_group(conn, channel_id)
    if has_history:
        item_id = insert_new_returning_id(
            conn, source_id, RawItem(external_id="old", title="Existing item", url="https://example.com"),
        )
        update_ai_ranking_by_id(conn, item_id, 90, "Existing summary", "Existing reason")
    group = get_email_group(conn, group_id)

    status = build_email_group_delivery_status(conn, group, now=RUN_TIME)

    assert status == {
        "current_item_count": int(has_history), "unranked_count": 0, "eligible_count": 0,
        "below_cutoff_count": 0, "below_discount_count": 0, "expired_count": 0, "held_count": 0,
        "unscored_count": 0, "capped_count": 0, "duplicate_count": 0, "warning_count": 0,
    }
    assert build_email_group_digest_preview(conn, group, _EN, now=RUN_TIME) is None
    assert get_email_group(conn, group_id) == group


def test_delivery_status_reuses_the_mail_policy_and_is_read_only(conn):
    editorial = create_channel(conn, "News", "profile", minimum_score=75, highlight_count=1)
    monitor = create_channel(conn, "Outlet", "profile", kind="monitor")
    editorial_source = create_source(conn, editorial, *_REDDIT)
    monitor_source = create_source(conn, monitor, *_SHOPIFY)
    record_fetch_success(conn, monitor_source, "2026-07-10T00:00:00+00:00")
    group_id = _make_group(conn, editorial, monitor)
    _stage_event(conn, editorial_source, "eligible", score=95)
    _stage_event(conn, editorial_source, "capped", score=90)
    _stage_event(conn, editorial_source, "below", score=60)
    _stage_event(conn, editorial_source, "expired", observed_at="2026-07-01T00:00:00")
    _, delivered = _stage_event(
        conn, editorial_source, "delivered", title="Repeated headline",
        raw_metadata={"source_name": "Publisher"},
    )
    mark_events_delivered(conn, [delivered], RUN_TIME.isoformat())
    _stage_event(
        conn, editorial_source, "duplicate", title="Repeated headline",
        raw_metadata={"source_name": "Publisher"},
    )
    suppressed, _ = _stage_event(conn, editorial_source, "suppressed")
    suppress_item_events(conn, suppressed, RUN_TIME.isoformat())
    insert_new_returning_id(
        conn, editorial_source, RawItem(external_id="unranked", title="Pending AI", url="https://pending"),
    )
    _stage_event(conn, monitor_source, "held")
    for field in ("inactive_at", "superseded_at"):
        item_id = insert_new_returning_id(
            conn, monitor_source, RawItem(external_id=field, title="History", url="https://history"),
        )
        conn.execute(f"UPDATE items SET {field} = ? WHERE id = ?", (RUN_TIME.isoformat(), item_id))
        conn.commit()
    outside = create_channel(conn, "Outside group", "profile")
    outside_source = create_source(conn, outside, *_REDDIT)
    insert_new_returning_id(
        conn, outside_source, RawItem(external_id="outside", title="Unrelated", url="https://outside"),
    )
    group = get_email_group(conn, group_id)
    events_before = [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")]
    changes_before = conn.total_changes
    conn.execute("PRAGMA query_only = ON")
    try:
        status = build_email_group_delivery_status(conn, group, now=RUN_TIME)
        preview = build_email_group_digest_preview(conn, group, _EN, now=RUN_TIME)
    finally:
        conn.execute("PRAGMA query_only = OFF")

    assert status == {
        "current_item_count": 9, "unranked_count": 1, "eligible_count": 1,
        "below_cutoff_count": 1, "below_discount_count": 0, "expired_count": 1, "held_count": 1,
        "unscored_count": 0, "capped_count": 1, "duplicate_count": 1, "warning_count": 1,
    }
    assert preview.event_count == status["eligible_count"]
    assert preview.warning_count == status["warning_count"]
    assert preview.below_cutoff_count == status["below_cutoff_count"]
    assert conn.total_changes == changes_before
    assert [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")] == events_before
    assert get_email_group(conn, group_id) == group


def test_lowering_the_cutoff_does_not_revive_suppressed_or_delivered_history(conn):
    channel_id = create_channel(conn, "News", "profile", minimum_score=95)
    source_id = create_source(conn, channel_id, *_REDDIT)
    suppressed_item, suppressed = _stage_event(conn, source_id, "suppressed", score=90)
    suppress_item_events(conn, suppressed_item, RUN_TIME.isoformat())
    _, delivered = _stage_event(conn, source_id, "delivered", score=99)
    mark_events_delivered(conn, [delivered], RUN_TIME.isoformat())
    group_id = _make_group(conn, channel_id)
    before = [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")]
    conn.execute("UPDATE channels SET minimum_score = 0 WHERE id = ?", (channel_id,))
    conn.commit()
    notifier = MagicMock()

    assert build_email_group_digest_preview(
        conn, get_email_group(conn, group_id), _EN, now=RUN_TIME,
    ) is None
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    assert [tuple(row) for row in conn.execute("SELECT * FROM item_events ORDER BY id")] == before
    assert _delivered_at(conn, suppressed) is None


# --- No historical backfill -------------------------------------------------------------------

def test_historical_items_without_events_are_never_backfilled(conn):
    """The whole point of the event model: an AI-ranked item that predates the event system (no
    item_events row) must never be mailed just because a group was assigned to its Channel."""
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    insert_new(conn, source_id, RawItem(external_id="old", title="Old", url="https://x"))
    update_ai_ranking_by_id(
        conn,
        conn.execute("SELECT id FROM items WHERE external_id = 'old'").fetchone()["id"],
        score=95, summary="old news", rationale="r")
    group_id = _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    group = _group_row(conn, group_id)
    assert group["last_checked_at"] == _SENT_AT
    assert group["last_sent_at"] is None


# --- Successful exact delivery ----------------------------------------------------------------

def test_ready_event_is_delivered_and_advances_checkpoints(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, event_id = _stage_event(conn, source_id, "t1", summary="RBNZ cuts rates")
    group_id = _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_called_once()
    _, plain_text, html = notifier.send.call_args.args
    assert "RBNZ cuts rates" in plain_text
    assert "RBNZ cuts rates" in html
    assert _delivered_at(conn, event_id) == _SENT_AT
    group = _group_row(conn, group_id)
    assert group["last_sent_at"] == _SENT_AT
    assert group["last_checked_at"] == _SENT_AT
    channel = conn.execute(
        "SELECT last_digest_sent_at, last_digest_date FROM channels WHERE id = ?",
        (channel_id,)).fetchone()
    assert channel["last_digest_sent_at"] == _SENT_AT
    assert channel["last_digest_date"] == "2026-07-14"


# --- Mixed three-kind group + labels/details --------------------------------------------------

def test_mixed_editorial_monitor_tracker_group_renders_in_one_email(conn):
    editorial = create_channel(conn, "NZ Finance", "profile")
    monitor = create_channel(conn, "Clearance", "deals", kind="monitor")
    tracker = create_channel(conn, "Auctions", "lots", kind="tracker")
    ed_src = create_source(conn, editorial, *_REDDIT)
    mon_src = create_source(conn, monitor, *_SHOPIFY)
    trk_src = create_source(conn, tracker, *_AUCTIONS)
    _stage_event(conn, ed_src, "e1", summary="RBNZ cuts rates")
    _stage_event(conn, mon_src, "m1", event_type="discovered", summary="New tent", score=95)
    _stage_event(conn, mon_src, "m2", event_type="price_drop", summary="Cheap jacket", score=90,
                 payload={"old_price": 200.0, "new_price": 150.0})
    _stage_event(conn, mon_src, "m3", event_type="back_in_stock", summary="Restocked boots",
                 score=85)
    _stage_event(conn, trk_src, "t1", summary="Rare coin lot",
                 raw_metadata={"closing_at": "2026-08-01T10:00:00"})
    _make_group(conn, editorial, monitor, tracker)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_called_once()
    _, plain_text, html = notifier.send.call_args.args
    # Every member Channel's section is present.
    for name in ("NZ Finance", "Clearance", "Auctions"):
        assert name in plain_text
    # Editorial discovery is the bare familiar linked summary (no bracketed tag).
    assert "- RBNZ cuts rates (https://x)" in plain_text
    # Monitor semantics.
    assert "[New] New tent" in plain_text
    assert "[Price drop \u00b7 200 \u2192 150] Cheap jacket" in plain_text
    assert "[Back in stock] Restocked boots" in plain_text
    # Tracker discovery carries its localized label and closing time.
    assert "[New tracked item \u00b7 Closes: 2026-08-01 22:00 NZST] Rare coin lot" in plain_text
    # HTML shows the same semantics, still no raw JSON payload.
    assert "Price drop" in html
    assert "200 \u2192 <strong>150</strong>" in html
    assert "old_price" not in html


def test_only_channels_with_content_get_a_section_and_watermark(conn):
    """Requirement pin: in a group where one Channel has a deliverable event and another has
    nothing, only the contributing Channel gets events and its legacy digest watermark. The quiet
    Channel is still listed with its status line, so "nothing new" reads as checked rather than
    broken, but it never advances its watermark or makes an email go out on its own."""
    with_content = create_channel(conn, "Has News", "profile")
    without_content = create_channel(conn, "No News", "profile")
    src = create_source(conn, with_content, "reddit_subreddit", {"subreddit": "a"})
    create_source(conn, without_content, "reddit_subreddit", {"subreddit": "b"})
    _stage_event(conn, src, "t1", summary="only news")
    _make_group(conn, with_content, without_content)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_called_once()
    _, plain_text, _ = notifier.send.call_args.args
    assert "== Has News ==\n1/1 sources OK\n- only news (https://x)" in plain_text
    assert "== No News ==\n1/1 sources OK \u00b7 No changes since the last email" in plain_text
    watermarks = {
        row["name"]: row["last_digest_sent_at"]
        for row in conn.execute("SELECT name, last_digest_sent_at FROM channels")
    }
    assert watermarks["Has News"] == _SENT_AT
    assert watermarks["No News"] is None


# --- Highest-score cap + exact delivered ids --------------------------------------------------

def test_highlight_count_caps_by_highest_score_and_marks_exact_ids(conn):
    channel_id = create_channel(conn, "Clearance", "deals", kind="monitor", highlight_count=1)
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    _, top = _stage_event(conn, source_id, "top", score=90, summary="top pick")
    _, mid = _stage_event(conn, source_id, "mid", score=80, summary="mid pick")
    _, low = _stage_event(conn, source_id, "low", score=70, summary="low pick")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    _, plain_text, _ = notifier.send.call_args.args
    assert "top pick" in plain_text
    assert "mid pick" not in plain_text
    assert "low pick" not in plain_text
    # Only the single highest-scored event is marked delivered; the capped-out ones are untouched.
    assert _delivered_at(conn, top) == _SENT_AT
    assert _delivered_at(conn, mid) is None
    assert _delivered_at(conn, low) is None


def test_capped_out_event_is_delivered_on_the_next_due_evaluation(conn):
    channel_id = create_channel(conn, "Clearance", "deals", kind="monitor", highlight_count=1)
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    _, top = _stage_event(conn, source_id, "top", score=90, summary="top pick")
    _, second = _stage_event(conn, source_id, "second", score=80, summary="second pick")
    _make_group(conn, channel_id, send_interval_hours=24)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)
    assert "top pick" in notifier.send.call_args.args[1]
    notifier.reset_mock()

    next_day = RUN_TIME + timedelta(hours=24)
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=next_day)

    _, plain_text, _ = notifier.send.call_args.args
    assert "second pick" in plain_text
    assert "top pick" not in plain_text  # already delivered last interval
    assert _delivered_at(conn, top) == _SENT_AT
    assert _delivered_at(conn, second) == next_day.isoformat()


def test_exact_google_news_republication_is_not_sent_again(conn):
    channel_id = create_channel(conn, "NZ News", "profile")
    source_id = create_source(
        conn,
        channel_id,
        "google_news_query",
        {"query": "New Zealand"},
    )
    title = "Juken Northland Mill closes, ending an era - NZ Herald"
    _, first_event = _stage_event(
        conn,
        source_id,
        "google-guid-1",
        title=title,
        raw_metadata={"source_name": "NZ Herald"},
        summary="Mill closure reported",
    )
    group_id = _make_group(conn, channel_id, send_interval_hours=24)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_called_once()
    assert _delivered_at(conn, first_event) == _SENT_AT
    notifier.reset_mock()
    _, repeated_event = _stage_event(
        conn,
        source_id,
        "google-guid-2",
        title=title,
        raw_metadata={"source_name": "NZ Herald"},
        summary="Same report republished",
        observed_at=(RUN_TIME + timedelta(hours=1)).isoformat(),
        ready_at=(RUN_TIME + timedelta(hours=2)).isoformat(),
    )

    next_day = RUN_TIME + timedelta(days=1)
    send_email_group_digests(
        conn,
        notifier,
        DEFAULT_RECIPIENT,
        _EN,
        now=next_day,
    )

    notifier.send.assert_not_called()
    repeated = conn.execute(
        "SELECT delivered_at, suppressed_at FROM item_events WHERE id = ?",
        (repeated_event,),
    ).fetchone()
    assert repeated["delivered_at"] is None
    assert repeated["suppressed_at"] == next_day.isoformat()
    group = _group_row(conn, group_id)
    assert group["last_checked_at"] == next_day.isoformat()
    assert group["last_sent_at"] == _SENT_AT


def test_same_headline_from_different_publishers_is_sent(conn):
    channel_id = create_channel(conn, "NZ News", "profile")
    source_id = create_source(
        conn,
        channel_id,
        "google_news_query",
        {"query": "New Zealand"},
    )
    title = "New Zealand economy expands"
    _stage_event(
        conn,
        source_id,
        "google-guid-1",
        title=title,
        raw_metadata={"source_name": "Publisher One"},
        summary="First publisher report",
    )
    _make_group(conn, channel_id, send_interval_hours=24)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.reset_mock()
    _, second_event = _stage_event(
        conn,
        source_id,
        "google-guid-2",
        title=title,
        raw_metadata={"source_name": "Publisher Two"},
        summary="Second publisher report",
        observed_at=(RUN_TIME + timedelta(hours=1)).isoformat(),
        ready_at=(RUN_TIME + timedelta(hours=2)).isoformat(),
    )
    next_day = RUN_TIME + timedelta(days=1)

    send_email_group_digests(
        conn,
        notifier,
        DEFAULT_RECIPIENT,
        _EN,
        now=next_day,
    )

    notifier.send.assert_called_once()
    assert "Second publisher report" in notifier.send.call_args.args[1]
    assert _delivered_at(conn, second_event) == next_day.isoformat()


# --- Empty evaluation: last_checked only, and cadence -----------------------------------------

def test_due_group_with_no_content_updates_only_last_checked_at(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    create_source(conn, channel_id, *_REDDIT)
    group_id = _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    group = _group_row(conn, group_id)
    assert group["last_checked_at"] == _SENT_AT
    assert group["last_sent_at"] is None
    channel = conn.execute(
        "SELECT last_digest_sent_at FROM channels WHERE id = ?", (channel_id,)).fetchone()
    assert channel["last_digest_sent_at"] is None


def test_empty_check_paces_the_next_due_evaluation(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _make_group(conn, channel_id, send_interval_hours=24)
    notifier = MagicMock()

    # First evaluation finds nothing -> only last_checked_at advances.
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)
    # An event arrives an hour later, but the group is not due again yet.
    _stage_event(conn, source_id, "t1", summary="fresh news")
    send_email_group_digests(
        conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME + timedelta(hours=1))
    notifier.send.assert_not_called()
    # A full interval after the check it becomes due and sends.
    send_email_group_digests(
        conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME + timedelta(hours=24))
    notifier.send.assert_called_once()
    assert "fresh news" in notifier.send.call_args.args[1]


# --- Warnings still count as content ----------------------------------------------------------

def test_warning_only_group_sends_and_advances_checkpoints(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    record_fetch_error(conn, source_id, "timeout", "2026-07-09T00:00:00")
    group_id = _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_called_once()
    _, plain_text, html = notifier.send.call_args.args
    assert "timeout" in plain_text  # raw provider error survives untranslated
    # Named the way the admin UI names it, not by connector type.
    assert "r/x source fetch failed" in plain_text
    assert "in a row" not in plain_text  # a single failure carries no streak sentence
    assert "timeout" in html
    assert _group_row(conn, group_id)["last_sent_at"] == _SENT_AT


def test_warning_reports_a_failure_streak_and_the_last_success(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    record_fetch_success(conn, source_id, "2026-07-05T21:00:00+00:00")
    for attempt in ("2026-07-07T00:00:00", "2026-07-08T00:00:00", "2026-07-09T00:00:00"):
        record_fetch_error(conn, source_id, "HTTP 429", attempt)
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    plain_text = notifier.send.call_args.args[1]
    # The group's schedule timezone (Pacific/Auckland) turns 21:00 UTC into the next local day.
    assert "3 failed attempts in a row; last success: 2026-07-06." in plain_text


def test_warning_is_rendered_in_the_selected_language(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    record_fetch_error(conn, source_id, "timeout", "2026-07-09T00:00:00")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _ZH, now=RUN_TIME)

    _, plain_text, _ = notifier.send.call_args.args
    assert "\u4fe1\u6e90\u6293\u53d6\u5931\u8d25" in plain_text  # localized warning wording
    assert "timeout" in plain_text  # raw provider error still untranslated


def test_paused_source_contributes_no_digest_warning(conn):
    # A paused Source is dormant: its lingering last_fetch_error must not surface as a digest
    # warning, and with nothing else to send the group evaluates to an empty (no-email) cycle.
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    record_fetch_error(conn, source_id, "timeout", "2026-07-09T00:00:00")
    set_source_paused(conn, source_id, True, now_iso="2026-07-09T00:00:00")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()


# --- Failure retries, marks nothing -----------------------------------------------------------

def test_delivery_failure_marks_no_events_and_advances_no_checkpoints(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, event_id = _stage_event(conn, source_id, "t1", summary="news")
    group_id = _make_group(conn, channel_id)
    notifier = MagicMock()
    notifier.send.side_effect = RuntimeError("smtp down")

    with pytest.raises(ExceptionGroup, match="email groups"):
        send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert _delivered_at(conn, event_id) is None
    group = _group_row(conn, group_id)
    assert group["last_sent_at"] is None
    assert group["last_checked_at"] is None  # a failed send advances nothing, so it retries
    assert group["last_error"] == "smtp down"
    assert group["last_error_at"] == _SENT_AT
    channel = conn.execute(
        "SELECT last_digest_sent_at FROM channels WHERE id = ?", (channel_id,)).fetchone()
    assert channel["last_digest_sent_at"] is None

    # Next cycle with a healthy notifier: the exact same event goes out.
    healthy = MagicMock()
    send_email_group_digests(
        conn, healthy, DEFAULT_RECIPIENT, _EN, now=RUN_TIME + timedelta(hours=1))
    healthy.send.assert_called_once()
    assert "news" in healthy.send.call_args.args[1]
    assert _delivered_at(conn, event_id) == (RUN_TIME + timedelta(hours=1)).isoformat()
    recovered_group = _group_row(conn, group_id)
    assert recovered_group["last_error"] is None
    assert recovered_group["last_error_at"] is None


# --- Missing recipient: empty vs content ------------------------------------------------------

def test_missing_recipient_with_no_content_is_silently_checked(conn, capsys):
    channel_id = create_channel(conn, "Orphan Channel", "profile")
    create_source(conn, channel_id, *_REDDIT)
    group_id = _make_group(conn, channel_id, name="Orphan Group")
    missing_default = ResolvedRecipient(None, "missing")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, missing_default, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    assert "Orphan Group" not in capsys.readouterr().out  # not a configuration failure
    group = _group_row(conn, group_id)
    assert group["last_checked_at"] == _SENT_AT
    assert group["last_sent_at"] is None


def test_missing_recipient_with_content_is_raised_and_marks_nothing(conn, capsys):
    channel_id = create_channel(conn, "Orphan Channel", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, event_id = _stage_event(conn, source_id, "t1", summary="news")
    group_id = _make_group(conn, channel_id, name="Orphan Group")
    missing_default = ResolvedRecipient(None, "missing")
    notifier = MagicMock()

    with pytest.raises(ExceptionGroup, match="email groups"):
        send_email_group_digests(conn, notifier, missing_default, _EN, now=RUN_TIME)

    assert "Orphan Group" in capsys.readouterr().out
    notifier.send.assert_not_called()
    assert _delivered_at(conn, event_id) is None
    group = _group_row(conn, group_id)
    assert group["last_checked_at"] is None  # nothing advances, so the event retries
    assert group["last_sent_at"] is None
    assert group["last_error"]
    assert group["last_error_at"] == _SENT_AT


# --- Only ready events are eligible -----------------------------------------------------------

def test_only_ready_events_are_delivered_pending_and_suppressed_excluded(conn):
    channel_id = create_channel(conn, "Clearance", "deals", kind="monitor")
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    _, pending_id = _stage_event(conn, source_id, "pending", summary="pending item", ready=False)
    suppressed_item, suppressed_id = _stage_event(conn, source_id, "supp", summary="suppressed item")
    suppress_item_events(conn, suppressed_item, "2026-07-11T00:00:00")
    _, ready_id = _stage_event(conn, source_id, "ready", summary="ready item")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    _, plain_text, _ = notifier.send.call_args.args
    assert "ready item" in plain_text
    assert "pending item" not in plain_text
    assert "suppressed item" not in plain_text
    assert _delivered_at(conn, ready_id) == _SENT_AT
    assert _delivered_at(conn, pending_id) is None
    assert _delivered_at(conn, suppressed_id) is None


# --- Group scoping / one email per group ------------------------------------------------------

def test_channels_in_the_same_group_share_one_email(conn):
    first = create_channel(conn, "First", "profile")
    second = create_channel(conn, "Second", "profile")
    first_src = create_source(conn, first, "reddit_subreddit", {"subreddit": "a"})
    second_src = create_source(conn, second, "reddit_subreddit", {"subreddit": "b"})
    _stage_event(conn, first_src, "f1", summary="first news")
    _stage_event(conn, second_src, "s1", summary="second news")
    _make_group(conn, first, second, recipient_email="shared@example.com")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_called_once()
    _, plain_text, html = notifier.send.call_args.args
    assert "First" in plain_text and "Second" in plain_text
    assert "First" in html and "Second" in html
    assert notifier.send.call_args.kwargs["to_addr"] == "shared@example.com"


def test_channels_in_different_groups_receive_only_their_own_channels(conn):
    first = create_channel(conn, "First", "profile")
    second = create_channel(conn, "Second", "profile")
    first_src = create_source(conn, first, "reddit_subreddit", {"subreddit": "a"})
    second_src = create_source(conn, second, "reddit_subreddit", {"subreddit": "b"})
    _stage_event(conn, first_src, "f1", summary="first news")
    _stage_event(conn, second_src, "s1", summary="second news")
    _make_group(conn, first, name="First Group", recipient_email="first@example.com")
    _make_group(conn, second, name="Second Group", recipient_email="second@example.com")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert notifier.send.call_count == 2
    bodies = {call.kwargs["to_addr"]: call.args[1] for call in notifier.send.call_args_list}
    assert "First" in bodies["first@example.com"]
    assert "Second" not in bodies["first@example.com"]
    assert "Second" in bodies["second@example.com"]
    assert "First" not in bodies["second@example.com"]


def test_partial_failure_advances_only_the_successful_group_and_continues(conn):
    success = create_channel(conn, "Success", "profile")
    failure = create_channel(conn, "Failure", "profile")
    success_src = create_source(conn, success, "reddit_subreddit", {"subreddit": "s"})
    failure_src = create_source(conn, failure, "reddit_subreddit", {"subreddit": "f"})
    _, success_event = _stage_event(conn, success_src, "s1", summary="good news")
    _, failure_event = _stage_event(conn, failure_src, "f1", summary="bad news")
    success_group = _make_group(
        conn, success, name="Success Group", recipient_email="success@example.com")
    failure_group = _make_group(
        conn, failure, name="Failure Group", recipient_email="failure@example.com")
    notifier = MagicMock()

    def send(subject, plain_text, html=None, *, to_addr=None):
        if to_addr == "failure@example.com":
            raise RuntimeError("mailbox unavailable")

    notifier.send.side_effect = send

    with pytest.raises(ExceptionGroup, match="email groups"):
        send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert _delivered_at(conn, success_event) == _SENT_AT
    assert _group_row(conn, success_group)["last_sent_at"] == _SENT_AT
    assert _delivered_at(conn, failure_event) is None
    failure_row = _group_row(conn, failure_group)
    assert failure_row["last_sent_at"] is None
    assert failure_row["last_checked_at"] is None
    assert failure_row["last_error"] == "mailbox unavailable"
    assert notifier.send.call_count == 2


def test_group_not_due_yet_is_skipped_entirely(conn):
    due = create_channel(conn, "Due", "profile")
    not_due = create_channel(conn, "NotDue", "profile")
    due_src = create_source(conn, due, "reddit_subreddit", {"subreddit": "d"})
    not_due_src = create_source(conn, not_due, "reddit_subreddit", {"subreddit": "n"})
    _stage_event(conn, due_src, "d1", summary="due news")
    _, not_due_event = _stage_event(conn, not_due_src, "n1", summary="notdue news")
    _make_group(conn, due, name="Due Group", recipient_email="due@example.com")
    not_due_group = _make_group(
        conn, not_due, name="NotDue Group", recipient_email="notdue@example.com")
    mark_sent(conn, not_due_group, sent_at=(RUN_TIME - timedelta(hours=1)).isoformat())
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_called_once()
    assert notifier.send.call_args.kwargs["to_addr"] == "due@example.com"
    assert _delivered_at(conn, not_due_event) is None


def test_channel_not_in_any_group_never_receives_a_digest(conn):
    channel_id = create_channel(conn, "Ungrouped", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="news")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()


def test_group_with_no_member_channels_is_checked_but_never_sends(conn):
    group_id = create_email_group(conn, "Empty Group")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    group = _group_row(conn, group_id)
    assert group["last_checked_at"] == _SENT_AT
    assert group["last_sent_at"] is None


def test_group_with_six_hour_interval_can_send_more_than_once_per_calendar_day(conn):
    channel_id = create_channel(conn, "NZ Outdoor Gear", "watch for price drops", kind="monitor")
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    _stage_event(conn, source_id, "t1", summary="First drop")
    _make_group(conn, channel_id, send_interval_hours=6)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)
    notifier.send.assert_called_once()
    notifier.reset_mock()

    _stage_event(conn, source_id, "t2", summary="Second drop")
    six_hours_later = RUN_TIME + timedelta(hours=6)
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=six_hours_later)

    notifier.send.assert_called_once()
    body = notifier.send.call_args.args[1]
    assert "Second drop" in body
    assert "First drop" not in body  # already delivered in the first send


# --- Localization: stored artifacts are never rewritten ---------------------------------------

def test_stored_summary_text_is_never_translated_or_altered(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="RBNZ \u964d\u606f")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    _, plain_text, html = notifier.send.call_args.args
    assert "RBNZ \u964d\u606f" in plain_text  # untouched even though the digest itself is English
    assert "RBNZ \u964d\u606f" in html


# --- Subject + recipient plumbing (unchanged from the group model) ----------------------------

def test_subject_template_uses_the_email_groups_local_date(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="news")
    _make_group(conn, channel_id, subject_template="Weekly Roundup \u00b7 {date}")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert notifier.send.call_args.args[0] == "Weekly Roundup \u00b7 2026-07-14"


def test_malformed_subject_template_falls_back_to_the_raw_template_text(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="news")
    _make_group(conn, channel_id, subject_template="Oops {not_a_real_field}")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert notifier.send.call_args.args[0] == "Oops {not_a_real_field}"


@pytest.mark.parametrize("template", ["Deals {", "Deals {date:zz}", "Deals {date.x}", "} {}"])
def test_a_stray_brace_in_the_subject_never_stops_the_email(conn, template):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1")
    _make_group(conn, channel_id, subject_template=template + " | {date}")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert notifier.send.call_args.args[0] == f"{template} | 2026-07-14"


def test_group_recipient_overrides_the_default(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="news")
    _make_group(conn, channel_id, recipient_email="group-owner@example.com")
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert notifier.send.call_args.kwargs["to_addr"] == "group-owner@example.com"


def test_group_without_its_own_recipient_falls_back_to_default(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="news")
    _make_group(conn, channel_id, recipient_email=None)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert notifier.send.call_args.kwargs["to_addr"] == DEFAULT_RECIPIENT.address


def test_a_held_mass_retirement_is_reported_as_a_warning(conn):
    channel_id = create_channel(conn, "Outdoor", "profile", kind="monitor")
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    set_retire_hold(conn, source_id, held_at="2026-07-09T00:00:00", count=25)
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    plain_text = notifier.send.call_args.args[1]
    assert (
        "s.example.com/collections/outlet: the latest fetch is missing 25 listings. "
        "Keeping them until the next fetch confirms."
    ) in plain_text


# --- Delivery policy: expiry, stale sources, remaining count, status line ---------------------

def _event_state(conn, event_id):
    return conn.execute(
        "SELECT delivered_at, suppressed_at FROM item_events WHERE id = ?", (event_id,)
    ).fetchone()


def test_an_expired_event_is_closed_even_when_nothing_is_sent(conn):
    channel_id = create_channel(conn, "NZ", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, old_event = _stage_event(conn, source_id, "old", observed_at="2026-07-09T00:00:00",
                                ready_at="2026-07-09T01:00:00")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    assert _event_state(conn, old_event)["suppressed_at"] == _SENT_AT


def test_a_stale_monitor_source_holds_its_events_and_says_so(conn):
    channel_id = create_channel(conn, "Outlet", "deals", kind="monitor")
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    record_fetch_success(conn, source_id, "2026-07-10T00:00:00+00:00")
    record_fetch_error(conn, source_id, "HTTP 403", "2026-07-13T10:00:00+00:00")
    _, event_id = _stage_event(conn, source_id, "1001", summary="Jacket")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    plain_text = notifier.send.call_args.args[1]
    assert "Jacket" not in plain_text
    assert "Its updates are left out of emails until it recovers." in plain_text
    assert _event_state(conn, event_id)["delivered_at"] is None
    assert _event_state(conn, event_id)["suppressed_at"] is None


def test_events_beyond_the_cap_are_counted_and_kept_for_later(conn):
    channel_id = create_channel(conn, "Tech", "profile", highlight_count=1)
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "a", summary="best", score=95)
    _, kept = _stage_event(conn, source_id, "b", summary="second", score=80)
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    plain_text = notifier.send.call_args.args[1]
    assert "- best" in plain_text
    assert "\u2026and 1 more not shown" in plain_text
    assert _event_state(conn, kept)["delivered_at"] is None
    assert _event_state(conn, kept)["suppressed_at"] is None


def test_a_monitor_status_line_counts_the_listings_it_tracks(conn):
    channel_id = create_channel(conn, "Outlet", "deals", kind="monitor")
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    # Within two of the default 3-hour intervals, so the Source's data is current.
    record_fetch_success(conn, source_id, "2026-07-13T19:00:00+00:00")
    _stage_event(conn, source_id, "1001", summary="Jacket")
    _stage_event(conn, source_id, "1002", summary="Boots")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert "== Outlet ==\n1/1 sources OK \u00b7 2 listings tracked\n" in (
        notifier.send.call_args.args[1])


def test_a_weekly_group_delivers_events_from_earlier_in_the_week(conn):
    channel_id = create_channel(conn, "Outlet", "deals", kind="monitor")
    source_id = create_source(conn, channel_id, *_SHOPIFY)
    record_fetch_success(conn, source_id, "2026-07-13T19:00:00+00:00")
    _, event_id = _stage_event(
        conn, source_id, "1001", summary="Jacket", event_type="price_drop",
        payload={"old_price": 100.0, "new_price": 60.0}, observed_at="2026-07-08T20:00:00")
    _make_group(conn, channel_id, send_interval_hours=168)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    # Five days old: past the 3-day price-drop max age, but a weekly email must still carry it.
    assert "Jacket" in notifier.send.call_args.args[1]
    assert _event_state(conn, event_id)["delivered_at"] == _SENT_AT


def test_an_editorial_source_that_stopped_fetching_is_reported(conn):
    channel_id = create_channel(conn, "News", "profile")
    quiet_source = create_source(conn, channel_id, *_REDDIT)
    record_fetch_success(conn, quiet_source, "2026-07-10T00:00:00+00:00")
    _stage_event(conn, quiet_source, "t1", summary="still news")
    _make_group(conn, channel_id)
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    plain_text = notifier.send.call_args.args[1]
    assert "0/1 sources OK" in plain_text
    assert "r/x has not fetched successfully since 2026-07-10." in plain_text
    # Editorial news already fetched is still delivered; only snapshot Channels hold updates.
    assert "still news" in plain_text
    assert "left out of emails" not in plain_text


# --- Send attempt cap -------------------------------------------------------------------------

def _send_attempts(conn, group_id):
    return conn.execute(
        "SELECT send_attempts FROM email_groups WHERE id = ?", (group_id,)).fetchone()[0]


def test_a_slot_is_given_up_after_three_failed_attempts(conn, capsys):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, event_id = _stage_event(conn, source_id, "t1", summary="news")
    group_id = _make_group(conn, channel_id)
    notifier = MagicMock()
    notifier.send.side_effect = RuntimeError("acs throttled")

    for run in range(3):
        with pytest.raises(ExceptionGroup):
            send_email_group_digests(
                conn, notifier, DEFAULT_RECIPIENT, _EN,
                now=RUN_TIME + timedelta(minutes=15 * run))
    assert notifier.send.call_count == 3

    given_up_at = (RUN_TIME + timedelta(minutes=30)).isoformat()
    group = _group_row(conn, group_id)
    assert group["last_sent_at"] is None
    assert group["last_checked_at"] == given_up_at
    assert group["last_error"].startswith("Gave up after 3 failed send attempts")
    assert "acs throttled" in group["last_error"]
    assert group["last_error_at"] == given_up_at
    assert _send_attempts(conn, group_id) == 0
    assert _delivered_at(conn, event_id) is None
    assert "[digest] ALERT" in capsys.readouterr().out

    # Later runs before the next slot do not try again.
    send_email_group_digests(
        conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME + timedelta(hours=2))
    assert notifier.send.call_count == 3

    # The next slot carries the content that was never delivered.
    healthy = MagicMock()
    next_slot = RUN_TIME + timedelta(hours=25)
    send_email_group_digests(conn, healthy, DEFAULT_RECIPIENT, _EN, now=next_slot)
    healthy.send.assert_called_once()
    assert "news" in healthy.send.call_args.args[1]
    assert _delivered_at(conn, event_id) == next_slot.isoformat()
    assert _group_row(conn, group_id)["last_error"] is None


def test_attempts_cut_short_by_a_worker_restart_still_count(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="news")
    group_id = _make_group(conn, channel_id)
    # Three attempts were recorded, but the worker was killed before any of them reported back.
    conn.execute("UPDATE email_groups SET send_attempts = 3 WHERE id = ?", (group_id,))
    conn.commit()
    notifier = MagicMock()

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    notifier.send.assert_not_called()
    group = _group_row(conn, group_id)
    assert group["last_checked_at"] == _SENT_AT
    assert group["last_error"].startswith("Gave up after 3 failed send attempts")
    assert _send_attempts(conn, group_id) == 0


def test_an_attempt_is_recorded_before_the_send_and_cleared_by_success(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _stage_event(conn, source_id, "t1", summary="news")
    group_id = _make_group(conn, channel_id)
    seen = []
    notifier = MagicMock()
    notifier.send.side_effect = lambda *a, **k: seen.append(_send_attempts(conn, group_id))

    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert seen == [1]
    assert _send_attempts(conn, group_id) == 0
    assert _group_row(conn, group_id)["last_sent_at"] == _SENT_AT


def test_a_group_with_nothing_to_send_records_no_attempt(conn):
    channel_id = create_channel(conn, "NZ Finance", "profile")
    group_id = _make_group(conn, channel_id)
    send_email_group_digests(conn, MagicMock(), DEFAULT_RECIPIENT, _EN, now=RUN_TIME)
    assert _send_attempts(conn, group_id) == 0


# ---------------------------------------------------------------------------
# Emails stay true to the listing: collection and delivery together
# ---------------------------------------------------------------------------


class _Shop:
    """One monitor Channel with one Source in one Email Group, driven through the real ingest and
    settle steps the collector uses."""

    def __init__(self, conn, *, kind="monitor", source=_SHOPIFY, minimum_score=0, **group):
        self.conn = conn
        self.channel_id = create_channel(
            conn, "Shop", "profile", kind=kind, minimum_score=minimum_score)
        self.source_id = create_source(conn, self.channel_id, *source)
        self.group_id = _make_group(conn, self.channel_id, **group)
        self.collection = ChannelCollection.for_channel(get_channel(conn, self.channel_id))

    def fetch(self, at, *listings, score=90):
        """Ingest one snapshot of (external_id, metadata) pairs; score=None leaves the ranking
        backlog alone, like an AI outage."""
        self.collection.ingest_fetch(
            self.conn, self.source_id,
            [RawItem(external_id=external_id, title=f"Item {external_id}",
                     url=f"https://s.example.com/{external_id}", raw_metadata=metadata)
             for external_id, metadata in listings],
            now_iso=at.isoformat())
        record_fetch_success(self.conn, self.source_id, at.isoformat())
        if score is not None:
            self.rank(at, score)

    def rank(self, at, score=90):
        for row in self.conn.execute("SELECT id FROM items WHERE ai_score IS NULL").fetchall():
            update_ai_ranking_by_id(self.conn, row["id"], score, "", "r")
            self.collection.settle_item_events(self.conn, row["id"], score, now_iso=at.isoformat())

    def close_open_events(self):
        self.conn.execute("UPDATE item_events SET delivered_at = 'before'")
        self.conn.commit()

    def send(self, at, notifier=None):
        """The plain text of the email sent at `at`, or None when nothing went out. The Source
        counts as fetched until then: staleness has its own tests."""
        record_fetch_success(self.conn, self.source_id, at.isoformat())
        notifier = notifier or MagicMock()
        send_email_group_digests(self.conn, notifier, DEFAULT_RECIPIENT, _EN, now=at)
        return notifier.send.call_args.args[1] if notifier.send.called else None

    def status(self, at):
        return build_email_group_delivery_status(
            self.conn, get_email_group(self.conn, self.group_id), at)


_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)


def _listing(price=100.0, available=True, external_id="a", **metadata):
    return external_id, {"price": price, "available": available, **metadata}


def test_a_price_drop_undone_before_the_email_is_not_announced(conn):
    shop = _Shop(conn)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(100.0))
    shop.close_open_events()
    shop.fetch(RUN_TIME - 6 * _HOUR, _listing(80.0))
    shop.fetch(RUN_TIME - 3 * _HOUR, _listing(100.0))

    assert shop.send(RUN_TIME) is None


def test_a_restock_that_sold_out_again_is_not_announced(conn):
    shop = _Shop(conn)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(available=False))
    shop.close_open_events()
    shop.fetch(RUN_TIME - 6 * _HOUR, _listing(available=True))
    shop.fetch(RUN_TIME - 3 * _HOUR, _listing(available=False))

    assert shop.send(RUN_TIME) is None


@pytest.mark.parametrize(("prices", "expected"), [
    ((100.0, 60.0, 55.0), "100 \u2192 55"),
    ((100.0, 60.0, 70.0), "100 \u2192 70"),
])
def test_a_price_that_moves_twice_before_the_email_reports_the_whole_drop(conn, prices, expected):
    shop = _Shop(conn)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(prices[0]))
    shop.close_open_events()
    shop.fetch(RUN_TIME - 6 * _HOUR, _listing(prices[1]))
    shop.fetch(RUN_TIME - 3 * _HOUR, _listing(prices[2]))

    assert expected in shop.send(RUN_TIME)


def test_a_price_that_falls_while_the_email_is_sent_is_announced_next_time(conn):
    shop = _Shop(conn)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(100.0))
    shop.close_open_events()
    shop.fetch(RUN_TIME - 3 * _HOUR, _listing(80.0))
    notifier = MagicMock()
    notifier.send.side_effect = lambda *args, **kwargs: shop.fetch(RUN_TIME, _listing(40.0))

    assert "100 \u2192 80" in shop.send(RUN_TIME, notifier)

    # The reader has been told about 80, so the next email continues from there.
    assert "80 \u2192 40" in shop.send(RUN_TIME + _DAY)
    assert shop.send(RUN_TIME + 2 * _DAY) is None


def test_an_expired_price_drop_that_falls_further_while_the_email_is_sent_is_not_closed(conn):
    shop = _Shop(conn)
    shop.fetch(RUN_TIME - 12 * _DAY, _listing(100.0), _listing(external_id="b"))
    shop.close_open_events()
    shop.fetch(RUN_TIME - 10 * _DAY, _listing(80.0), _listing(external_id="b"))
    shop.fetch(RUN_TIME - _HOUR, _listing(80.0), _listing(50.0, external_id="b"))
    notifier = MagicMock()
    notifier.send.side_effect = lambda *args, **kwargs: shop.fetch(
        RUN_TIME, _listing(40.0), _listing(50.0, external_id="b"))

    first = shop.send(RUN_TIME, notifier)
    assert "/b" in first and "/a" not in first

    assert "100 \u2192 40" in shop.send(RUN_TIME + _DAY)


def test_a_price_that_rises_a_little_while_the_email_is_sent_is_not_mailed_again(conn):
    shop = _Shop(conn)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(100.0))
    shop.close_open_events()
    shop.fetch(RUN_TIME - 3 * _HOUR, _listing(80.0))
    notifier = MagicMock()
    notifier.send.side_effect = lambda *args, **kwargs: shop.fetch(RUN_TIME, _listing(90.0))

    assert "100 \u2192 80" in shop.send(RUN_TIME, notifier)
    assert shop.send(RUN_TIME + _DAY) is None


@pytest.mark.parametrize(("kind", "source"), [("monitor", _SHOPIFY), ("tracker", _AUCTIONS)])
def test_a_new_listing_missing_from_one_fetch_is_announced_once_it_is_back(conn, kind, source):
    shop = _Shop(conn, kind=kind, source=source)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(external_id="a"), _listing(external_id="b"))
    shop.fetch(RUN_TIME - 6 * _HOUR, _listing(external_id="a"))

    first = shop.send(RUN_TIME - 5 * _HOUR)
    assert "/a" in first and "/b" not in first  # a listing that is gone is not mailed

    shop.fetch(RUN_TIME + 9 * _HOUR, _listing(external_id="a"), _listing(external_id="b"))
    second = shop.send(RUN_TIME + _DAY)
    assert "/b" in second and "/a" not in second
    assert shop.send(RUN_TIME + 2 * _DAY) is None


def test_a_new_listing_that_dropped_in_price_takes_one_entry(conn):
    shop = _Shop(conn)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(100.0))
    shop.fetch(RUN_TIME - 3 * _HOUR, _listing(80.0))

    assert shop.status(RUN_TIME)["eligible_count"] == 1
    text = shop.send(RUN_TIME)
    assert text.count("https://s.example.com/a") == 1
    assert "100 \u2192 80" in text
    assert shop.send(RUN_TIME + _DAY) is None


def test_a_lot_that_closed_before_the_email_is_not_announced(conn):
    shop = _Shop(conn, kind="tracker", source=_AUCTIONS)
    shop.fetch(
        RUN_TIME - 3 * _HOUR,
        ("closed", {"closing_at": (RUN_TIME - _HOUR).isoformat()}),
        ("withdrawn", {"closing_at": (RUN_TIME + _DAY).isoformat(), "status": "withdrawn"}),
        ("open", {"closing_at": (RUN_TIME + _DAY).isoformat()}),
        ("undated", {}),
    )
    preview = build_email_group_digest_preview(
        conn, get_email_group(conn, shop.group_id), _EN, now=RUN_TIME)

    assert shop.status(RUN_TIME)["expired_count"] == 2
    text = shop.send(RUN_TIME)
    assert text == preview.plain_text
    assert "/open" in text and "/undated" in text
    assert "/closed" not in text and "/withdrawn" not in text


def test_an_item_waiting_for_a_new_score_is_held_for_the_next_email(conn):
    shop = _Shop(conn, minimum_score=70)
    shop.fetch(RUN_TIME - 9 * _HOUR, _listing(100.0))
    # The listing changed and ranking has not caught up yet.
    shop.fetch(RUN_TIME - _HOUR, _listing(100.0, vendor="Alpha"), score=None)

    status = shop.status(RUN_TIME)
    assert (status["unscored_count"], status["below_cutoff_count"]) == (1, 0)
    assert shop.send(RUN_TIME) is None

    shop.rank(RUN_TIME + _HOUR)
    assert "/a" in shop.send(RUN_TIME + _DAY)


@pytest.mark.parametrize(("outage_days", "mailed"), [(5, True), (16, False)])
def test_an_ai_outage_does_not_expire_unseen_changes_unless_it_lasts(conn, outage_days, mailed):
    shop = _Shop(conn, minimum_score=70)
    start = RUN_TIME
    shop.fetch(start - _DAY, _listing(100.0, external_id="held"))
    shop.close_open_events()
    shop.fetch(start, _listing(80.0, external_id="held"))
    # AI goes down: one ready drop loses its score, and one new listing is never ranked at all.
    current = [_listing(80.0, external_id="held", vendor="Alpha"), _listing(external_id="new")]
    for day in range(outage_days):
        now = start + _HOUR + day * _DAY
        shop.fetch(now, *current, score=None)
        assert shop.send(now + _HOUR) is None

    recovered = start + outage_days * _DAY
    shop.fetch(recovered, *current)
    text = shop.send(recovered + 2 * _HOUR)

    assert (text is not None and "/held" in text and "/new" in text) is mailed
    if not mailed:
        assert text is None
        assert {row["suppressed_at"] is None for row in conn.execute(
            "SELECT suppressed_at FROM item_events WHERE delivered_at IS NULL")} == {False}


def test_a_failed_checkpoint_leaves_none_of_the_delivery_recorded(conn, monkeypatch):
    channel_id = create_channel(conn, "News", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    _, event_id = _stage_event(conn, source_id, "a")
    group_id = _make_group(conn, channel_id)

    def fail(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr("beehive.digest.send.mark_sent", fail)
    with pytest.raises(ExceptionGroup):
        send_email_group_digests(conn, MagicMock(), DEFAULT_RECIPIENT, _EN, now=RUN_TIME)

    assert _delivered_at(conn, event_id) is None
    assert conn.execute(
        "SELECT last_digest_sent_at FROM channels WHERE id = ?", (channel_id,)
    ).fetchone()[0] is None
    assert _group_row(conn, group_id)["last_sent_at"] is None


def test_the_email_after_an_abandoned_weekly_slot_still_carries_that_week(conn):
    channel_id = create_channel(conn, "News", "profile")
    source_id = create_source(conn, channel_id, *_REDDIT)
    for day in range(1, 7):
        observed = (RUN_TIME - day * _DAY).isoformat()
        _stage_event(conn, source_id, f"day-{day}", summary=f"Story {day}.",
                     observed_at=observed, ready_at=observed)
    group_id = _make_group(conn, channel_id, send_interval_hours=7 * 24)
    outage = MagicMock()
    outage.send.side_effect = RuntimeError("provider down")
    for attempt in range(3):
        with pytest.raises(ExceptionGroup):
            send_email_group_digests(
                conn, outage, DEFAULT_RECIPIENT, _EN, now=RUN_TIME + attempt * _HOUR / 4)

    next_slot = RUN_TIME + 7 * _DAY + _HOUR
    # Still true after the next slot's own first attempt fails.
    with pytest.raises(ExceptionGroup):
        send_email_group_digests(conn, outage, DEFAULT_RECIPIENT, _EN, now=next_slot)
    notifier = MagicMock()
    send_email_group_digests(conn, notifier, DEFAULT_RECIPIENT, _EN, now=next_slot + _HOUR / 4)

    text = notifier.send.call_args.args[1]
    assert all(f"Story {day}." in text for day in range(1, 7))
    # Once a slot succeeds, the ordinary limit applies again.
    old = (RUN_TIME + 2 * _DAY).isoformat()
    _, late = _stage_event(conn, source_id, "late", observed_at=old, ready_at=old)
    send_email_group_digests(
        conn, MagicMock(), DEFAULT_RECIPIENT, _EN, now=next_slot + 7 * _DAY + _HOUR)
    assert _event_state(conn, late)["suppressed_at"] is not None
    assert get_email_group(conn, group_id)["last_error"] is None
