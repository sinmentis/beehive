"""Typed Channel page-model layer.

`build_channel_page` is the single seam a Channel drill-down route calls: it resolves the
Channel's `ChannelDefinition` once and returns a discriminated, frozen page object
(`EditorialPage` / `MonitorPage` / `TrackerPage`) whose `template_name` is the definition's
`panel_template`. Callers never branch on `channel["kind"]` and templates never inspect
`raw_metadata` -- every presentation value (labels, prices, discounts, deadlines, deep-read and
watch state) is normalized here into typed fields.

Layering: this module belongs to the same lower layers as `channels/tracker.py`, so -- like that
module -- it does all presentation through `beehive.localization` directly and never imports
`beehive.web`. Source labels come from `beehive.source_labels`, the one home every layer shares.
"""
from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Mapping
from urllib.parse import urlencode

from beehive import source_labels
from beehive.auction import format_auction_amount
from beehive.channels.definitions import ChannelDefinition, get_definition, require_channel_kind
from beehive.channels.product_category import ProductCategory, classify_product
from beehive.channels.tracker import adapter_for_source
from beehive.db.deep_reads import DeepRead, get_deep_reads_for_items
from beehive.db.item_events import latest_actionable_events_for_items
from beehive.db.items import list_by_channel
from beehive.db.tracker_watches import get_tracker_watch_states, list_tracker_watches
from beehive.domain.channels import ChannelKind
from beehive.featured import (
    DEFAULT_FEATURED_WINDOW_DAYS,
    featured_utc_bounds,
    load_featured_window_days,
)
from beehive.localization import Localizer
from beehive.scheduling import HOST_TZ
from beehive.text_search import fold
from beehive.url_safety import is_safe_external_href, safe_external_href

Row = Mapping[str, object]

DEFAULT_PER_PAGE = 24
MAX_PER_PAGE = 100

# An active Tracker listing whose deadline falls within this window is surfaced under "ending
# soon" rather than "upcoming". One day is a reasonable first default; a route may later make it
# configurable.
ENDING_SOON_WINDOW = timedelta(hours=24)

_DEEP_READ_ORIGIN = "channel"

_OFFICIAL_FEED_CATEGORY_SOURCES = frozenset(source_labels.OFFICIAL_FEED_LABELS)


