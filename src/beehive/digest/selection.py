"""Which ready events go into one Channel's section of a digest. A pure function of the events,
the Channel, its Sources and the clock, so the whole delivery policy is testable without a
database.

1. Expired: an event older than its kind's max age (ChannelDefinition.event_max_age) is closed
   unsent. Editorial news ages from its publication time when the feed gives one, because an old
   article seen for the first time today is still old news. Listing changes age from when they
   were observed, because a product's listing date says nothing about a new price. The max age is
   never shorter than the group's own send period plus a day, so a weekly group still receives
   the whole week. Time an event spent waiting for ranking does not count, up to
   MAX_RANKING_WAIT. A tracked lot expires when it closes.
2. Held: in a snapshot Channel, events from a Source whose data is stale
   (source_health.is_stale) stay open but are left out, because the prices and stock behind them
   are out of date. They go out once the Source recovers, or expire.
3. Awaiting ranking: when the Channel has a minimum_score, a ready event whose Item lost its
   score (the listing changed and is being ranked again) is held for a later email, because
   nothing says yet whether it passes. If ranking stays down, it expires like any other event
   once MAX_RANKING_WAIT is used up.
4. Current cutoff: an already-ready event below the Channel's current minimum_score stays open
   but is not delivered or counted as "more". This does not re-rank items or reopen closed events.
   Monitor events must also pass the Email Group's MonitorEmailPolicy, when it has one: a
   minimum merchant-reference discount, where missing or invalid prices fail. Policies are typed
   per Channel kind, so a policy never reaches events of another kind.
5. One entry per Item: a listing that is new and has dropped in price since is shown once, as the
   price drop, and its other events are delivered along with that entry.
6. Duplicates: an editorial headline already delivered, or already picked for this email, is
   closed unsent.
7. Ranked by AI score, newest first on ties. The first highlight_count are delivered; the rest
   stay open for a later email (until they expire) and are reported as "N more"."""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from beehive.channels.definitions import get_definition, require_channel_kind
from beehive.channels.tracker import adapter_for_source
from beehive.domain.channels import ChannelKind, EmailEventType, PersistenceMode
from beehive.source_health import is_stale

Fingerprint = tuple[str, str]

# Slack on top of the group's send period: a send that runs a little late, or fails once and is
# retried the next day, must not lose events that were waiting for it.
DELIVERY_SLACK = timedelta(days=1)

# How much waiting for ranking may extend an event's life. Enough that an AI outage of a few days
# does not close events nobody has seen; bounded, so a Channel whose AI never comes back does not
# hold them for ever, and does not mail weeks-old changes when it does.
MAX_RANKING_WAIT = timedelta(days=7)

# Which of one Item's events becomes its entry in the email.
_ENTRY_PRIORITY = (
    EmailEventType.PRICE_DROP.value,
    EmailEventType.BACK_IN_STOCK.value,
    EmailEventType.DISCOVERED.value,
)


@dataclass(frozen=True)
class ChannelSelection:
    delivered: list[dict]
    remaining_count: int
    expired_ids: list[int]
    duplicate_ids: list[int]
    held_count: int
    fingerprints: frozenset[Fingerprint]
    below_cutoff_count: int = 0
    below_discount_count: int = 0
    unscored_count: int = 0
    # Further events of the Items in `delivered`, told by the same entries.
    merged_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class MonitorEmailPolicy:
    """Email rules an Email Group applies only to its Monitor Channels."""

    minimum_discount_percent: int


def _meets_minimum_discount(event: dict, minimum: int) -> bool:
    metadata = event.get("item_raw_metadata")
    if not isinstance(metadata, dict):
        return False
    price = metadata.get("price")
    reference = metadata.get("compare_at_price")
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           for value in (price, reference)):
        return False
    price, reference = Decimal(str(price)), Decimal(str(reference))
    if not price.is_finite() or not reference.is_finite() or price < 0 or reference <= 0:
        return False
    # Compare unrounded prices, so 29.9% never qualifies for a 30% threshold.
    return price * 100 <= reference * (100 - minimum)


