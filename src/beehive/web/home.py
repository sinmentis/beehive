"""The home page's channel desk: one section per Channel, its state in the heading and its best
few rows beneath.

An Editorial Channel shows its top featured stories in the window (unread first for the Owner),
a Monitor Channel its best live listings, and a Tracker Channel its open lots at or above the
desk's score floor, soonest deadline first. Rows are chosen in SQL and dressed by the channel
pages' own view builders, so the home page never builds a whole Channel page."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import groupby

from beehive.channels import get_definition, require_channel_kind
from beehive.channels.views import (
    EditorialItemView,
    MonitorItemView,
    TrackerItemView,
    build_editorial_item_views,
    build_monitor_item_views,
    build_open_tracker_views,
)
from beehive.db.items import (
    count_active_monitor_listings_by_channel,
    count_desk_inventory,
    list_active_monitor_listings,
    list_dashboard_highlights,
    list_listed_lots_scoring,
)
from beehive.db.sources import list_by_channel as list_sources
from beehive.db.tracker_watches import list_tracker_watches
from beehive.domain.channels import ChannelKind
from beehive.localization import Localizer
from beehive.scheduling import ChannelFetchSchedule
from beehive.web.formatting import (
    fetch_stats_label,
    freshness_exact_time,
    freshness_label,
    next_fetch_countdown,
)

DESK_STORY_COUNT = 4
DESK_LISTING_COUNT = 5
DESK_LOT_COUNT = 5
# Auction lots are listed at any score, so the desk shows only the good ones: at least this
# score, or the Channel's own minimum when that is higher.
DESK_LOT_MINIMUM_SCORE = 80
# The brief page's back link returns to the home page.
DEEP_READ_ORIGIN = "dashboard"


@dataclass(frozen=True, slots=True)
class DeskSection:
    anchor: str
    channel_id: int
    name: str
    kind: str
    href: str
    freshness: str
    freshness_detail: str
    stories: tuple[EditorialItemView, ...] = ()
    story_total: int = 0
    story_unread: int = 0
    listings: tuple[MonitorItemView, ...] = ()
    listing_total: int = 0
    lots: tuple[TrackerItemView, ...] = ()
    lot_total: int = 0
    lot_minimum_score: int = 0
    watched_total: int | None = None
    failed_reminder_count: int = 0
    empty_message: str = ""
    empty_href: str = ""
    empty_link_label: str = ""
    # A wide section spans two of the desk's columns; see `_with_widths`.
    is_wide: bool = True


@dataclass(frozen=True, slots=True)
class RankedStory:
    """A row of the ranked list: a story and the Channel it came from."""

    story: EditorialItemView
    channel_id: int
    channel_name: str


def _freshness_detail(sources: list[dict], channel: dict, now: datetime, t: Localizer) -> str:
    """The heading's tooltip: exact fetch time, then the relative one, the next fetch and the
    last fetch's numbers, each only when known."""
    parts = (
        freshness_exact_time(sources),
        freshness_label(sources, t),
        next_fetch_countdown(sources, ChannelFetchSchedule.from_channel(channel), now, t),
        fetch_stats_label(sources, t),
    )
    return " · ".join(part for part in parts if part)


