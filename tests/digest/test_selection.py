from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from beehive.digest.selection import MonitorEmailPolicy, select_channel_events

NOW = datetime(2026, 9, 28, 3, 0, tzinfo=timezone.utc)
_FRESH_FETCH = (NOW - timedelta(hours=4)).isoformat()


def _channel(kind="editorial", *, highlight_count=8):
    return {
        "id": 1,
        "kind": kind,
        "highlight_count": highlight_count,
        "fetch_schedule_mode": "calendar",
        "fetch_interval_hours": 24,
    }


def _sources(last_fetch_at=_FRESH_FETCH):
    return {10: {"id": 10, "last_fetch_at": last_fetch_at}}


def _event(event_id, *, age_hours=1, event_type="discovered", kind="editorial", score=80,
           created_at=None, title=None, publisher=None):
    metadata = {"source_name": publisher} if publisher else {}
    return {
        "id": event_id,
        "item_id": event_id,
        "event_type": event_type,
        "observed_at": (NOW - timedelta(hours=age_hours)).isoformat(),
        "item_created_at": created_at,
        "item_ai_score": score,
        "item_title": title or f"Story {event_id}",
        "item_raw_metadata": metadata,
        "channel_kind": kind,
        "source_id": 10,
    }


def _select(events, channel, sources=None, seen=frozenset(), period=timedelta(days=1),
            minimum_discount_percent=0):
    return select_channel_events(
        events, channel, sources or _sources(), now=NOW, seen_fingerprints=seen,
        delivery_period=period,
        monitor_policy=(
            MonitorEmailPolicy(minimum_discount_percent) if minimum_discount_percent else None
        ))


def test_news_older_than_three_days_expires_instead_of_lingering():
    selection = _select([_event(1, age_hours=80), _event(2, age_hours=2)], _channel())

    assert [event["id"] for event in selection.delivered] == [2]
    assert selection.expired_ids == [1]


def test_news_ages_from_its_publication_time_when_the_feed_gives_one():
    old_article = _event(1, age_hours=1, created_at=(NOW - timedelta(days=5)).isoformat())

    assert _select([old_article], _channel()).expired_ids == [1]


def test_a_fresh_price_drop_on_an_old_listing_is_not_expired():
    # For a listing, created_at is the product's listing date and says nothing about the drop.
    drop = _event(1, event_type="price_drop", kind="monitor",
                  created_at=(NOW - timedelta(days=365)).isoformat())

    assert [event["id"] for event in _select([drop], _channel("monitor")).delivered] == [1]


def test_listing_events_expire_on_their_own_clock():
    events = [
        _event(1, event_type="price_drop", kind="monitor", age_hours=4 * 24),
        _event(2, event_type="discovered", kind="monitor", age_hours=4 * 24),
        _event(3, event_type="discovered", kind="monitor", age_hours=8 * 24),
    ]

    selection = _select(events, _channel("monitor"))

    assert [event["id"] for event in selection.delivered] == [2]
    assert sorted(selection.expired_ids) == [1, 3]


def test_tracker_lots_never_expire_by_age():
    lot = _event(1, kind="tracker", age_hours=30 * 24)

    assert [event["id"] for event in _select([lot], _channel("tracker")).delivered] == [1]


def test_events_from_a_stale_snapshot_source_are_held_not_delivered_or_expired():
    stale = _sources(last_fetch_at=(NOW - timedelta(days=3)).isoformat())

    selection = _select([_event(1, kind="monitor")], _channel("monitor"), stale)

    assert selection.delivered == []
    assert selection.expired_ids == []
    assert selection.held_count == 1


def test_a_stale_editorial_source_still_delivers_the_news_it_already_fetched():
    stale = _sources(last_fetch_at=(NOW - timedelta(days=3)).isoformat())

    selection = _select([_event(1)], _channel(), stale)

    assert [event["id"] for event in selection.delivered] == [1]


def test_highest_score_wins_newest_first_on_ties_and_the_rest_are_counted():
    events = [
        _event(1, score=70, age_hours=1),
        _event(2, score=90, age_hours=5),
        _event(3, score=90, age_hours=2),
        _event(4, score=60, age_hours=1),
    ]

    selection = _select(events, _channel(highlight_count=2))

    assert [event["id"] for event in selection.delivered] == [3, 2]
    assert selection.remaining_count == 2


def test_an_already_delivered_headline_is_closed_as_a_duplicate():
    seen = frozenset({("rnz", "rates held")})
    events = [
        _event(1, title="Rates held", publisher="RNZ"),
        _event(2, title="Rates cut", publisher="RNZ"),
    ]

    selection = _select(events, _channel(), seen=seen)

    assert [event["id"] for event in selection.delivered] == [2]
    assert selection.duplicate_ids == [1]
    assert selection.fingerprints == frozenset({("rnz", "rates cut")})


