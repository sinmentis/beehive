"""Ties connector -> persistence -> AI ranking -> actionable events together for one Channel, with
the per-Source/per-Channel failure isolation described in ADR-0002: a Source fetch failure is
recorded (not raised) and the cycle continues with the other Sources; an AI/LLM outage
alerts immediately and aborts only this Channel's ranking step, while an Item the model cannot
handle is isolated so the rest of the Channel still gets scored. Ranking always re-queries
for EVERY currently-unscored item in the Channel (not just this cycle's fresh fetches), so
an item stranded unscored by a past LLM failure gets retried automatically on the next
cycle instead of staying stuck forever -- up to db.items.MAX_RANKING_FAILURES isolated failures.

Persistence and event staging are owned by a ChannelCollection resolved from the Channel's kind:
after a successful fetch it inserts (editorial APPEND) or reconciles a snapshot (monitor/tracker
MUTABLE_SNAPSHOT) and stages DISCOVERED / PRICE_DROP / BACK_IN_STOCK events the definition permits.
The collector never branches on the raw kind string -- it reads the definition's RankingMode to
build ItemCandidates (editorial: community-engagement score/num_comments plus past votes, via
rank_channel) or ProductCandidates (monitor/tracker: price/discount/vendor, no votes, via
rank_monitor_channel), both sharing this same chunking/retry loop. As each item is scored the
collection settles its staged events (ready for Email Group delivery at/above the Channel's
minimum_score, suppressed below it). After ranking, a best-comment step fetches and judges a top
comment for this cycle's top 3 ranked items, but only for editorial Channels (connectors that don't
support fetch_comments are skipped too; a product listing has no discussion thread) -- unlike the
ranking failure path, any failure here is caught and printed, never alerted, since a missing
best-comment enrichment is cosmetic, not a break in the core pipeline."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from beehive.ai.comment_summarizer import CommentCandidate, summarize_comments
from beehive.ai.model_selection import DEFAULT_MODEL
from beehive.ai.ranker import rank_channel, rank_monitor_channel
from beehive.ai.response_parser import RankedItem
from beehive.channels.collection import ChannelCollection
from beehive.channels.source_policy import assert_source_allowed
from beehive.collector.ranking_candidates import (
    RANKING_ATTEMPTS,
    RANKING_CHUNK_SIZE,
    build_ranking_candidates,
    control_candidate,
    load_ranking_votes,
)
from beehive.connectors.base import CommentFetchTarget
from beehive.connectors.registry import get as get_connector
from beehive.db import app_state
from beehive.db.connection import write_transaction
from beehive.db.items import (
    MAX_RANKING_FAILURES,
    list_unranked_by_channel,
    record_ranking_failure,
    update_ai_ranking_by_id,
    update_best_comment,
)
from beehive.db.sources import list_by_channel as list_sources
from beehive.db.sources import record_fetch_error, record_fetch_success
from beehive.domain.channels import RankingMode
from beehive.localization import Localizer
from beehive.notify import Notifier, format_llm_failure
from beehive.scheduling import ChannelFetchSchedule, source_is_due
from beehive.source_health import classify_fetch_error, retry_backoff
from beehive.source_labels import source_display_name

_COMMENT_FETCH_COUNT = 3
# A Channel whose ranking keeps failing (an expired token, an outage) fails again on every cycle,
# every 15 minutes. One alert per Channel in this window says so without flooding the inbox.
_FAILURE_ALERT_INTERVAL = timedelta(hours=6)
_COMMENT_FETCH_DELAY_SECONDS = 2
# One LLM call must individually reason through every candidate's selected-language summary/
# rationale, so its generation time scales with batch size (measured: ~40s for 5 items, ~96s
# for 15 -- a 50-item batch reliably exceeded even a 280s timeout). Ranking the backlog in
# fixed-size chunks keeps each call comfortably inside the LLM client's 120s timeout no matter how
# large a channel's unscored backlog grows (e.g. from a freshly-added source dumping many
# items at once), and each chunk's results are persisted immediately so a later chunk's
# failure never discards work already done.
_RANKING_CHUNK_SIZE = RANKING_CHUNK_SIZE
# A chunk can fail its strict id-matching validation (response_parser.py: "the model lost
# track of the set") as a one-off sampling flake rather than a persistent error. One retry
# gives the model a second independent attempt, which matters more now that fixed-size
# chunking means a retry (next cycle) would otherwise regroup the exact same items together
# again -- without loosening the strict validation itself.
_CHUNK_ATTEMPTS = RANKING_ATTEMPTS
# A first fetch can leave thousands of unscored items, more than the jobs worker's one-hour limit
# on a fetch can rank. The rest of the backlog waits, still unscored, for the next cycle.
_RANKING_TIME_BUDGET_SECONDS = 20 * 60


def _failure_alert_key(channel_id: int) -> str:
    return f"failure_alert_at:{channel_id}"


def _item_failure_alert_key(channel_id: int) -> str:
    # Its own window, so an alert about one odd item never delays the alert about an outage.
    return f"item_failure_alert_at:{channel_id}"


def _failure_alert_due(conn: sqlite3.Connection, key: str, now: datetime) -> bool:
    last = app_state.get(conn, key)
    if last is None:
        return True
    try:
        return now - datetime.fromisoformat(last) >= _FAILURE_ALERT_INTERVAL
    except ValueError:
        return True


def _alert_ranking_failure(
    conn: sqlite3.Connection,
    channel: dict,
    notifier: Notifier,
    *,
    key: str,
    error: str,
    recipient: str | None,
    localizer: Localizer,
    now: datetime,
) -> None:
    if _failure_alert_due(conn, key, now):
        subject, body = format_llm_failure(localizer, channel["name"], error)
        notifier.send(subject, body, to_addr=recipient)
        app_state.set(conn, key, now.isoformat())
    else:
        print(
            f'[fetch] AI ranking failed again for Channel "{channel["name"]}"; an alert '
            f"already went out in the last {_FAILURE_ALERT_INTERVAL.total_seconds() / 3600:g} "
            f"hours: {error}",
            flush=True,
        )


async def _rank_backlog(
    conn: sqlite3.Connection,
    collection: ChannelCollection,
    unscored: list[dict],
    notifier: Notifier,
    *,
    editorial: bool,
    model: str,
    recipient: str | None,
    localizer: Localizer,
    now: datetime,
) -> list[RankedItem]:
    """Score the Channel's backlog in chunks and return what was scored.

    A failed group is followed by one call for a harmless control item, which tells the two causes
    of a failure apart. If the control fails too the model is not answering: ranking stops there
    with one alert, so an outage costs three calls however long the backlog is, and no Item is
    blamed for it. If the control is ranked, something in the group is the problem: its Items are
    ranked one at a time, and one that fails on its own gets a ranking failure recorded. Items with
    such a failure are later ranked alone, after everything else, so they never sink a chunk again.
    """
    channel = collection.channel
    votes = load_ranking_votes(conn, channel["id"], editorial=editorial)

    async def rank(candidates: list) -> list[RankedItem]:
        if editorial:
            return await rank_channel(
                profile=channel["profile"],
                votes=votes,
                candidates=candidates,
                language=localizer.language,
                model=model,
            )
        return await rank_monitor_channel(
            profile=channel["profile"],
            candidates=candidates,
            language=localizer.language,
            model=model,
        )

    # (Items, attempts) still to rank. A chunk gets a second attempt; a single Item split out of a
    # failed chunk, or known to have failed before, gets one per cycle.
    fresh = [item for item in unscored if not item["ranking_failures"]]
    groups = deque(
        (fresh[start : start + _RANKING_CHUNK_SIZE], _CHUNK_ATTEMPTS)
        for start in range(0, len(fresh), _RANKING_CHUNK_SIZE)
    )
    groups.extend(([item], 1) for item in unscored if item["ranking_failures"])

    ranked: list[RankedItem] = []
    newly_failed: list[tuple[dict, Exception]] = []
    outage: Exception | None = None
    deadline = time.monotonic() + _RANKING_TIME_BUDGET_SECONDS
    while groups:
        if time.monotonic() >= deadline:
            print(
                f'[fetch] AI ranking for Channel "{channel["name"]}" used its '
                f"{_RANKING_TIME_BUDGET_SECONDS // 60} minutes for this cycle; "
                f"{sum(len(items) for items, _ in groups)} item(s) wait for the next one",
                flush=True,
            )
            break
        items, attempts = groups.popleft()
        candidates = build_ranking_candidates(items, editorial=editorial)
        group_ranked: list[RankedItem] | None = None
        error: Exception | None = None
        for _attempt in range(attempts):
            try:
                group_ranked = await rank(candidates)
                break
            except Exception as exc:
                error = exc
        if group_ranked is not None:
            for ranked_item in group_ranked:
                item_id = int(ranked_item.item_key)
                # One transaction: an Item scored without its events being settled would never be
                # ranked again, so those events would never be emailed.
                with write_transaction(conn):
                    update_ai_ranking_by_id(
                        conn,
                        item_id,
                        score=ranked_item.score,
                        summary=ranked_item.summary,
                        rationale=ranked_item.rationale,
                    )
                    # Now that this Item has a score, resolve its pending actionable events: keep
                    # them for Email Group delivery at/above the Channel's minimum_score, drop them
                    # below it. A no-op for an Item that staged nothing this cycle (an editorial
                    # backlog row, an unchanged listing), so ranking such an Item just scores it.
                    collection.settle_item_events(
                        conn, item_id, ranked_item.score, now_iso=now.isoformat()
                    )
            ranked.extend(group_ranked)
            continue

        assert error is not None
        try:
            await rank([control_candidate(editorial=editorial)])
        except Exception:
            outage = error
            break
        if len(items) > 1:
            groups.extendleft(([item], 1) for item in reversed(items))
            continue
        item = items[0]
        failures = record_ranking_failure(conn, item["id"])
        print(
            f"[fetch] AI ranking failed for item {item['id']} alone "
            f"({failures} of {MAX_RANKING_FAILURES} before it is left unscored): {error}",
            flush=True,
        )
        if not item["ranking_failures"]:
            newly_failed.append((item, error))

    alert = {"recipient": recipient, "localizer": localizer, "now": now}
    if newly_failed:
        item, error = newly_failed[0]
        _alert_ranking_failure(
            conn, channel, notifier, key=_item_failure_alert_key(channel["id"]),
            error=localizer.text(
                "web.workspace.ranking_items_failed", count=len(newly_failed),
                title=item["title"], error=str(error),
            ),
            **alert,
        )
    if outage is not None:
        _alert_ranking_failure(
            conn, channel, notifier, key=_failure_alert_key(channel["id"]),
            error=str(outage), **alert,
        )
    return ranked


def _record_source_failure(
    conn: sqlite3.Connection,
    source: dict,
    exc: Exception,
    now_iso: str,
    *,
    scheduled: bool,
    localizer: Localizer,
) -> None:
    """Persist a failed attempt with its classified kind, and say so in the journal: a failing
    Source used to leave no log line at all, only a database column."""
    kind = classify_fetch_error(exc)
    record_fetch_error(
        conn, source["id"], str(exc), now_iso, scheduled=scheduled, error_kind=kind)
    label = source_display_name(source, localizer)
    if scheduled:
        streak = int(source.get("consecutive_failures") or 0) + 1
        detail = f"automatic failure {streak} in a row, next retry in {retry_backoff(streak)}"
    else:
        detail = "manual fetch"
    print(f"[fetch] source {source['id']} ({label}) failed [{kind}], {detail}: {exc}", flush=True)


async def run_channel_cycle(
    conn: sqlite3.Connection,
    channel: dict,
    notifier: Notifier,
    model: str = DEFAULT_MODEL,
    recipient: str | None = None,
    *,
    localizer: Localizer,
    force_fetch: bool = False,
    now: datetime | None = None,
) -> None:
    if channel.get("setup_stage"):
        return
    cycle_now = now or datetime.now(timezone.utc)
    now_iso = cycle_now.isoformat()

    # One typed handle over this Channel's Items, resolved to its kind and ChannelDefinition. It
    # decides persistence (append vs reconciled snapshot) and actionable-event staging by the
    # definition, so nothing below branches on the raw kind string. Building it also validates the
    # stored kind, so an unknown kind fails loudly here rather than defaulting.
    collection = ChannelCollection.for_channel(channel)
    # Resolved once per cycle, so a corrupt schedule fails before any Source is fetched. On a
    # forced run the intended slot is deliberately not recorded: a manual fetch must not move the
    # Channel's future automatic schedule (see db/sources.py::record_fetch_success).
    schedule = ChannelFetchSchedule.from_channel(channel)
    scheduled_slot = None if force_fetch else schedule.slot_for(cycle_now)
    scheduled_slot_iso = None if scheduled_slot is None else scheduled_slot.isoformat()

    for source in list_sources(conn, channel["id"]):
        # A paused Source is dormant: skip it entirely, before the due-check and before any fetch,
        # so a MUTABLE_SNAPSHOT Channel never reaches ingest_fetch for it and therefore never
        # reconciles its still-valid listings to inactive. The Source keeps its config, items, and
        # fetch history until an Owner resumes it.
        if source["paused_at"]:
            continue
        if not force_fetch and not source_is_due(source, schedule, cycle_now):
            continue
        # Defense in depth: a persisted Source that is incompatible with its Channel's kind (an
        # unknown Source type, or one the compatibility policy no longer allows for this kind)
        # must never be fetched. db.sources.create_source already gates this at write time; here
        # we re-check at read time so a Source that slipped in some other way records a clear
        # fetch error and is skipped, rather than fetching against the wrong ranking pipeline.
        try:
            assert_source_allowed(source["type"], collection.kind)
            connector = get_connector(source["type"])
            config = json.loads(source["config"])
        except Exception as exc:
            # `get_connector` (KeyError on a type dropped from the registry) and `json.loads`
            # (ValueError on a corrupt config blob) both sat outside this guard, so either one
            # aborted the whole Channel and starved every Source after it in the list.
            _record_source_failure(
                conn, source, exc, now_iso, scheduled=not force_fetch, localizer=localizer)
            continue

        try:
            # Connectors are synchronous, blocking socket code. Called directly it would stall
            # this coroutine's entire event loop for the request's full timeout, which matters
            # because the same loop drives every other Channel in the cycle.
            raw_items = await asyncio.to_thread(connector.fetch, config)
            # Persist and stage events only after a successful fetch: a MUTABLE_SNAPSHOT Channel
            # reconciles absent listings to inactive inside ingest_fetch, which would wrongly
            # retire everything a failed fetch could not return.
            baseline = collection.is_mutable and bool(
                not source.get("last_fetch_at") or source.get("baseline_pending"))
            new_count = collection.ingest_fetch(
                conn, source["id"], raw_items, now_iso=now_iso, baseline=baseline,
                fetched_config=source["config"],
            )
        except Exception as exc:
            # Persistence was previously outside the guard even though it is the more likely
            # failure of the two (a constraint violation on one malformed item), and ADR-0002's
            # per-Source isolation is the whole point of this loop.
            _record_source_failure(
                conn, source, exc, now_iso, scheduled=not force_fetch, localizer=localizer)
            continue

        record_fetch_success(
            conn,
            source["id"],
            now_iso,
            raw_count=len(raw_items),
            new_count=new_count,
            scheduled_slot_at=scheduled_slot_iso,
        )
        recovered = int(source.get("consecutive_failures") or 0)
        print(
            f"[fetch] source {source['id']} ({source_display_name(source, localizer)}) ok: "
            f"{len(raw_items)} fetched, {new_count} new"
            + (" (baseline, no discovery emails)" if baseline else "")
            + (f", recovered after {recovered} failed attempt(s)" if recovered else ""),
            flush=True,
        )

    # An editorial Channel ranks community-signal ItemCandidates with past votes; a monitor/tracker
    # Channel ranks listing ProductCandidates with no votes. Both are the LISTING vs EDITORIAL
    # RankingMode on the definition, never the raw kind string.
    uses_editorial_ranking = (
        collection.definition.ranking_mode is RankingMode.EDITORIAL
    )

    unscored = list_unranked_by_channel(conn, channel["id"])
    if not unscored:
        return

    items_by_key = {str(item["id"]): item for item in unscored}
    ranked = await _rank_backlog(
        conn,
        collection,
        unscored,
        notifier,
        editorial=uses_editorial_ranking,
        model=model,
        recipient=recipient,
        localizer=localizer,
        now=cycle_now,
    )

    if not ranked or not uses_editorial_ranking:
        # Best-comment enrichment is an editorial-only nicety -- a product listing has no
        # discussion thread for a monitor connector's fetch_comments to fetch from, so a
        # 'monitor' Channel is done as soon as its items are scored.
        return

    top_ranked = sorted(ranked, key=lambda r: r.score, reverse=True)[
        :_COMMENT_FETCH_COUNT
    ]
    comment_candidates = []
    fetched_any = False
    for ranked_item in top_ranked:
        item = items_by_key[ranked_item.item_key]
        connector = get_connector(item["source_type"])
        if not hasattr(connector, "fetch_comments"):
            continue
        if fetched_any:
            await asyncio.sleep(_COMMENT_FETCH_DELAY_SECONDS)
        fetched_any = True
        target = CommentFetchTarget(
            external_id=item["external_id"],
            url=item["url"],
            raw_metadata=item["raw_metadata"],
        )
        try:
            comments = connector.fetch_comments(target)
        except Exception as exc:
            print(
                "[best-comment] fetch_comments failed for "
                f"source={item['source_id']} item={item['external_id']}: {exc}"
            )
            continue
        if comments:
            comment_candidates.append(
                CommentCandidate(
                    item_key=ranked_item.item_key,
                    title=item["title"],
                    comment_text=comments[0],
                )
            )

    if not comment_candidates:
        return

    try:
        summaries = await summarize_comments(
            comment_candidates, language=localizer.language, model=model
        )
    except Exception as exc:
        print(f"[best-comment] summarization failed: {exc}")
        return

    for item_key, summary in summaries.items():
        if summary:
            update_best_comment(conn, items_by_key[item_key]["id"], summary)