def _fingerprint_part(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(unicodedata.normalize("NFKC", value).split()).casefold()
    return normalized or None


def news_fingerprint(title: object, metadata: object) -> Fingerprint | None:
    """(publisher, headline), normalized, for spotting the same story republished."""
    if not isinstance(metadata, dict):
        return None
    publisher = _fingerprint_part(metadata.get("source_name"))
    normalized_title = _fingerprint_part(title)
    if publisher is None or normalized_title is None:
        return None
    return publisher, normalized_title


def _editorial_fingerprint(event: dict) -> Fingerprint | None:
    if event.get("channel_kind") != "editorial" or event.get("event_type") != "discovered":
        return None
    return news_fingerprint(event.get("item_title"), event.get("item_raw_metadata"))


def _as_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def event_age_anchor(event: dict, persistence_mode: PersistenceMode) -> datetime:
    observed = _as_utc(event["observed_at"])
    if persistence_mode is PersistenceMode.APPEND and event.get("event_type") == "discovered":
        created = event.get("item_created_at")
        if created:
            try:
                return min(observed, _as_utc(created))
            except ValueError:
                return observed
    return observed


def _ranking_wait(event: dict, *, awaiting: bool, now: datetime) -> timedelta:
    """How much of an event's age is ranking's doing rather than the news getting old."""
    observed = _as_utc(event["observed_at"])
    ready_at = event.get("ready_at")
    until = now if awaiting else _as_utc(ready_at) if ready_at else observed
    return min(max(until - observed, timedelta()), MAX_RANKING_WAIT)


def _lot_has_closed(event: dict, now: datetime) -> bool:
    """Whether a tracked lot is known to be over: its deadline has passed, or it was sold or
    withdrawn. The next fetch retires such a lot, but an email can come first. A lot without a
    usable deadline is given the benefit of the doubt."""
    try:
        facts = adapter_for_source(event.get("source_type")).facts(
            event.get("item_raw_metadata") or {}, is_present=True, now=now)
    except (KeyError, ValueError):
        return False
    return facts.deadline is not None and not facts.active


def _one_entry_per_item(events: list[dict]) -> list[list[dict]]:
    """The events grouped by Item, each group led by the event that becomes its entry."""
    by_item: dict[int, list[dict]] = {}
    for event in events:
        by_item.setdefault(event["item_id"], []).append(event)
    return [
        sorted(group, key=lambda event: _ENTRY_PRIORITY.index(event["event_type"]))
        for group in by_item.values()
    ]


def select_channel_events(
    events: list[dict],
    channel: dict,
    sources_by_id: dict[int, dict],
    *,
    now: datetime,
    seen_fingerprints: frozenset[Fingerprint],
    delivery_period: timedelta,
    monitor_policy: MonitorEmailPolicy | None = None,
) -> ChannelSelection:
    """Apply the policy above to one Channel's ready events. seen_fingerprints holds editorial
    headlines already delivered or already picked earlier in this email; the headlines picked here
    are returned in `fingerprints` for the caller to carry into the next Channel. delivery_period
    is the Email Group's longest wait between two emails (scheduling.email_group_send_period)."""
    kind = require_channel_kind(channel["kind"])
    definition = get_definition(kind)
    snapshot = definition.persistence_mode is PersistenceMode.MUTABLE_SNAPSHOT
    stale_source_ids = {
        source_id
        for source_id, source in sources_by_id.items()
        if snapshot and is_stale(source, channel, now)
    }

    expired_ids: list[int] = []
    eligible: list[dict] = []
    held_count = 0
    below_cutoff_count = 0
    below_discount_count = 0
    unscored_count = 0
    minimum_score = channel.get("minimum_score", 0) or 0
    minimum_max_age = delivery_period + DELIVERY_SLACK
    for event in events:
        awaiting_ranking = minimum_score > 0 and event.get("item_ai_score") is None
        max_age = definition.event_max_age.get(EmailEventType(event["event_type"]))
        if max_age is not None:
            max_age = max(max_age, minimum_max_age)
            age = now - event_age_anchor(event, definition.persistence_mode)
            age -= _ranking_wait(event, awaiting=awaiting_ranking, now=now)
        if max_age is not None and age > max_age:
            expired_ids.append(event["id"])
        elif kind is ChannelKind.TRACKER and _lot_has_closed(event, now):
            expired_ids.append(event["id"])
        elif event.get("source_id") in stale_source_ids:
            held_count += 1
        elif awaiting_ranking:
            unscored_count += 1
        elif minimum_score > 0 and event["item_ai_score"] < minimum_score:
            below_cutoff_count += 1
        elif (
            monitor_policy is not None
            and kind is ChannelKind.MONITOR
            and not _meets_minimum_discount(event, monitor_policy.minimum_discount_percent)
        ):
            below_discount_count += 1
        else:
            eligible.append(event)

    entries = _one_entry_per_item(eligible)
    entries.sort(
        key=lambda entry: (
            -(entry[0].get("item_ai_score") or 0),
            -_as_utc(entry[0]["observed_at"]).timestamp(),
            -entry[0]["id"],
        )
    )
    delivered: list[dict] = []
    merged_ids: list[int] = []
    duplicate_ids: list[int] = []
    picked: set[Fingerprint] = set()
    remaining_count = 0
    for event, *merged in entries:
        fingerprint = _editorial_fingerprint(event)
        if fingerprint is not None and (fingerprint in seen_fingerprints or fingerprint in picked):
            duplicate_ids.append(event["id"])
        elif len(delivered) >= channel["highlight_count"]:
            remaining_count += 1
        else:
            delivered.append(event)
            merged_ids.extend(other["id"] for other in merged)
            if fingerprint is not None:
                picked.add(fingerprint)

    return ChannelSelection(
        delivered=delivered,
        remaining_count=remaining_count,
        expired_ids=expired_ids,
        duplicate_ids=duplicate_ids,
        held_count=held_count,
        fingerprints=frozenset(picked),
        below_cutoff_count=below_cutoff_count,
        below_discount_count=below_discount_count,
        unscored_count=unscored_count,
        merged_ids=tuple(merged_ids),
    )
