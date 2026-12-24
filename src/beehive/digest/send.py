"""Compose and send one periodic digest per due email group, driven entirely by actionable
item_events (a discovery, a price drop, a return to stock) rather than by any item's fetched_at
watermark. This is what stops a deployment from backfilling: a historical item that was never the
subject of a recorded, AI-approved event simply has nothing to deliver.

Each email group owns its own send cadence plus two checkpoints: last_checked_at (advanced every
time a due group is evaluated, even when it finds nothing to send) and last_sent_at (advanced only
when an email actually goes out). A due group with no ready events and no current Source warnings
sends nothing and advances only last_checked_at, so scheduling.email_group_is_due still paces it
without ever pretending an email was sent. A group that does have content sends exactly one email
covering every member Channel (quiet ones get only their status line), marks exactly the included
events delivered, and advances both checkpoints, all in one transaction; an event that a fetch
changed while the email was being sent stays open for the next one. Which events a Channel
contributes is decided by digest/selection.py: expired events are closed unsent, events from a stale
snapshot Source are held, and the events left beyond a Channel's highlight_count cap stay
undelivered for a later email until they expire. Failures (a delivery error, or a missing recipient
when content genuinely exists) are collected after every independent group has been attempted and
raised as one ExceptionGroup, so one group's failure never blocks the others and its events retry
untouched next cycle."""
from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from beehive.channels.definitions import get_definition, require_channel_kind
from beehive.db import app_state
from beehive.db.channels import mark_digest_sent
from beehive.db.connection import write_transaction
from beehive.db.deep_reads import get_deep_reads_for_items
from beehive.db.email_groups import (
    get_monitor_minimum_discount,
    list_email_groups,
    list_member_channels,
    mark_abandoned,
    mark_checked,
    mark_error,
    mark_sent,
    record_send_attempt,
)
from beehive.db.item_events import (
    list_delivered_editorial_events_for_channels,
    list_ready_events_for_channels,
    settle_mailed_events,
    suppress_excluded_events,
)
from beehive.db.items import count_active_items_by_channel, count_current_item_state_for_channels
from beehive.db.sources import list_by_channel as list_sources
from beehive.digest.compose import (
    compose_channel_digest,
    render_digest_email,
    render_digest_email_html,
)
from beehive.digest.selection import (
    MonitorEmailPolicy,
    news_fingerprint,
    select_channel_events,
)
from beehive.domain.channels import PersistenceMode
from beehive.email_routing import (
    EmailConfigurationError,
    ResolvedRecipient,
    resolve_group_email,
)
from beehive.localization import Localizer, load_localizer
from beehive.notify import Notifier
from beehive.scheduling import (
    DEFAULT_SCHEDULE_TIMEZONE,
    email_group_is_due,
    email_group_send_period,
)
from beehive.source_health import is_stale
from beehive.source_labels import source_display_name
from beehive.site_links import load_site_url

_LOGGER = logging.getLogger(__name__)

# A due slot gets at most this many send attempts. After that the slot is given up, the error is
# kept as the group's alert, and the content waits for the next scheduled email, so an email
# service outage cannot turn every digest run into another copy of the same email.
MAX_SEND_ATTEMPTS = 3


class RecipientDeliveryError(RuntimeError):
    def __init__(self, recipient: str, error: Exception, attempt: int = 0):
        super().__init__(f"Digest delivery to {recipient} failed: {error}")
        self.recipient = recipient
        self.error = error
        self.attempt = attempt


def _abandoned_slot_key(group_id: int) -> str:
    return f"digest_abandoned_slot:{group_id}"


def _last_slot_was_abandoned(conn: sqlite3.Connection, group: dict) -> bool:
    """Whether the group gave up on its latest slot. The stored checkpoint stops matching as soon
    as a later slot is sent, or checked and found empty."""
    abandoned_at = app_state.get(conn, _abandoned_slot_key(group["id"]))
    return abandoned_at is not None and abandoned_at == group.get("last_checked_at")