# --------------------------------------------------------------------------------------------
# Schema-safe field readers. A missing/mistyped column is an impossible schema/programmer error
# and raises loudly; only optional metadata *values* are coerced leniently (see below).
# --------------------------------------------------------------------------------------------
def _req_int(row: Row, key: str) -> int:
    value = row[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int for {key!r}, got {type(value).__name__}")
    return value


def _req_str(row: Row, key: str) -> str:
    value = row[key]
    if not isinstance(value, str):
        raise TypeError(f"expected str for {key!r}, got {type(value).__name__}")
    return value


def _req_bool(row: Row, key: str) -> bool:
    value = row[key]
    if not isinstance(value, bool):
        raise TypeError(f"expected bool for {key!r}, got {type(value).__name__}")
    return value


def _opt_str(row: Row, key: str) -> str | None:
    value = row.get(key)
    return value if isinstance(value, str) else None


def _raw_number(row: Row, key: str) -> float | None:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _opt_score(row: Row, key: str) -> int | None:
    """AI score normalized to a display integer in Python (templates never round)."""
    raw = _raw_number(row, key)
    return int(round(raw)) if raw is not None else None


def _feedback_value(row: Row) -> int | None:
    value = row.get("vote_value")
    return int(value) if value in (-1, 1) else None


def _metadata(item: Row) -> Mapping[str, object]:
    value = item["raw_metadata"]
    if not isinstance(value, dict):
        raise TypeError("items row is missing decoded raw_metadata dict")
    return value


def _as_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _clean_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _plain_display_text(value: object) -> str:
    return (_clean_text(value) or "").replace("**", "")


# The render-safety rule itself lives in `beehive.url_safety`; these are local names for it so
# the rest of this module reads unchanged.
_is_safe_url = is_safe_external_href
_safe_external_href = safe_external_href


def _safe_image_url(value: object) -> str | None:
    """An external image `src` only when it is a non-empty http/https URL, else None, so a
    template can render <img> without validating the URL itself."""
    text = _clean_text(value)
    return text if text is not None and _is_safe_url(text) else None


def _open_url(item_id: int, item_url: str) -> str:
    """The internal open/redirect route, but only when the original item URL is itself safe;
    an unsafe URL degrades to a non-navigating anchor. The /items/{id}/open route re-validates
    the destination on redirect."""
    return f"/items/{item_id}/open" if _is_safe_url(item_url) else "#"


def _relative_time(iso_str: str, t: Localizer, now: datetime) -> str:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    minutes = int((now - dt).total_seconds() // 60)
    if minutes < 1:
        return t.text("web.time.just_now")
    if minutes < 60:
        return t.text("web.time.minutes_ago", count=minutes)
    hours = minutes // 60
    if hours < 24:
        return t.text("web.time.hours_ago", count=hours)
    return t.text("web.time.days_ago", count=hours // 24)


def _host_local_label(iso_str: str) -> str:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(HOST_TZ).strftime("%Y-%m-%d %H:%M %Z")


def _source_label(item: Row, t: Localizer) -> str:
    config = source_labels.parse_source_config(item.get("source_config"))
    return source_labels.reading_source_label(_req_str(item, "source_type"), config, t)


def _editorial_engagement_label(item: Row, t: Localizer) -> str:
    source_type = _req_str(item, "source_type")
    metadata = _metadata(item)
    if source_type == "reddit_subreddit":
        return t.text(
            "web.engagement.reddit",
            score=metadata.get("score", 0),
            comments=metadata.get("num_comments", 0),
        )
    if source_type == "google_news_query":
        return _clean_text(metadata.get("source_name")) or ""
    if source_type == "rss_feed":
        return _clean_text(metadata.get("feed_title")) or ""
    if source_type in {"hackernews_stories", "hackernews_query"}:
        return t.text(
            "web.engagement.hackernews",
            score=metadata.get("score", 0),
            comments=metadata.get("num_comments", 0),
        )
    if source_type in _OFFICIAL_FEED_CATEGORY_SOURCES:
        return _clean_text(metadata.get("category")) or ""
    return ""


def _editorial_byline(item: Row, source_label: str, engagement_label: str) -> tuple[str, ...]:
    """Where a story came from, as a reader wants it. A news search names the outlet (its query
    is an internal detail), a feed its own title; a forum adds votes and comments only once there
    are some."""
    source_type = _req_str(item, "source_type")
    if source_type in {"google_news_query", "rss_feed"}:
        return (engagement_label or source_label,)
    if source_type in {"reddit_subreddit", "hackernews_stories", "hackernews_query"}:
        metadata = _metadata(item)
        engaged = any(_as_number(metadata.get(key)) for key in ("score", "num_comments"))
        return (source_label, engagement_label) if engaged else (source_label,)
    return (source_label, engagement_label) if engagement_label else (source_label,)


def _discount_percent(price: float | None, compare_at_price: float | None, on_sale: bool) -> int | None:
    """Currency-agnostic percent-off, the only discount signal these storefront feeds expose
    (no feed carries a currency code). Rounded down, so a listing shown as 30% off passes a 30%
    filter here and in the digest, and one at 29.6% passes neither."""
    if not on_sale or price is None or compare_at_price is None:
        return None
    if compare_at_price <= 0 or price < 0 or compare_at_price <= price:
        return None
    # Decimal, as in the digest's rule: binary fractions would show 7% off 10.00 as 6%.
    original = Decimal(str(compare_at_price))
    return math.floor((original - Decimal(str(price))) * 100 / original)


# --------------------------------------------------------------------------------------------
# Pagination
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Pagination:
    """Deterministic page window over a materialized, already-sorted row set. `page`/`per_page`
    are validated on construction (an out-of-range value is a bad request, not an empty page);
    a `page` past the last page is a normal empty state, not an error."""

    page: int
    per_page: int
    total: int

    def __post_init__(self) -> None:
        if self.page < 1:
            raise ValueError(f"page must be >= 1, got {self.page}")
        if not 1 <= self.per_page <= MAX_PER_PAGE:
            raise ValueError(f"per_page must be between 1 and {MAX_PER_PAGE}, got {self.per_page}")
        if self.total < 0:
            raise ValueError(f"total must be >= 0, got {self.total}")

    @property
    def page_count(self) -> int:
        return (self.total + self.per_page - 1) // self.per_page

    @property
    def has_previous(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.page_count

    @property
    def previous_page(self) -> int:
        """Where "previous" leads: the page before, or from a page past the end, the last one."""
        return max(1, min(self.page - 1, self.page_count))

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.per_page


def _matches_search(query: str | None, *fields: str | None) -> bool:
    wanted = fold((query or "").strip())
    if not wanted:
        return True
    return wanted in fold(" ".join(field for field in fields if field))


@dataclass(frozen=True, slots=True)
class ChannelCriteriaView:
    minimum_score: int
    total_count: int
    matched_count: int
    hidden_count: int
    unranked_count: int
    showing_below_threshold: bool


# --------------------------------------------------------------------------------------------
# Deep read (Editorial only)
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class DeepReadActionView:
    """State + allowlisted URLs for one ranked Editorial item's Deep Read control. Mirrors the
    display contract of the brief page (web/deep_read_view.build_brief_context); `csrf_token` is present only
    for the owner."""

    status: str
    origin: str
    channel_id: int | None
    brief_url: str
    request_url: str
    csrf_token: str | None
    is_ready: bool
    is_failed: bool
    is_pending: bool
    can_start: bool
    can_regenerate: bool
    has_saved_result: bool = False


def _deep_read_action(
    item_id: int,
    channel_id: int,
    deep_read: DeepRead | None,
    *,
    is_owner: bool,
    csrf_token: str | None,
    origin: str = _DEEP_READ_ORIGIN,
) -> DeepReadActionView:
    """`origin` is where the brief's back link returns: the Channel ("channel", the default) or
    the home page ("dashboard"). Only a Channel origin carries the channel id."""
    status = deep_read.status if deep_read is not None else "not_requested"
    brief_channel_id = channel_id if origin == _DEEP_READ_ORIGIN else None
    query = urlencode(
        {"origin": origin, "channel_id": channel_id}
        if brief_channel_id is not None
        else {"origin": origin}
    )
    return DeepReadActionView(
        status=status,
        origin=origin,
        channel_id=brief_channel_id,
        brief_url=f"/items/{item_id}/brief?{query}",
        request_url=f"/items/{item_id}/deep-read",
        csrf_token=csrf_token if is_owner else None,
        is_ready=status == "ready",
        is_failed=status == "failed",
        is_pending=status in ("pending", "processing"),
        can_start=is_owner and status == "not_requested",
        can_regenerate=is_owner and status in ("ready", "failed"),
        has_saved_result=deep_read is not None and deep_read.result_json is not None,
    )


# --------------------------------------------------------------------------------------------
# Editorial
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class EditorialItemView:
    id: int
    is_read: bool
    ai_score: int | None
    ai_summary: str | None
    ai_rationale: str | None
    title: str
    source_label: str
    engagement_label: str
    byline: tuple[str, ...]
    age: str
    exact_time: str
    open_url: str
    safe_url: str
    vote_value: int | None
    vote_reason: str | None
    best_comment_summary: str | None
    deep_read: DeepReadActionView | None


@dataclass(frozen=True, slots=True)
class EditorialQuery:
    page: int = 1
    per_page: int = DEFAULT_PER_PAGE
    search: str | None = None
    # A story the Owner has just marked read by judging it (not relevant) stays listed for this
    # one render, so it does not vanish from under the reason field it just opened.
    keep_item_id: int | None = None


@dataclass(frozen=True, slots=True)
class EditorialPage:
    template_name: str
    channel_id: int
    channel_name: str
    highlighted: tuple[EditorialItemView, ...]
    folded: tuple[EditorialItemView, ...]
    unread_count: int
    read_count: int
    show_read: bool
    search: str | None
    folded_pagination: Pagination
    criteria: ChannelCriteriaView
    matching_count: int = 0
    matching_unread_count: int = 0
    matching_read_count: int = 0
    window_days: int | None = DEFAULT_FEATURED_WINDOW_DAYS


def _editorial_item(
    item: Row,
    t: Localizer,
    now: datetime,
    *,
    is_owner: bool,
    channel_id: int,
    deep_read: DeepRead | None,
    csrf_token: str | None,
    deep_read_origin: str = _DEEP_READ_ORIGIN,
) -> EditorialItemView:
    item_id = _req_int(item, "id")
    url = _req_str(item, "url")
    safe_url = _safe_external_href(url)
    created_at = _opt_str(item, "created_at")
    ai_score = _opt_score(item, "ai_score")
    source_label = _source_label(item, t)
    engagement_label = _editorial_engagement_label(item, t)
    return EditorialItemView(
        id=item_id,
        is_read=bool(_req_int(item, "is_read")),
        ai_score=ai_score,
        ai_summary=_clean_text(item.get("ai_summary")),
        ai_rationale=_clean_text(item.get("ai_rationale")),
        title=_req_str(item, "title"),
        source_label=source_label,
        engagement_label=engagement_label,
        byline=_editorial_byline(item, source_label, engagement_label),
        age=_relative_time(created_at, t, now) if created_at else "",
        exact_time=_host_local_label(created_at) if created_at else "",
        open_url=_open_url(item_id, url),
        safe_url=safe_url,
        vote_value=_opt_score(item, "vote_value"),
        # The private downvote reason is owner-only; anonymous readers only ever see the arrow.
        vote_reason=_clean_text(item.get("vote_reason")) if is_owner else None,
        best_comment_summary=_clean_text(item.get("best_comment_summary")),
        # Only a ranked item can carry a Deep Read (the request route and worker both reject an
        # unranked item).
        deep_read=(
            _deep_read_action(
                item_id,
                channel_id,
                deep_read,
                is_owner=is_owner,
                csrf_token=csrf_token,
                origin=deep_read_origin,
            )
            if ai_score is not None
            else None
        ),
    )


def build_editorial_item_views(
    conn: sqlite3.Connection,
    items: list[Row],
    *,
    t: Localizer,
    now: datetime,
    is_owner: bool,
    csrf_token: str | None,
    deep_read_origin: str = _DEEP_READ_ORIGIN,
) -> tuple[EditorialItemView, ...]:
    """Views for an already-chosen list of Editorial rows, in the given order, with their Deep
    Read states fetched in one query. Each row names its own Channel (`item_channel_id` from the
    home page's cross-Channel queries, else the Source's `channel_id`)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    deep_reads = get_deep_reads_for_items(conn, [_req_int(item, "id") for item in items])
    return tuple(
        _editorial_item(
            item,
            t,
            now,
            is_owner=is_owner,
            channel_id=_req_int(
                item, "item_channel_id" if "item_channel_id" in item else "channel_id"
            ),
            deep_read=deep_reads.get(_req_int(item, "id")),
            csrf_token=csrf_token,
            deep_read_origin=deep_read_origin,
        )
        for item in items
    )


def _story_matches(item: Row, search: str | None, t: Localizer) -> bool:
    return _matches_search(
        search,
        _req_str(item, "title"),
        _opt_str(item, "ai_summary"),
        _opt_str(item, "ai_rationale"),
        _opt_str(item, "body"),
        _source_label(item, t),
    )


def _reaches_score(item: Row, minimum_score: int) -> bool:
    score = _raw_number(item, "ai_score")
    return score is None or score >= minimum_score


def editorial_search_ids(
    conn: sqlite3.Connection, channel: Row, *, search: str, show_below_score: bool, t: Localizer
) -> list[int]:
    """The ids of every story an Editorial Channel's page counts as a result of `search`."""
    minimum_score = _req_int(channel, "minimum_score")
    return [
        _req_int(item, "id")
        for item in list_by_channel(conn, _req_int(channel, "id"))
        if (show_below_score or _reaches_score(item, minimum_score))
        and _story_matches(item, search, t)
    ]


def _build_editorial_page(
    conn: sqlite3.Connection,
    items: list[Row],
    definition: ChannelDefinition,
    channel_id: int,
    channel_name: str,
    highlight_count: int,
    t: Localizer,
    now: datetime,
    *,
    is_owner: bool,
    csrf_token: str | None,
    show_read: bool,
    query: EditorialQuery,
    criteria: ChannelCriteriaView,
    window_days: int | None,
) -> EditorialPage:
    unread_count = sum(1 for item in items if not bool(_req_int(item, "is_read")))
    read_count = len(items) - unread_count
    matching_rows = [item for item in items if _story_matches(item, query.search, t)]
    matching_unread = sum(not bool(_req_int(item, "is_read")) for item in matching_rows)
    filtered_rows = matching_rows if show_read else [
        item for item in matching_rows
        if not bool(_req_int(item, "is_read")) or _req_int(item, "id") == query.keep_item_id
    ]
    highlighted_rows = filtered_rows[:highlight_count] if query.page == 1 else []
    folded_rows = filtered_rows[highlight_count:]
    folded_pagination = Pagination(
        page=query.page,
        per_page=query.per_page,
        total=len(folded_rows),
    )
    folded_window = folded_rows[
        folded_pagination.offset : folded_pagination.offset + folded_pagination.per_page
    ]
    page_rows = [*highlighted_rows, *folded_window]
    deep_reads = get_deep_reads_for_items(
        conn, [_req_int(item, "id") for item in page_rows]
    )
    views = {
        _req_int(item, "id"): _editorial_item(
            item,
            t,
            now,
            is_owner=is_owner,
            channel_id=channel_id,
            deep_read=deep_reads.get(_req_int(item, "id")),
            csrf_token=csrf_token,
        )
        for item in page_rows
    }
    highlighted = tuple(views[_req_int(item, "id")] for item in highlighted_rows)
    folded = tuple(views[_req_int(item, "id")] for item in folded_window)
    return EditorialPage(
        template_name=definition.panel_template,
        channel_id=channel_id,
        channel_name=channel_name,
        highlighted=highlighted,
        folded=folded,
        unread_count=unread_count,
        read_count=read_count,
        show_read=show_read,
        search=query.search,
        folded_pagination=folded_pagination,
        criteria=criteria,
        matching_count=len(filtered_rows),
        matching_unread_count=matching_unread,
        matching_read_count=len(matching_rows) - matching_unread,
        window_days=window_days,
    )


# --------------------------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------------------------
class MonitorSort(str, Enum):
    SCORE = "score"
    NEWEST = "newest"
    PRICE_ASC = "price_asc"
    PRICE_DESC = "price_desc"
    DISCOUNT = "discount"


class MonitorGender(str, Enum):
    WOMEN = "women"
    MEN = "men"
    KIDS = "kids"
    UNISEX = "unisex"


_MONITOR_GENDER_PATTERNS = (
    (
        MonitorGender.WOMEN,
        re.compile(
            r"\b(?:women(?:'s|s)?|woman(?:'s|s)?|lad(?:y|ies)|female)\b",
            re.IGNORECASE,
        ),
    ),
    (
        MonitorGender.MEN,
        re.compile(r"\b(?:men(?:'s|s)?|male)\b", re.IGNORECASE),
    ),
    (
        MonitorGender.KIDS,
        re.compile(
            r"\b(?:kid(?:'s|s)?|child(?:ren|'s)?|boy(?:'s|s)?|girl(?:'s|s)?|"
            r"youth|junior(?:'s|s)?|toddler(?:'s|s)?|bab(?:y|ies)|"
            r"infant(?:'s|s)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        MonitorGender.UNISEX,
        re.compile(r"\bunisex\b", re.IGNORECASE),
    ),
)


@dataclass(frozen=True, slots=True)
class MonitorQuery:
    """The route-supplied catalogue view: which page of the active listing to show, how to sort
    it, and which listings to keep. Every field has a stable default so callers that only page
    need not restate the rest, and the same values are echoed back on `MonitorPage` for form
    state when a route is wired. Availability is not a filter here -- it decides which section a
    listing lands in (see _build_monitor_page)."""

    page: int = 1
    history_page: int = 1
    per_page: int = DEFAULT_PER_PAGE
    sort: MonitorSort = MonitorSort.SCORE
    on_sale_only: bool = False
    vendors: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    genders: tuple[MonitorGender, ...] = ()
    # Values to leave out, such as kids' wear. A value both kept and left out is left out.
    exclude_vendors: tuple[str, ...] = ()
    exclude_sources: tuple[str, ...] = ()
    exclude_genders: tuple[MonitorGender, ...] = ()
    categories: tuple[ProductCategory, ...] = ()
    exclude_categories: tuple[ProductCategory, ...] = ()
    search: str | None = None
    # Keep only listings at least this many percent below their merchant reference price. A
    # listing with no reference price has no discount to compare, so any threshold drops it.
    min_discount: int | None = None


@dataclass(frozen=True, slots=True)
class MonitorChangeMarker:
    """A presentation-safe "what changed" badge for a listing, distilled from the latest
    item_events row (see db.item_events.latest_actionable_events_for_items). `event_type` is one of
    'discovered' / 'price_drop' / 'back_in_stock'; the old/new price fields are populated only for
    a price drop. The raw event payload/JSON never reaches this model -- only these normalized
    values do."""

    event_type: str
    old_price: float | None
    old_price_label: str | None
    new_price: float | None
    new_price_label: str | None


@dataclass(frozen=True, slots=True)
class MonitorItemView:
    id: int
    fetched_at: str
    title: str
    open_url: str
    safe_url: str
    image_url: str | None
    source_label: str
    ai_score: int | None
    ai_summary: str | None
    ai_rationale: str | None
    price: float | None
    price_label: str | None
    compare_at_price: float | None
    compare_at_price_label: str | None
    discount_percent: int | None
    is_on_sale: bool
    # A listing's status is the (is_present, is_available) pair: present + available is the live
    # catalogue; present + unavailable is out of stock; not present is removed/delisted. The
    # Active section is exactly present + available; everything else is Unavailable history.
    is_present: bool
    is_available: bool
    vendor: str | None
    product_type: str | None
    genders: frozenset[MonitorGender]
    category: ProductCategory
    change: MonitorChangeMarker | None
    feedback_value: int | None
    search_body: str = ""


@dataclass(frozen=True, slots=True)
class MonitorGenderOption:
    value: str
    label: str
    selected: bool
    excluded: bool = False


@dataclass(frozen=True, slots=True)
class MonitorCategoryOption:
    value: str
    label: str
    selected: bool
    excluded: bool = False


@dataclass(frozen=True, slots=True)
class MonitorPage:
    template_name: str
    channel_id: int
    channel_name: str
    items: tuple[MonitorItemView, ...]
    history: tuple[MonitorItemView, ...]
    pagination: Pagination
    history_pagination: Pagination
    sort: MonitorSort
    on_sale_only: bool
    vendors: tuple[str, ...]
    sources: tuple[str, ...]
    genders: tuple[MonitorGender, ...]
    gender_labels: tuple[str, ...]
    search: str | None
    vendor_options: tuple[str, ...]
    source_options: tuple[str, ...]
    gender_options: tuple[MonitorGenderOption, ...]
    criteria: ChannelCriteriaView
    excluded_vendors: tuple[str, ...] = ()
    excluded_sources: tuple[str, ...] = ()
    excluded_genders: tuple[MonitorGender, ...] = ()
    min_discount: int | None = None
    categories: tuple[ProductCategory, ...] = ()
    excluded_categories: tuple[ProductCategory, ...] = ()
    category_options: tuple[MonitorCategoryOption, ...] = ()


_MONITOR_EVENT_TYPES = frozenset({"discovered", "price_drop", "back_in_stock"})


def _monitor_change_marker(
    event: Row | None,
    currency_code: str | None,
) -> MonitorChangeMarker | None:
    if event is None:
        return None
    event_type = event.get("event_type")
    if not isinstance(event_type, str) or event_type not in _MONITOR_EVENT_TYPES:
        return None
    old_price: float | None = None
    new_price: float | None = None
    if event_type == "price_drop":
        payload = event.get("payload")
        if isinstance(payload, dict):
            old_price = _as_number(payload.get("old_price"))
            new_price = _as_number(payload.get("new_price"))
            payload_currency = _clean_text(payload.get("currency_code"))
            if payload_currency:
                currency_code = payload_currency
    return MonitorChangeMarker(
        event_type=event_type,
        old_price=old_price,
        old_price_label=format_auction_amount(old_price, currency_code),
        new_price=new_price,
        new_price_label=format_auction_amount(new_price, currency_code),
    )


def _monitor_genders(
    title: str,
    metadata: Mapping[str, object],
) -> frozenset[MonitorGender]:
    parts = [title]
    product_type = _clean_text(metadata.get("product_type"))
    if product_type:
        parts.append(product_type)
    tags = metadata.get("tags")
    if isinstance(tags, list):
        parts.extend(
            tag.strip()
            for tag in tags
            if isinstance(tag, str) and tag.strip()
        )
    text = " ".join(parts)
    matched = frozenset(
        gender
        for gender, pattern in _MONITOR_GENDER_PATTERNS
        if pattern.search(text)
    )
    return matched or frozenset({MonitorGender.UNISEX})


def _monitor_item(item: Row, t: Localizer, event: Row | None) -> MonitorItemView:
    item_id = _req_int(item, "id")
    title = _req_str(item, "title")
    url = _req_str(item, "url")
    metadata = _metadata(item)
    price = _as_number(metadata.get("price"))
    compare_at_price = _as_number(metadata.get("compare_at_price"))
    on_sale = bool(metadata.get("on_sale"))
    currency_code = _clean_text(metadata.get("currency_code"))
    return MonitorItemView(
        id=item_id,
        fetched_at=_req_str(item, "fetched_at"),
        title=title,
        open_url=_open_url(item_id, url),
        safe_url=_safe_external_href(url),
        image_url=_safe_image_url(metadata.get("image_url")),
        source_label=_source_label(item, t),
        ai_score=_opt_score(item, "ai_score"),
        ai_summary=_clean_text(item.get("ai_summary")),
        ai_rationale=_clean_text(item.get("ai_rationale")),
        price=price,
        price_label=format_auction_amount(price, currency_code),
        compare_at_price=compare_at_price,
        compare_at_price_label=format_auction_amount(compare_at_price, currency_code),
        discount_percent=_discount_percent(price, compare_at_price, on_sale),
        is_on_sale=on_sale,
        is_present=_opt_str(item, "inactive_at") is None,
        is_available=bool(metadata.get("available")),
        vendor=_clean_text(metadata.get("vendor")),
        product_type=_clean_text(metadata.get("product_type")),
        genders=_monitor_genders(title, metadata),
        category=classify_product(_clean_text(metadata.get("product_type")), title),
        change=_monitor_change_marker(event, currency_code),
        feedback_value=_feedback_value(item),
        search_body=_opt_str(item, "body") or "",
    )


def _monitor_fetch_timestamp(value: str) -> float:
    fetched_at = datetime.fromisoformat(value)
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    return fetched_at.timestamp()


def _monitor_sort_key(sort: MonitorSort):
    # Every key ends in the item id so ties break deterministically and pagination is stable.
    if sort is MonitorSort.NEWEST:
        return lambda v: (-_monitor_fetch_timestamp(v.fetched_at), -v.id)
    if sort is MonitorSort.PRICE_ASC:
        return lambda v: (v.price is None, v.price if v.price is not None else 0.0, v.id)
    if sort is MonitorSort.PRICE_DESC:
        return lambda v: (v.price is None, -(v.price if v.price is not None else 0.0), v.id)
    if sort is MonitorSort.DISCOUNT:
        return lambda v: (
            v.discount_percent is None,
            -(v.discount_percent if v.discount_percent is not None else 0),
            v.id,
        )
    # SCORE: highest AI score first, unranked last, id tie-break.
    return lambda v: (v.ai_score is None, -(v.ai_score if v.ai_score is not None else 0), v.id)


def _canonical_filter_values(
    values: tuple[str, ...],
    options: tuple[str, ...],
) -> tuple[str, ...]:
    options_by_key = {option.casefold(): option for option in options}
    selected: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = value.strip()
        key = normalized.casefold()
        if not normalized or key in seen:
            continue
        seen.add(key)
        selected.append(options_by_key.get(key, normalized))
    return tuple(selected)


def _canonical_monitor_genders(
    values: tuple[MonitorGender, ...],
) -> tuple[MonitorGender, ...]:
    selected: list[MonitorGender] = []
    seen: set[MonitorGender] = set()
    for value in values:
        if not isinstance(value, MonitorGender):
            raise ValueError(f"unknown monitor gender: {value!r}")
        if value not in seen:
            seen.add(value)
            selected.append(value)
    return tuple(selected)


def _canonical_monitor_categories(
    values: tuple[ProductCategory, ...],
) -> tuple[ProductCategory, ...]:
    selected: list[ProductCategory] = []
    for value in values:
        if not isinstance(value, ProductCategory):
            raise ValueError(f"unknown product category: {value!r}")
        if value not in selected:
            selected.append(value)
    return tuple(selected)


def _passes_monitor_filters(
    view: MonitorItemView,
    query: MonitorQuery,
    *,
    vendor_keys: frozenset[str],
    source_keys: frozenset[str],
    genders: frozenset[MonitorGender],
    excluded_vendor_keys: frozenset[str] = frozenset(),
    excluded_source_keys: frozenset[str] = frozenset(),
    excluded_genders: frozenset[MonitorGender] = frozenset(),
    categories: frozenset[ProductCategory] = frozenset(),
    excluded_categories: frozenset[ProductCategory] = frozenset(),
) -> bool:
    if query.on_sale_only and not view.is_on_sale:
        return False
    if query.min_discount and (
        view.discount_percent is None or view.discount_percent < query.min_discount
    ):
        return False
    if (view.vendor or "").casefold() in excluded_vendor_keys:
        return False
    if view.source_label.casefold() in excluded_source_keys:
        return False
    if not view.genders.isdisjoint(excluded_genders):
        return False
    if vendor_keys and (view.vendor or "").casefold() not in vendor_keys:
        return False
    if source_keys and view.source_label.casefold() not in source_keys:
        return False
    if genders and view.genders.isdisjoint(genders):
        return False
    if view.category in excluded_categories:
        return False
    if categories and view.category not in categories:
        return False
    return _matches_search(
        query.search,
        view.title,
        view.ai_summary,
        view.ai_rationale,
        view.vendor,
        view.product_type,
        view.source_label,
        view.search_body,
    )


def _build_monitor_page(
    conn: sqlite3.Connection,
    items: list[Row],
    definition: ChannelDefinition,
    channel_id: int,
    channel_name: str,
    t: Localizer,
    query: MonitorQuery,
    criteria: ChannelCriteriaView,
) -> MonitorPage:
    latest_events = latest_actionable_events_for_items(
        conn, [_req_int(item, "id") for item in items]
    )
    active_views: list[MonitorItemView] = []
    history_views: list[MonitorItemView] = []
    for item in items:
        view = _monitor_item(item, t, latest_events.get(_req_int(item, "id")))
        # Active/Available = present AND in stock. Unavailable history holds both present-but-
        # out-of-stock listings and inactive/removed rows; each keeps its own is_present flag so
        # status text can still tell "out of stock" from "removed". A return to stock flips
        # is_available true and the listing lands back in Active on the next build.
        if view.is_present and view.is_available:
            active_views.append(view)
        else:
            history_views.append(view)

    option_views = (*active_views, *history_views)
    vendor_options = tuple(
        sorted({view.vendor for view in active_views if view.vendor}, key=str.casefold)
    )
    source_options = tuple(
        sorted(
            {view.source_label for view in option_views if view.source_label},
            key=str.casefold,
        )
    )
    excluded_vendors = _canonical_filter_values(query.exclude_vendors, vendor_options)
    excluded_sources = _canonical_filter_values(query.exclude_sources, source_options)
    excluded_genders = _canonical_monitor_genders(query.exclude_genders)
    excluded_vendor_keys = frozenset(value.casefold() for value in excluded_vendors)
    excluded_source_keys = frozenset(value.casefold() for value in excluded_sources)
    excluded_gender_set = frozenset(excluded_genders)
    selected_vendors = tuple(
        value
        for value in _canonical_filter_values(query.vendors, vendor_options)
        if value.casefold() not in excluded_vendor_keys
    )
    selected_sources = tuple(
        value
        for value in _canonical_filter_values(query.sources, source_options)
        if value.casefold() not in excluded_source_keys
    )
    selected_genders = tuple(
        gender
        for gender in _canonical_monitor_genders(query.genders)
        if gender not in excluded_gender_set
    )
    vendor_keys = frozenset(value.casefold() for value in selected_vendors)
    source_keys = frozenset(value.casefold() for value in selected_sources)
    genders = frozenset(selected_genders)
    excluded_categories = _canonical_monitor_categories(query.exclude_categories)
    excluded_category_set = frozenset(excluded_categories)
    selected_categories = tuple(
        category
        for category in _canonical_monitor_categories(query.categories)
        if category not in excluded_category_set
    )
    category_set = frozenset(selected_categories)
    exclusions = {
        "excluded_vendor_keys": excluded_vendor_keys,
        "excluded_source_keys": excluded_source_keys,
        "excluded_genders": excluded_gender_set,
        "categories": category_set,
        "excluded_categories": excluded_category_set,
    }
    # Offer the categories this Channel's listings actually fall into, in the fixed enum order.
    # A Channel whose listings all land in OTHER has nothing to choose between.
    available_categories = frozenset(view.category for view in option_views)
    useful_categories = available_categories | category_set | excluded_category_set
    if available_categories <= {ProductCategory.OTHER} and not (
        category_set or excluded_category_set
    ):
        useful_categories = frozenset()
    category_options = tuple(
        MonitorCategoryOption(
            value=category.value,
            label=t.text(f"web.monitor.category_{category.value}"),
            selected=category in category_set,
            excluded=category in excluded_category_set,
        )
        for category in ProductCategory
        if category in useful_categories
    )
    gender_labels = {
        gender: t.text(f"web.monitor.gender_{gender.value}")
        for gender in MonitorGender
    }
    available_genders = frozenset(gender for view in option_views for gender in view.genders)
    useful_genders = available_genders | genders | excluded_gender_set
    if available_genders <= {MonitorGender.UNISEX} and not (genders or excluded_gender_set):
        useful_genders = frozenset()
    gender_options = tuple(
        MonitorGenderOption(
            value=gender.value,
            label=gender_labels[gender],
            selected=gender in genders,
            excluded=gender in excluded_gender_set,
        )
        for gender in MonitorGender
        if gender in useful_genders
    )

    sort_key = _monitor_sort_key(query.sort)
    # Apply the same filters to active and historical listings so a search or Source/vendor choice
    # never expands into an unrelated unbounded history section.
    filtered = sorted(
        (
            view
            for view in active_views
            if _passes_monitor_filters(
                view,
                query,
                vendor_keys=vendor_keys,
                source_keys=source_keys,
                genders=genders,
                **exclusions,
            )
        ),
        key=sort_key,
    )
    filtered_history = sorted(
        (
            view
            for view in history_views
            if _passes_monitor_filters(
                view,
                query,
                vendor_keys=vendor_keys,
                source_keys=source_keys,
                genders=genders,
                **exclusions,
            )
        ),
        key=sort_key,
    )
    pagination = Pagination(page=query.page, per_page=query.per_page, total=len(filtered))
    history_pagination = Pagination(
        page=query.history_page,
        per_page=query.per_page,
        total=len(filtered_history),
    )
    window = filtered[pagination.offset : pagination.offset + pagination.per_page]
    history = tuple(
        filtered_history[
            history_pagination.offset : history_pagination.offset
            + history_pagination.per_page
        ]
    )
    return MonitorPage(
        template_name=definition.panel_template,
        channel_id=channel_id,
        channel_name=channel_name,
        items=tuple(window),
        history=history,
        pagination=pagination,
        history_pagination=history_pagination,
        sort=query.sort,
        on_sale_only=query.on_sale_only,
        vendors=selected_vendors,
        sources=selected_sources,
        genders=selected_genders,
        gender_labels=tuple(gender_labels[gender] for gender in selected_genders),
        search=query.search,
        vendor_options=vendor_options,
        source_options=source_options,
        gender_options=gender_options,
        criteria=criteria,
        excluded_vendors=excluded_vendors,
        excluded_sources=excluded_sources,
        excluded_genders=excluded_genders,
        min_discount=query.min_discount or None,
        categories=selected_categories,
        excluded_categories=excluded_categories,
        category_options=category_options,
    )


# --------------------------------------------------------------------------------------------
# Tracker
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class TrackerItemView:
    id: int
    title: str
    open_url: str
    safe_url: str
    image_url: str | None
    source_label: str
    context: str
    ai_score: int | None
    ai_summary: str | None
    ai_rationale: str | None
    price: float | None
    status: str | None
    pricing_facts: tuple[str, ...]
    deadline: str | None
    deadline_label: str | None
    deadline_relative_label: str | None
    reminder_due_at: str | None
    is_active: bool
    is_watched: bool
    is_watchable: bool
    feedback_value: int | None
    reminder_failed: bool = False
    search_body: str = ""


class TrackerStatus(str, Enum):
    ALL = "all"
    WATCHED = "watched"
    ACTIVE = "active"
    ENDING = "ending"
    UPCOMING = "upcoming"
    HISTORY = "history"


class TrackerDeadline(str, Enum):
    ALL = "all"
    DAY = "day"
    WEEK = "week"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class TrackerQuery:
    ending_page: int = 1
    upcoming_page: int = 1
    history_page: int = 1
    per_page: int = DEFAULT_PER_PAGE
    search: str | None = None
    source: str | None = None
    category: str | None = None
    status: TrackerStatus = TrackerStatus.ALL
    deadline: TrackerDeadline = TrackerDeadline.ALL
    minimum_score: int | None = None
    maximum_price: float | None = None


@dataclass(frozen=True, slots=True)
class TrackerPage:
    template_name: str
    channel_id: int
    channel_name: str
    watched: tuple[TrackerItemView, ...]
    ending_soon: tuple[TrackerItemView, ...]
    upcoming: tuple[TrackerItemView, ...]
    history: tuple[TrackerItemView, ...]
    ending_pagination: Pagination
    upcoming_pagination: Pagination
    history_pagination: Pagination
    search: str | None
    source: str | None
    category: str | None
    status: TrackerStatus
    deadline: TrackerDeadline
    minimum_score: int | None
    maximum_price: float | None
    source_options: tuple[str, ...]
    category_options: tuple[str, ...]
    criteria: ChannelCriteriaView


def _deadline_relative_label(
    deadline: datetime | None,
    *,
    is_active: bool,
    now: datetime,
    t: Localizer,
) -> str | None:
    if deadline is None:
        return None
    seconds = (deadline - now).total_seconds()
    if not is_active or seconds <= 0:
        return t.text("web.tracker.closed")
    minutes = max(1, math.ceil(seconds / 60))
    if minutes < 60:
        return t.text("web.tracker.ends_in_minutes", count=minutes)
    hours = math.ceil(seconds / 3600)
    if hours < 24:
        return t.text("web.tracker.ends_in_hours", count=hours)
    return t.text("web.tracker.ends_in_days", count=math.ceil(seconds / 86400))


def _tracker_price(metadata: Mapping[str, object]) -> float | None:
    for key in ("estimated_cost", "current_bid", "price", "sold_price"):
        value = metadata.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        return float(value)
    return None


def _tracker_item(
    item: Row,
    t: Localizer,
    now: datetime,
    *,
    is_watched: bool,
    is_owner: bool,
    reminder_failed: bool = False,
) -> TrackerItemView:
    item_id = _req_int(item, "id")
    url = _req_str(item, "url")
    metadata = _metadata(item)
    adapter = adapter_for_source(_req_str(item, "source_type"))
    try:
        facts = adapter.facts(
            metadata, is_present=_opt_str(item, "inactive_at") is None, now=now
        )
    except ValueError:
        # Malformed lifecycle metadata (e.g. an unparseable deadline) drops the lot into history
        # and out of watch eligibility rather than crashing the page -- same lenient stance as the
        # existing watch-state decoration.
        facts = None
    display = adapter.display_facts(metadata, t)
    # Deadline/active/watchable come straight from the adapter's generic facts -- this builder
    # never parses a connector-specific field itself. A rare facts failure just yields no deadline.
    deadline = facts.deadline if facts is not None else None
    is_active = facts.active if facts is not None else False
    watchable = bool(
        is_owner and (is_watched or (facts is not None and facts.watchable))
    )
    return TrackerItemView(
        id=item_id,
        reminder_failed=is_owner and is_watched and reminder_failed,
        title=_req_str(item, "title"),
        open_url=_open_url(item_id, url),
        safe_url=_safe_external_href(url),
        image_url=_safe_image_url(metadata.get("image_url")),
        source_label=_source_label(item, t),
        context=_plain_display_text(display.context),
        ai_score=_opt_score(item, "ai_score"),
        ai_summary=_clean_text(item.get("ai_summary")),
        ai_rationale=_clean_text(item.get("ai_rationale")),
        price=_tracker_price(metadata),
        status=_clean_text(metadata.get("status")),
        pricing_facts=tuple(display.details),
        deadline=deadline.isoformat() if deadline is not None else None,
        deadline_label=_host_local_label(deadline.isoformat()) if deadline is not None else None,
        deadline_relative_label=_deadline_relative_label(
            deadline,
            is_active=is_active,
            now=now,
            t=t,
        ),
        reminder_due_at=(
            facts.reminder_due_at.isoformat()
            if facts is not None and facts.reminder_due_at is not None
            else None
        ),
        is_active=is_active,
        is_watched=is_watched,
        is_watchable=watchable,
        feedback_value=_feedback_value(item),
        search_body=_opt_str(item, "body") or "",
    )


def _passes_tracker_filters(
    view: TrackerItemView,
    query: TrackerQuery,
    now: datetime,
) -> bool:
    if not _matches_search(
        query.search,
        view.title,
        view.ai_summary,
        view.ai_rationale,
        view.context,
        view.status,
        view.source_label,
        view.search_body,
        *view.pricing_facts,
    ):
        return False
    if query.source and view.source_label.casefold() != query.source.strip().casefold():
        return False
    if query.category and view.context.casefold() != query.category.strip().casefold():
        return False
    if query.minimum_score is not None and (
        view.ai_score is None or view.ai_score < query.minimum_score
    ):
        return False
    if query.maximum_price is not None and (
        view.price is None or view.price > query.maximum_price
    ):
        return False

    deadline = datetime.fromisoformat(view.deadline) if view.deadline is not None else None
    if query.deadline is TrackerDeadline.DAY and (
        deadline is None or deadline > now + timedelta(days=1)
    ):
        return False
    if query.deadline is TrackerDeadline.WEEK and (
        deadline is None or deadline > now + timedelta(days=7)
    ):
        return False
    if query.deadline is TrackerDeadline.NONE and deadline is not None:
        return False

    if query.status is TrackerStatus.WATCHED:
        return view.is_watched
    if query.status is TrackerStatus.ACTIVE:
        return view.is_active
    if query.status is TrackerStatus.ENDING:
        return bool(
            view.is_active
            and deadline is not None
            and deadline <= now + ENDING_SOON_WINDOW
        )
    if query.status is TrackerStatus.UPCOMING:
        return bool(
            view.is_active
            and (deadline is None or deadline > now + ENDING_SOON_WINDOW)
        )
    if query.status is TrackerStatus.HISTORY:
        return not view.is_active
    return True


def _build_tracker_page(
    conn: sqlite3.Connection,
    items: list[Row],
    definition: ChannelDefinition,
    channel_id: int,
    channel_name: str,
    t: Localizer,
    now: datetime,
    query: TrackerQuery,
    *,
    is_owner: bool,
    criteria: ChannelCriteriaView,
) -> TrackerPage:
    watch_states = (
        get_tracker_watch_states(conn, [_req_int(item, "id") for item in items])
        if is_owner
        else {}
    )
    views = [
        _tracker_item(
            item,
            t,
            now,
            is_watched=_req_int(item, "id") in watch_states,
            is_owner=is_owner,
            reminder_failed=watch_states.get(_req_int(item, "id"), False),
        )
        for item in items
    ]

    ending_threshold = now + ENDING_SOON_WINDOW
    watched: list[TrackerItemView] = []
    ending_soon: list[TrackerItemView] = []
    upcoming: list[TrackerItemView] = []
    history: list[TrackerItemView] = []
    for view in (
        candidate for candidate in views if _passes_tracker_filters(candidate, query, now)
    ):
        if not view.is_active:
            history.append(view)
        elif view.is_watched:
            watched.append(view)
        elif view.deadline is not None and datetime.fromisoformat(view.deadline) <= ending_threshold:
            ending_soon.append(view)
        else:
            upcoming.append(view)

    sorted_ending = _sort_tracker(ending_soon)
    sorted_upcoming = _sort_tracker(upcoming)
    sorted_history = _sort_tracker(history)
    ending_pagination = Pagination(
        page=query.ending_page,
        per_page=query.per_page,
        total=len(sorted_ending),
    )
    upcoming_pagination = Pagination(
        page=query.upcoming_page,
        per_page=query.per_page,
        total=len(sorted_upcoming),
    )
    history_pagination = Pagination(
        page=query.history_page,
        per_page=query.per_page,
        total=len(sorted_history),
    )
    return TrackerPage(
        template_name=definition.panel_template,
        channel_id=channel_id,
        channel_name=channel_name,
        watched=tuple(_sort_tracker(watched)),
        ending_soon=tuple(
            sorted_ending[
                ending_pagination.offset : ending_pagination.offset
                + ending_pagination.per_page
            ]
        ),
        upcoming=tuple(
            sorted_upcoming[
                upcoming_pagination.offset : upcoming_pagination.offset
                + upcoming_pagination.per_page
            ]
        ),
        history=tuple(
            sorted_history[
                history_pagination.offset : history_pagination.offset
                + history_pagination.per_page
            ]
        ),
        ending_pagination=ending_pagination,
        upcoming_pagination=upcoming_pagination,
        history_pagination=history_pagination,
        search=query.search,
        source=query.source,
        category=query.category,
        status=query.status,
        deadline=query.deadline,
        minimum_score=query.minimum_score,
        maximum_price=query.maximum_price,
        source_options=tuple(
            sorted({view.source_label for view in views}, key=str.casefold)
        ),
        category_options=tuple(
            sorted({view.context for view in views if view.context}, key=str.casefold)
        ),
        criteria=criteria,
    )


def _sort_tracker(views: list[TrackerItemView]) -> list[TrackerItemView]:
    """Soonest deadline first (undated last), id tie-break -- deterministic within a section."""
    far_future = "9999-12-31T23:59:59+00:00"
    return sorted(views, key=lambda v: (v.deadline or far_future, v.id))


def build_tracker_item_view(
    conn: sqlite3.Connection,
    item: Row,
    *,
    t: Localizer,
    now: datetime,
    is_owner: bool,
) -> TrackerItemView:
    """Build one Tracker row for an HTMX fragment without depending on its current section/page."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    item_id = _req_int(item, "id")
    watch_states = get_tracker_watch_states(conn, [item_id]) if is_owner else {}
    return _tracker_item(
        item,
        t,
        now,
        is_watched=item_id in watch_states,
        is_owner=is_owner,
        reminder_failed=watch_states.get(item_id, False),
    )


# --------------------------------------------------------------------------------------------
# Short lists: the home page shows a few rows per Channel, chosen in SQL, without building the
# whole Channel page. These give those rows the same views the channel pages use.
# --------------------------------------------------------------------------------------------
def build_monitor_item_views(
    conn: sqlite3.Connection, items: list[Row], *, t: Localizer
) -> tuple[MonitorItemView, ...]:
    """Views for an already-chosen list of Monitor rows, in the given order, each with its
    latest change marker."""
    events = latest_actionable_events_for_items(conn, [_req_int(item, "id") for item in items])
    return tuple(_monitor_item(item, t, events.get(_req_int(item, "id"))) for item in items)


def build_tracker_item_views(
    conn: sqlite3.Connection,
    items: list[Row],
    *,
    t: Localizer,
    now: datetime,
    is_owner: bool,
) -> tuple[TrackerItemView, ...]:
    """Views for an already-chosen list of Tracker rows, open or closed, in the given order,
    with the Owner's watch state."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    watch_states = (
        get_tracker_watch_states(conn, [_req_int(item, "id") for item in items]) if is_owner else {}
    )
    return tuple(
        _tracker_item(
            item,
            t,
            now,
            is_watched=_req_int(item, "id") in watch_states,
            is_owner=is_owner,
            reminder_failed=watch_states.get(_req_int(item, "id"), False),
        )
        for item in items
    )


def build_open_tracker_views(
    conn: sqlite3.Connection,
    items: list[Row],
    *,
    t: Localizer,
    now: datetime,
    is_owner: bool,
    limit: int,
) -> tuple[tuple[TrackerItemView, ...], int]:
    """The first `limit` lots among `items` that are still open, soonest deadline first as on
    the channel page, with the Owner's watch state, and how many are open in all.

    Whether a lot is open is the adapter's call (its deadline and status fields belong to the
    connector), so only the adapter's cheap lifecycle facts run over every candidate; the full
    views -- display facts, labels, watch state -- are built for the lots shown."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    latest = datetime.max.replace(tzinfo=timezone.utc)
    open_lots: list[tuple[datetime, int, Row]] = []
    for item in items:
        adapter = adapter_for_source(_req_str(item, "source_type"))
        try:
            facts = adapter.facts(
                _metadata(item), is_present=_opt_str(item, "inactive_at") is None, now=now
            )
        except ValueError:
            # Malformed lifecycle metadata counts as closed, as it does on the channel page.
            continue
        if facts.active:
            open_lots.append((facts.deadline or latest, _req_int(item, "id"), item))
    open_lots.sort(key=lambda lot: (lot[0], lot[1]))
    shown = [item for _, _, item in open_lots[:limit]]
    watch_states = (
        get_tracker_watch_states(conn, [_req_int(item, "id") for item in shown])
        if is_owner
        else {}
    )
    views = tuple(
        _tracker_item(
            item,
            t,
            now,
            is_watched=_req_int(item, "id") in watch_states,
            is_owner=is_owner,
            reminder_failed=watch_states.get(_req_int(item, "id"), False),
        )
        for item in shown
    )
    return views, len(open_lots)


# --------------------------------------------------------------------------------------------
# Watch List
#
# The Watch List is an owner-only, cross-Channel surface over the generic tracker_watches rows.
# Every deadline/active/closed fact already comes from the adapter (via list_tracker_watches),
# and context/pricing come from display_facts, so this builder -- unlike the current
# public.py _decorate_watchlist_item -- needs no connector-specific closing-time parsing.
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class WatchlistItemView:
    id: int
    title: str
    open_url: str
    safe_url: str
    image_url: str | None
    context: str
    pricing_facts: tuple[str, ...]
    deadline: str | None
    deadline_label: str | None
    deadline_relative_label: str | None
    watched_at_label: str
    reminder_due_label: str | None
    reminder_sent_label: str | None
    reminder_status: str
    reminder_error: str | None
    is_active: bool
    is_closed: bool
    is_watched: bool
    is_watchable: bool
    reminder_due_at: str | None = None
    reminder_sent_at: str | None = None


@dataclass(frozen=True, slots=True)
class WatchlistPage:
    items: tuple[WatchlistItemView, ...]
    query: "WatchlistQuery"
    pagination: Pagination
    active_count: int
    closed_count: int
    total_count: int
    # Every watch whose reminder failed, whatever the filters, so the page can list them first.
    failed_items: tuple[WatchlistItemView, ...] = ()


@dataclass(frozen=True, slots=True)
class WatchlistQuery:
    search: str = ""
    status: str = "active"
    reminder: str = "all"
    page: int = 1
    per_page: int = 24

    def __post_init__(self) -> None:
        if self.status not in {"active", "closed", "all"}:
            raise ValueError(f"unknown Watch List status: {self.status}")
        if self.reminder not in {
            "all",
            "scheduled",
            "due",
            "sent",
            "error",
            "inactive",
        }:
            raise ValueError(f"unknown Watch List reminder state: {self.reminder}")
        Pagination(page=self.page, per_page=self.per_page, total=0)


def _watchlist_item(row: Row, t: Localizer, now: datetime) -> WatchlistItemView:
    item_id = _req_int(row, "item_id")
    url = _req_str(row, "url")
    metadata = _metadata(row)
    display = adapter_for_source(_req_str(row, "source_type")).display_facts(metadata, t)
    deadline = _opt_str(row, "deadline")
    deadline_dt = datetime.fromisoformat(deadline) if deadline is not None else None
    is_active = _req_bool(row, "is_active")
    reminder_due_at = _opt_str(row, "reminder_due_at")
    reminder_sent_at = _opt_str(row, "reminder_sent_at")
    reminder_key = _opt_str(row, "reminder_key")
    sent_for_key = _opt_str(row, "reminder_sent_for_closing_at")
    reminder_error = _clean_text(row.get("last_error"))
    if reminder_error:
        reminder_status = "error"
    elif reminder_key is not None and sent_for_key == reminder_key and reminder_sent_at:
        reminder_status = "sent"
    elif is_active and reminder_due_at:
        reminder_status = (
            "due"
            if datetime.fromisoformat(reminder_due_at) <= now
            else "scheduled"
        )
    else:
        reminder_status = "inactive"
    return WatchlistItemView(
        id=item_id,
        title=_req_str(row, "title"),
        open_url=_open_url(item_id, url),
        safe_url=_safe_external_href(url),
        image_url=_safe_image_url(metadata.get("image_url")),
        context=_plain_display_text(display.context),
        pricing_facts=tuple(display.details),
        deadline=deadline,
        deadline_label=_host_local_label(deadline) if deadline is not None else None,
        deadline_relative_label=_deadline_relative_label(
            deadline_dt,
            is_active=is_active,
            now=now,
            t=t,
        ),
        watched_at_label=_host_local_label(_req_str(row, "watched_at")),
        reminder_due_label=(
            _host_local_label(reminder_due_at) if reminder_due_at else None
        ),
        reminder_sent_label=(
            _host_local_label(reminder_sent_at) if reminder_sent_at else None
        ),
        reminder_status=reminder_status,
        reminder_error=reminder_error,
        reminder_due_at=reminder_due_at,
        reminder_sent_at=reminder_sent_at,
        is_active=is_active,
        is_closed=_req_bool(row, "is_closed"),
        # Every row is an existing watch on an owner-only page, so removal is always offered even
        # once a lot has closed.
        is_watched=True,
        is_watchable=True,
    )


def build_watchlist_page(
    conn: sqlite3.Connection,
    *,
    t: Localizer,
    now: datetime,
    query: WatchlistQuery | None = None,
) -> WatchlistPage:
    """Typed model for the owner-only Watch List, in list_tracker_watches' order (active first,
    then by deadline). `now` must be timezone-aware."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    selected_query = query or WatchlistQuery()
    all_items = [_watchlist_item(row, t, now) for row in list_tracker_watches(conn, now)]
    active_count = sum(item.is_active and not item.is_closed for item in all_items)
    closed_count = len(all_items) - active_count
    search = fold(selected_query.search.strip())
    filtered = [
        item
        for item in all_items
        if (
            selected_query.status == "all"
            or (
                selected_query.status == "active"
                and item.is_active
                and not item.is_closed
            )
            or (
                selected_query.status == "closed"
                and (not item.is_active or item.is_closed)
            )
        )
        and (
            selected_query.reminder == "all"
            or item.reminder_status == selected_query.reminder
        )
        and (
            not search
            or search in fold(item.title)
            or search in fold(item.context)
        )
    ]
    # Stopping the only watch on the last page must not leave an empty view of a page that no
    # longer exists; show the new last page instead.
    last_page = max(1, math.ceil(len(filtered) / selected_query.per_page))
    pagination = Pagination(
        page=min(selected_query.page, last_page),
        per_page=selected_query.per_page,
        total=len(filtered),
    )
    start = pagination.offset
    return WatchlistPage(
        items=tuple(filtered[start : start + pagination.per_page]),
        query=selected_query,
        pagination=pagination,
        active_count=active_count,
        closed_count=closed_count,
        total_count=len(all_items),
        failed_items=tuple(item for item in all_items if item.reminder_status == "error"),
    )


# --------------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------------
ChannelPage = EditorialPage | MonitorPage | TrackerPage


def build_channel_page(
    conn: sqlite3.Connection,
    channel: Row,
    *,
    t: Localizer,
    now: datetime,
    is_owner: bool = False,
    csrf_token: str | None = None,
    show_read: bool = False,
    show_below_score: bool = False,
    editorial_query: EditorialQuery | None = None,
    monitor_query: MonitorQuery | None = None,
    tracker_query: TrackerQuery | None = None,
) -> ChannelPage:
    """Resolve a Channel's definition and build its typed page model.

    `now` must be timezone-aware (the Tracker adapter requires it). `show_read` applies only to
    Editorial; `monitor_query` and `tracker_query` apply only to their matching workflows and
    default to their respective query objects. The return type is discriminated by the concrete
    dataclass and its `template_name`, so callers dispatch without reading `channel["kind"]`.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    definition = get_definition(require_channel_kind(_req_str(channel, "kind")))
    channel_id = _req_int(channel, "id")
    channel_name = _req_str(channel, "name")
    minimum_score = _req_int(channel, "minimum_score")

    selected_editorial_query = editorial_query if editorial_query is not None else EditorialQuery()
    window_days = None
    publication_bounds = {}
    if definition.kind is ChannelKind.EDITORIAL and not (selected_editorial_query.search or "").strip():
        window_days = load_featured_window_days(conn)
        published_from, published_to = featured_utc_bounds(now, window_days)
        publication_bounds = {"published_from": published_from, "published_to": published_to}
    all_items: list[Row] = list_by_channel(conn, channel_id, **publication_bounds)
    matched_items: list[Row] = [
        item for item in all_items if _reaches_score(item, minimum_score)
    ]
    criteria = ChannelCriteriaView(
        minimum_score=minimum_score,
        total_count=len(all_items),
        matched_count=len(matched_items),
        hidden_count=len(all_items) - len(matched_items),
        unranked_count=sum(
            1 for item in all_items if _raw_number(item, "ai_score") is None
        ),
        showing_below_threshold=show_below_score,
    )
    items = all_items if show_below_score else matched_items

    if definition.kind is ChannelKind.EDITORIAL:
        return _build_editorial_page(
            conn,
            items,
            definition,
            channel_id,
            channel_name,
            _req_int(channel, "highlight_count"),
            t,
            now,
            is_owner=is_owner,
            csrf_token=csrf_token,
            show_read=show_read,
            query=selected_editorial_query,
            criteria=criteria,
            window_days=window_days,
        )
    if definition.kind is ChannelKind.MONITOR:
        return _build_monitor_page(
            conn,
            items,
            definition,
            channel_id,
            channel_name,
            t,
            monitor_query if monitor_query is not None else MonitorQuery(),
            criteria,
        )
    if definition.kind is ChannelKind.TRACKER:
        return _build_tracker_page(
            conn,
            items,
            definition,
            channel_id,
            channel_name,
            t,
            now,
            tracker_query if tracker_query is not None else TrackerQuery(),
            is_owner=is_owner,
            criteria=criteria,
        )
    raise ValueError(f"unsupported Channel kind: {definition.kind!r}")