def build_channel_desk(
    conn: sqlite3.Connection,
    channels: list[dict],
    *,
    t: Localizer,
    now: datetime,
    is_owner: bool,
    csrf_token: str | None,
    published_from: str,
    published_to: str,
    story_counts: dict[int, dict[str, int]],
) -> tuple[DeskSection, ...]:
    """`story_counts` is `count_dashboard_signals_by_channel` for the same window; the route
    already needs it for the page's totals."""
    kinds = {
        channel["id"]: get_definition(require_channel_kind(channel["kind"])).kind
        for channel in channels
    }
    watches = (
        list_tracker_watches(conn, now)
        if is_owner and ChannelKind.TRACKER in kinds.values()
        else []
    )
    listing_counts = count_active_monitor_listings_by_channel(
        conn, [channel_id for channel_id, kind in kinds.items() if kind is ChannelKind.MONITOR]
    )
    sections = []
    for channel in channels:
        channel_id = channel["id"]
        kind = kinds[channel_id]
        sources = list_sources(conn, channel_id)
        heading = {
            "anchor": f"desk-{channel_id}",
            "channel_id": channel_id,
            "name": channel["name"],
            "kind": kind.value,
            "href": f"/channels/{channel_id}",
            "freshness": freshness_label(sources, t),
            "freshness_detail": _freshness_detail(sources, channel, now, t),
        }
        if kind is ChannelKind.EDITORIAL:
            rows = list_dashboard_highlights(
                conn,
                limit=DESK_STORY_COUNT,
                channel_id=channel_id,
                published_from=published_from,
                published_to=published_to,
                unread_first=is_owner,
            )
            counts = story_counts.get(channel_id, {"all": 0, "unread": 0, "high": 0})
            sections.append(
                DeskSection(
                    **heading,
                    stories=build_editorial_item_views(
                        conn,
                        rows,
                        t=t,
                        now=now,
                        is_owner=is_owner,
                        csrf_token=csrf_token,
                        deep_read_origin=DEEP_READ_ORIGIN,
                    ),
                    story_total=counts["all"],
                    story_unread=counts["unread"],
                )
            )
        elif kind is ChannelKind.MONITOR:
            rows = list_active_monitor_listings(conn, channel_id, limit=DESK_LISTING_COUNT)
            sections.append(
                DeskSection(
                    **heading,
                    listings=build_monitor_item_views(conn, rows, t=t),
                    listing_total=listing_counts.get(channel_id, 0),
                )
            )
        elif kind is ChannelKind.TRACKER:
            floor = max(channel["minimum_score"], DESK_LOT_MINIMUM_SCORE)
            lots, lot_total = build_open_tracker_views(
                conn,
                list_listed_lots_scoring(
                    conn, channel_id, minimum_score=DESK_LOT_MINIMUM_SCORE
                ),
                t=t,
                now=now,
                is_owner=is_owner,
                limit=DESK_LOT_COUNT,
            )
            sections.append(
                DeskSection(
                    **heading,
                    lots=lots,
                    lot_total=lot_total,
                    lot_minimum_score=floor,
                    failed_reminder_count=sum(
                        1 for watch in watches
                        if watch["channel_id"] == channel_id
                        and str(watch.get("last_error") or "").strip()
                    ),
                    watched_total=(
                        sum(
                            1
                            for watch in watches
                            if watch["channel_id"] == channel_id and watch["is_active"]
                        )
                        if is_owner
                        else None
                    ),
                )
            )
    empty_ids = [
        section.channel_id for section in sections
        if not (section.stories or section.listings or section.lots)
    ]
    inventory = count_desk_inventory(conn, empty_ids, published_from, published_to)
    for index, section in enumerate(sections):
        if section.channel_id not in empty_ids:
            continue
        counts = inventory.get(section.channel_id, {})
        target = f"{section.href}?show_below=1" if is_owner else section.href
        label = t.text("web.reading.desk.browse_all" if is_owner else "web.reading.desk.open_channel")
        if not counts.get("total"):
            message = t.text("web.reading.desk.empty_uncollected")
            if is_owner:
                target = f"/admin/channels/{section.channel_id}/edit?section=sources"
                label = t.text("web.reading.desk.check_collection")
        elif section.kind == "editorial":
            if not counts["recent"]:
                reason = "window"
            elif counts["unranked_recent"] == counts["recent"]:
                reason = "unranked"
            else:
                reason = "criteria"
            message = t.text(f"web.reading.desk.empty_{reason}")
            target = f"/archive?channel={section.channel_id}"
            label = t.text("web.reading.desk.browse_history")
        elif section.kind == "monitor":
            message = t.text(
                "web.reading.desk.empty_criteria" if counts["available"]
                else "web.reading.desk.no_listings"
            )
        else:
            message = t.text("web.reading.desk.no_lots", score=section.lot_minimum_score)
        sections[index] = replace(
            section, empty_message=message, empty_href=target, empty_link_label=label,
        )
    return _with_widths(sections)


def _with_widths(sections: list[DeskSection]) -> tuple[DeskSection, ...]:
    """Lay the desk out in a two-column grid with no holes, in the Owner's Channel order.

    Store and auction sections are a strip of photos and need the full width. News sections pair
    up; when a run of them is odd, its first takes the full width and leads with its top story."""
    laid_out: list[DeskSection] = []
    for is_news, group in groupby(sections, key=lambda section: section.kind == "editorial"):
        run = list(group)
        for index, section in enumerate(run):
            leads = index == 0 and len(run) % 2 == 1
            laid_out.append(replace(section, is_wide=not is_news or leads))
    return tuple(laid_out)


def build_ranked_stories(
    conn: sqlite3.Connection,
    rows: list[dict],
    *,
    t: Localizer,
    now: datetime,
    is_owner: bool,
    csrf_token: str | None,
) -> tuple[RankedStory, ...]:
    """The ranked list's rows, from `list_dashboard_highlights` rows, in their order."""
    stories = build_editorial_item_views(
        conn,
        rows,
        t=t,
        now=now,
        is_owner=is_owner,
        csrf_token=csrf_token,
        deep_read_origin=DEEP_READ_ORIGIN,
    )
    return tuple(
        RankedStory(story=story, channel_id=row["item_channel_id"], channel_name=row["channel_name"])
        for story, row in zip(stories, rows, strict=True)
    )