def _abandon_slot(conn: sqlite3.Connection, group: dict, localizer: Localizer, *,
                  attempts: int, last_error: str | None, checkpoint: str) -> None:
    error = localizer.text(
        "background.digest_send_abandoned",
        attempts=attempts,
        error=last_error or "the send did not finish",
    )
    print(f'[digest] ALERT: Email group "{group["name"]}" gave up on this send after '
          f"{attempts} attempts: {last_error or 'the send did not finish'}", flush=True)
    app_state.set(conn, _abandoned_slot_key(group["id"]), checkpoint)
    mark_abandoned(conn, group["id"], checked_at=checkpoint, error=error)


@dataclass(frozen=True)
class EmailGroupDigestPreview:
    subject: str
    plain_text: str
    html: str
    event_count: int
    warning_count: int
    channel_count: int
    below_cutoff_count: int = 0
    site_url_configured: bool = False


@dataclass(frozen=True)
class _GroupDigestContent:
    channel_digests: list
    # Every event the email tells the reader about; entry_count is the number of lines it takes.
    mailed_events: list[dict]
    entry_count: int
    duplicate_events: list[dict]
    expired_events: list[dict]
    member_channel_ids: list[int]
    included_channel_ids: list[int]
    warning_count: int
    below_cutoff_count: int
    below_discount_count: int
    held_count: int
    unscored_count: int
    capped_count: int

    @property
    def excluded_events(self) -> list[dict]:
        return self.duplicate_events + self.expired_events


def _format_subject(template: str, digest_date: str) -> str:
    # Only the literal placeholder is replaced, never str.format: the text is user-entered (and
    # may include a Channel name), and a stray brace in it must not break sending.
    return template.replace("{date}", digest_date)


def _digest_date(group: dict, run_time: datetime) -> str:
    timezone_name = group.get("schedule_timezone") or DEFAULT_SCHEDULE_TIMEZONE
    return run_time.astimezone(ZoneInfo(timezone_name)).date().isoformat()


def _events_by_channel(events: list[dict]) -> dict[int, list[dict]]:
    """Group the flat deliverable events by their Channel id; digest/selection.py ranks each
    Channel's slice."""
    grouped: dict[int, list[dict]] = defaultdict(list)
    for event in events:
        grouped[event["channel_id"]].append(event)
    return grouped