def test_a_weekly_group_keeps_events_from_the_whole_week():
    week_old_news = _event(1, age_hours=5 * 24)
    week_old_drop = _event(2, event_type="price_drop", kind="monitor", age_hours=6 * 24)

    news = _select([week_old_news], _channel(), period=timedelta(days=7))
    drop = _select([week_old_drop], _channel("monitor"), period=timedelta(days=7))

    assert [event["id"] for event in news.delivered] == [1]
    assert [event["id"] for event in drop.delivered] == [2]


def test_a_weekly_group_still_expires_what_is_older_than_a_week_and_a_day():
    selection = _select([_event(1, age_hours=9 * 24)], _channel(), period=timedelta(days=7))

    assert selection.expired_ids == [1]


def test_current_minimum_score_filters_already_ready_events_before_the_highlight_cap():
    channel = {**_channel(highlight_count=1), "minimum_score": 75}
    selection = _select([_event(1, score=70), _event(2, score=80)], channel)

    assert [event["id"] for event in selection.delivered] == [2]
    assert selection.remaining_count == 0
    assert selection.below_cutoff_count == 1


def test_current_cutoff_keeps_expiry_and_stale_holds_and_includes_the_boundary():
    selection = _select(
        [_event(1, age_hours=100, score=40), _event(2, score=74), _event(3, score=75)],
        {**_channel(), "minimum_score": 75},
    )

    assert selection.expired_ids == [1]
    assert [event["id"] for event in selection.delivered] == [3]
    assert selection.below_cutoff_count == 1
    held = _select(
        [_event(4, score=60, kind="monitor")],
        {**_channel("monitor"), "minimum_score": 75},
        _sources(last_fetch_at=(NOW - timedelta(days=3)).isoformat()),
    )
    assert held.held_count == 1
    assert held.expired_ids == []


def test_zero_cutoff_preserves_ready_unscored_event_behavior():
    selection = _select([_event(1, score=None)], {**_channel(), "minimum_score": 0})

    assert [event["id"] for event in selection.delivered] == [1]
    assert selection.below_cutoff_count == 0


@pytest.mark.parametrize("event_type", ["discovered", "price_drop", "back_in_stock"])
def test_discount_gate_uses_current_reference_prices_before_the_cap(event_type):
    below = {
        **_event(1, kind="monitor", event_type=event_type, score=99),
        "item_raw_metadata": {"price": 70.01, "compare_at_price": 100, "discount_percent": 90},
        "payload": {"old_price": 150, "new_price": 70.01},
    }
    boundary = {
        **_event(2, kind="monitor", event_type=event_type, score=80),
        "item_raw_metadata": {"price": 0.07, "compare_at_price": 0.10},
        "payload": {"old_price": 0.08, "new_price": 0.07},
    }
    above = {
        **_event(3, kind="monitor", event_type=event_type, score=70),
        "item_raw_metadata": {"price": 60, "compare_at_price": 100},
    }

    selection = _select(
        [below, boundary, above], _channel("monitor", highlight_count=1),
        minimum_discount_percent=30,
    )

    assert [event["id"] for event in selection.delivered] == [2]
    assert selection.remaining_count == 1
    assert selection.below_discount_count == 1
    assert selection.expired_ids == selection.duplicate_ids == []


@pytest.mark.parametrize("metadata", [
    {}, None, {"discount_percent": 90}, {"price": 70},
    {"price": 70, "compare_at_price": 0},
    {"price": -1, "compare_at_price": 100},
    {"price": 70, "compare_at_price": -100},
    {"price": 100, "compare_at_price": 100},
    {"price": 110, "compare_at_price": 100},
    {"price": "70", "compare_at_price": 100},
    {"price": True, "compare_at_price": 100},
    {"price": 0, "compare_at_price": True},
    {"price": float("nan"), "compare_at_price": 100},
    {"price": 70, "compare_at_price": float("inf")},
])
def test_enabled_discount_gate_excludes_unknown_or_invalid_prices(metadata):
    event = {**_event(1, kind="monitor"), "item_raw_metadata": metadata}
    selection = _select([event], _channel("monitor"), minimum_discount_percent=30)
    assert selection.delivered == []
    assert selection.below_discount_count == 1
    assert selection.remaining_count == 0
    assert selection.expired_ids == []


@pytest.mark.parametrize("kind,minimum", [
    ("monitor", 0), ("editorial", 30), ("tracker", 30),
])
def test_discount_gate_does_not_change_other_kinds_or_disabled_behavior(kind, minimum):
    selection = _select(
        [_event(1, kind=kind)], _channel(kind), minimum_discount_percent=minimum,
    )
    assert [event["id"] for event in selection.delivered] == [1]
    assert selection.below_discount_count == 0


def test_full_discount_qualifies_and_expiry_still_closes_filtered_updates():
    free = {**_event(1, kind="monitor"),
            "item_raw_metadata": {"price": 0, "compare_at_price": 100}}
    expired = _event(2, kind="monitor", age_hours=9 * 24)

    selection = _select([free, expired], _channel("monitor"), minimum_discount_percent=100)

    assert [event["id"] for event in selection.delivered] == [1]
    assert selection.expired_ids == [2]
    assert selection.below_discount_count == 0
