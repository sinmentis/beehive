"""When a Monitor Source's snapshot is recorded silently: its first one, and the first after the
Source was pointed at something else or came back empty."""
from unittest.mock import AsyncMock, patch

import pytest

from beehive.ai.response_parser import RankedItem
from beehive.channels.collection import ChannelCollection
from beehive.collector.run_cycle import run_channel_cycle
from beehive.connectors.base import RawItem
from beehive.connectors.registry import register
from beehive.db.channels import create_channel, get_channel
from beehive.db.connection import connect, init_schema
from beehive.db.sources import create_source, get_source, update_source
from beehive.domain.channels import ChannelKind
from beehive.localization import localizer_for
from beehive.notify import LogNotifier

_EN_LOCALIZER = localizer_for("en")


class _Store:
    type_key = "stub_test_source"
    supported_channel_kinds = frozenset({ChannelKind.MONITOR})
    items = ()

    def validate_config(self, config):
        pass

    def fetch(self, config):
        return list(self.items)


async def _rank_everything_high(profile, candidates, language, model):
    return [RankedItem(item_key=c.item_key, score=90, summary="s", rationale="r")
            for c in candidates]


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "test.db"))
    init_schema(c)
    return c


def _stock(prefix, count=3):
    return [
        RawItem(external_id=f"{prefix}{n}", title=f"Item {prefix}{n}", url=f"https://x/{prefix}{n}",
                raw_metadata={"price": 10.0, "available": True})
        for n in range(count)
    ]


@pytest.fixture
def outlet(conn):
    """A monitor Channel with one stub Source, and a function that fetches it once and returns
    the external ids of the listings announced so far."""
    channel_id = create_channel(conn, "Outlet", "deals", kind="monitor")
    connector = _Store()
    register(connector)
    source_id = create_source(conn, channel_id, "stub_test_source", {"url": "https://one"})

    async def fetch(items):
        connector.items = items
        with patch(
            "beehive.collector.run_cycle.rank_monitor_channel",
            new=AsyncMock(side_effect=_rank_everything_high),
        ):
            await run_channel_cycle(
                conn, get_channel(conn, channel_id), LogNotifier(), localizer=_EN_LOCALIZER,
                force_fetch=True)
        return [row[0] for row in conn.execute(
            "SELECT items.external_id FROM item_events JOIN items ON items.id = item_id "
            "ORDER BY item_events.id")]

    return source_id, fetch


@pytest.mark.asyncio
async def test_a_monitor_source_pointed_elsewhere_takes_a_new_baseline(conn, outlet):
    source_id, fetch = outlet
    await fetch(_stock("a"))

    update_source(conn, source_id, "stub_test_source", {"url": "https://two"})
    assert await fetch(_stock("b")) == []
    assert await fetch([*_stock("b"), *_stock("c", 1)]) == ["c0"]


@pytest.mark.asyncio
async def test_renaming_a_monitor_source_does_not_silence_new_listings(conn, outlet):
    source_id, fetch = outlet
    await fetch(_stock("a"))

    update_source(conn, source_id, "stub_test_source", {"url": "https://one"}, "Renamed")
    assert await fetch([*_stock("a"), *_stock("b", 1)]) == ["b0"]


@pytest.mark.asyncio
async def test_a_first_fetch_that_found_nothing_is_not_a_baseline_yet(conn, outlet):
    _, fetch = outlet
    await fetch([])

    assert await fetch(_stock("a")) == []
    assert await fetch([*_stock("a"), *_stock("b", 1)]) == ["b0"]


def test_an_edit_during_the_baseline_fetch_still_gets_its_own_baseline(conn, outlet):
    source_id, _ = outlet
    source = get_source(conn, source_id)
    collection = ChannelCollection.for_channel(get_channel(conn, source["channel_id"]))
    update_source(conn, source_id, "stub_test_source", {"url": "https://two"})

    collection.ingest_fetch(
        conn, source_id, _stock("a"), now_iso="2026-07-01T00:00:00", baseline=True,
        fetched_config=source["config"])

    assert get_source(conn, source_id)["baseline_pending"] == 1