def _local_date(timestamp: str, timezone_name: str) -> str:
    moment = datetime.fromisoformat(timestamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(ZoneInfo(timezone_name)).date().isoformat()


def _source_warning(source: dict, localizer: Localizer, timezone_name: str) -> str:
    """The warning line for a failing Source, named the way the Owner sees it in the admin UI.
    From the second automatic failure in a row it also says how long the Source has been down."""
    warning = localizer.text(
        "background.source_fetch_warning",
        source_type=source_display_name(source, localizer),
        error=source["last_fetch_error"],
    )
    failures = int(source.get("consecutive_failures") or 0)
    if failures < 2:
        return warning
    last_success = source.get("last_fetch_at")
    since = (
        _local_date(last_success, timezone_name)
        if last_success
        else localizer.text("background.source_never_succeeded")
    )
    streak = localizer.text(
        "background.source_failure_streak", count=failures, last_success=since)
    return f"{warning} {streak}"


def _channel_warnings(
    channel: dict,
    sources: list[dict],
    localizer: Localizer,
    timezone_name: str,
    now: datetime,
) -> list[str]:
    snapshot = _is_snapshot(channel)
    warnings = []
    for source in sources:
        if source["paused_at"]:
            continue
        # A Source that silently stopped fetching (a dead timer, a stuck job) is worth a line in
        # every kind of Channel; only snapshot Channels also hold its updates back.
        stale = is_stale(source, channel, now)
        if source["last_fetch_error"]:
            warning = _source_warning(source, localizer, timezone_name)
        elif stale:
            warning = localizer.text(
                "background.source_not_fetched_since",
                source=source_display_name(source, localizer),
                last_success=_local_date(source["last_fetch_at"], timezone_name),
            )
        else:
            warning = None
        if warning is not None:
            if stale and snapshot:
                warning = f"{warning} {localizer.text('background.source_stale_hold')}"
            warnings.append(warning)
        if source.get("retire_hold_at"):
            warnings.append(
                localizer.text(
                    "background.source_retire_hold",
                    count=int(source.get("retire_hold_count") or 0),
                    source=source_display_name(source, localizer),
                )
            )
    return warnings


def _is_snapshot(channel: dict) -> bool:
    return (
        get_definition(require_channel_kind(channel["kind"])).persistence_mode
        is PersistenceMode.MUTABLE_SNAPSHOT
    )


def _channel_status(
    conn: sqlite3.Connection,
    channel: dict,
    sources: list[dict],
    localizer: Localizer,
    *,
    quiet: bool,
    now: datetime,
) -> str:
    """One line saying the Channel was checked: sources OK, listings tracked, and whether
    anything changed. It is what makes "no news" distinguishable from "broken"."""
    active = [source for source in sources if not source["paused_at"]]
    healthy = sum(
        1
        for source in active
        if not source["last_fetch_error"] and not is_stale(source, channel, now)
    )
    parts = [
        localizer.text("background.digest_status_sources", ok=healthy, total=len(active))
    ]
    if _is_snapshot(channel):
        parts.append(
            localizer.text(
                "background.digest_status_listings",
                count=count_active_items_by_channel(conn, channel["id"]),
            )
        )
    if quiet:
        parts.append(localizer.text("background.digest_status_no_changes"))
    return " \u00b7 ".join(parts)


def _build_group_content(
    conn: sqlite3.Connection,
    group: dict,
    localizer: Localizer,
    *,
    now: datetime,
) -> _GroupDigestContent:
    """Everything one group email would contain. Channels without events or warnings are still
    listed with their status line when the email goes out for another Channel, but they never make
    an email go out on their own."""
    group_timezone = group.get("schedule_timezone") or DEFAULT_SCHEDULE_TIMEZONE
    site_url = load_site_url(conn)
    delivery_period = email_group_send_period(group)
    if _last_slot_was_abandoned(conn, group):
        # This email also carries what the abandoned one should have.
        delivery_period *= 2
    member_channels = list_member_channels(conn, group["id"])
    minimum_discount = get_monitor_minimum_discount(conn, group["id"])
    monitor_policy = (
        MonitorEmailPolicy(minimum_discount) if minimum_discount is not None else None
    )
    channel_ids = [channel["id"] for channel in member_channels]
    ready_events = list_ready_events_for_channels(conn, channel_ids)
    events_by_id = {event["id"]: event for event in ready_events}
    grouped_events = _events_by_channel(ready_events)
    seen_fingerprints = frozenset(
        fingerprint
        for event in list_delivered_editorial_events_for_channels(conn, channel_ids)
        if (
            fingerprint := news_fingerprint(
                event.get("item_title"),
                event.get("item_raw_metadata"),
            )
        )
        is not None
    )
    sections = []
    mailed_events: list[dict] = []
    entry_count = 0
    duplicate_events: list[dict] = []
    expired_events: list[dict] = []
    included_channel_ids: list[int] = []
    warning_count = 0
    below_cutoff_count = 0
    below_discount_count = 0
    held_count = 0
    unscored_count = 0
    capped_count = 0
    for channel in member_channels:
        sources = list_sources(conn, channel["id"])
        selection = select_channel_events(
            grouped_events.get(channel["id"], []),
            channel,
            {source["id"]: source for source in sources},
            now=now,
            seen_fingerprints=seen_fingerprints,
            delivery_period=delivery_period,
            monitor_policy=monitor_policy,
        )
        seen_fingerprints |= selection.fingerprints
        duplicate_events.extend(events_by_id[event_id] for event_id in selection.duplicate_ids)
        expired_events.extend(events_by_id[event_id] for event_id in selection.expired_ids)
        below_cutoff_count += selection.below_cutoff_count
        below_discount_count += selection.below_discount_count
        held_count += selection.held_count
        unscored_count += selection.unscored_count
        capped_count += selection.remaining_count
        warnings = _channel_warnings(channel, sources, localizer, group_timezone, now)
        has_content = bool(selection.delivered or warnings)
        briefs = (
            get_deep_reads_for_items(conn, [event["item_id"] for event in selection.delivered])
            if site_url and channel["kind"] == "editorial" else {}
        )
        sections.append(
            (
                compose_channel_digest(
                    channel["name"],
                    channel["kind"],
                    selection.delivered,
                    warnings,
                    localizer,
                    status=_channel_status(
                        conn,
                        channel,
                        sources,
                        localizer,
                        # Held updates are changes too, just not sendable yet.
                        quiet=not (
                            selection.delivered or selection.held_count or selection.unscored_count
                        ),
                        now=now,
                    ),
                    remaining_count=selection.remaining_count,
                    channel_id=channel["id"],
                    site_url=site_url,
                    saved_brief_ids=frozenset(
                        item_id for item_id, brief in briefs.items() if brief.result_json
                    ),
                    timezone_name=group_timezone,
                ),
                has_content,
            )
        )
        if has_content:
            mailed_events.extend(selection.delivered)
            mailed_events.extend(events_by_id[event_id] for event_id in selection.merged_ids)
            entry_count += len(selection.delivered)
            included_channel_ids.append(channel["id"])
            warning_count += len(warnings)
    channel_digests = (
        [digest for digest, _ in sections] if included_channel_ids else []
    )
    return _GroupDigestContent(
        channel_digests=channel_digests,
        mailed_events=mailed_events,
        entry_count=entry_count,
        duplicate_events=duplicate_events,
        expired_events=expired_events,
        member_channel_ids=channel_ids,
        included_channel_ids=included_channel_ids,
        warning_count=warning_count,
        below_cutoff_count=below_cutoff_count,
        below_discount_count=below_discount_count,
        held_count=held_count,
        unscored_count=unscored_count,
        capped_count=capped_count,
    )


def build_email_group_delivery_status(
    conn: sqlite3.Connection, group: dict, now: datetime | None = None,
) -> dict[str, int]:
    """Read-only diagnostics, including when a digest preview would be empty.

    Inventory counts include non-inactive, non-superseded items and their unranked
    subset. Event counts use exactly the preview/send selection, with eligible_count
    measured after the highlight cap. Items without open events do not prove a
    baseline was taken, so this reports counts rather than an inferred reason.
    """
    run_time = now or datetime.now(timezone.utc)
    content = _build_group_content(conn, group, load_localizer(conn), now=run_time)
    return {
        **count_current_item_state_for_channels(conn, content.member_channel_ids),
        "eligible_count": content.entry_count,
        "below_cutoff_count": content.below_cutoff_count,
        "below_discount_count": content.below_discount_count,
        "expired_count": len(content.expired_events),
        "held_count": content.held_count,
        "unscored_count": content.unscored_count,
        "capped_count": content.capped_count,
        "duplicate_count": len(content.duplicate_events),
        "warning_count": content.warning_count,
    }


def build_email_group_digest_preview(
    conn: sqlite3.Connection,
    group: dict,
    localizer: Localizer,
    *,
    now: datetime | None = None,
) -> EmailGroupDigestPreview | None:
    run_time = now or datetime.now(timezone.utc)
    digest_date = _digest_date(group, run_time)
    content = _build_group_content(conn, group, localizer, now=run_time)
    if not content.channel_digests:
        return None
    subject = _format_subject(group["subject_template"], digest_date)
    subject, plain_text = render_digest_email(
        content.channel_digests,
        digest_date,
        localizer,
        subject,
    )
    html = render_digest_email_html(
        content.channel_digests,
        digest_date,
        localizer,
        subject,
    )
    return EmailGroupDigestPreview(
        subject=subject,
        plain_text=plain_text,
        html=html,
        event_count=content.entry_count,
        warning_count=content.warning_count,
        channel_count=len(content.included_channel_ids),
        below_cutoff_count=content.below_cutoff_count,
        site_url_configured=any(digest.site_url for digest in content.channel_digests),
    )


def send_email_group_digests(conn: sqlite3.Connection, notifier: Notifier,
                             default_recipient: ResolvedRecipient,
                             localizer: Localizer,
                             now: datetime | None = None) -> None:
    run_time = now or datetime.now(timezone.utc)
    checkpoint = run_time.isoformat()
    failures: list[Exception] = []

    for group in list_email_groups(conn):
        try:
            # The due-check is inside the try on purpose: it parses the group's own schedule
            # config, so one malformed row used to raise here and abandon every group after it in
            # the list -- a silent, ordering-dependent loss of unrelated digests.
            if not email_group_is_due(group, run_time):
                continue
            if (group.get("send_attempts") or 0) >= MAX_SEND_ATTEMPTS:
                # The last attempt never reported back (the worker was stopped mid-send).
                _abandon_slot(conn, group, localizer, attempts=group["send_attempts"],
                              last_error=group.get("last_error"), checkpoint=checkpoint)
                continue
            digest_date = _digest_date(group, run_time)
            _deliver_due_group(
                conn, group, notifier, default_recipient, localizer,
                checkpoint=checkpoint, digest_date=digest_date, run_time=run_time)
        except EmailConfigurationError as exc:
            print(f'[digest] Email group "{group["name"]}" has content to send but no valid '
                  f"email recipient, skipping it: {exc}")
            mark_error(
                conn,
                group["id"],
                error=str(exc),
                failed_at=checkpoint,
            )
            failures.append(exc)
        except RecipientDeliveryError as exc:
            if exc.attempt >= MAX_SEND_ATTEMPTS:
                _abandon_slot(conn, group, localizer, attempts=exc.attempt,
                              last_error=str(exc.error), checkpoint=checkpoint)
            else:
                mark_error(
                    conn,
                    group["id"],
                    error=str(exc.error),
                    failed_at=checkpoint,
                )
            failures.append(exc)
        except Exception as exc:  # noqa: BLE001 -- see below
            # Anything else (a rendering bug, a corrupt row, a transient DB error) is still one
            # group's problem. Without this, a single bad group stopped the whole run, and the
            # groups it starved were never marked as failed either, so nothing showed why.
            _LOGGER.exception('Email group "%s" failed unexpectedly', group["name"])
            mark_error(conn, group["id"], error=str(exc), failed_at=checkpoint)
            failures.append(exc)

    if failures:
        raise ExceptionGroup("One or more email groups failed", failures)


def _deliver_due_group(conn: sqlite3.Connection, group: dict, notifier: Notifier,
                       default_recipient: ResolvedRecipient, localizer: Localizer,
                       *, checkpoint: str, digest_date: str,
                       run_time: datetime) -> None:
    """Evaluate one already-due group. Sends at most one email; raises EmailConfigurationError or
    RecipientDeliveryError (leaving every checkpoint untouched, so the exact events retry) when a
    group with real content cannot be delivered. A group with nothing deliverable advances only
    last_checked_at and returns normally."""
    content = _build_group_content(conn, group, localizer, now=run_time)
    if content.below_cutoff_count:
        _LOGGER.info(
            'Email group "%s" excluded %d ready event(s) below the current score cutoff',
            group["name"], content.below_cutoff_count,
        )
    if not content.channel_digests:
        # No ready events and no Source warnings anywhere (including a group with no member
        # Channels): nothing to send, but the group was genuinely evaluated, so pace it forward
        # without claiming an email went out and without touching any Channel watermark.
        with write_transaction(conn):
            suppress_excluded_events(conn, content.excluded_events, suppressed_at=checkpoint)
            mark_checked(conn, group["id"], checked_at=checkpoint)
        return

    # Content exists, so a recipient is now genuinely required -- resolve it only here, so an
    # empty group with no configured recipient stays a silent check above, not an error.
    recipient = resolve_group_email(group, default_recipient)
    if recipient.address is None:
        raise EmailConfigurationError(
            f'Email group "{group["name"]}" has no email recipient')

    subject = _format_subject(group["subject_template"], digest_date)
    subject, plain_text = render_digest_email(
        content.channel_digests, digest_date, localizer, subject)
    html = render_digest_email_html(
        content.channel_digests, digest_date, localizer, subject)
    attempt = record_send_attempt(conn, group["id"])
    try:
        notifier.send(subject, plain_text, html, to_addr=recipient.address)
    except Exception as exc:
        raise RecipientDeliveryError(recipient.address, exc, attempt) from exc

    # Delivered: mark exactly the included events (never the capped-out remainder), advance the
    # included Channels' legacy digest watermark, and advance both group checkpoints. One
    # transaction, so a crash cannot leave a sent email half recorded.
    with write_transaction(conn):
        settle_mailed_events(conn, content.mailed_events, delivered_at=checkpoint)
        suppress_excluded_events(conn, content.excluded_events, suppressed_at=checkpoint)
        mark_digest_sent(
            conn,
            content.included_channel_ids,
            sent_at=checkpoint,
            digest_date=digest_date,
        )
        mark_sent(conn, group["id"], sent_at=checkpoint)
