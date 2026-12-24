from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from beehive.db.research_notifications import (
    MAX_COMPLETION_EMAIL_ATTEMPTS,
    list_pending_completion_notifications,
    mark_completion_notification_attempted,
    mark_completion_notification_sent,
)
from beehive.email_routing import ResolvedRecipient
from beehive.localization import Localizer
from beehive.notify import Notifier

_LOGGER = logging.getLogger(__name__)
# As for Civic notices: news about a run that ended days ago is a backlog, not news.
STALE_AFTER = timedelta(hours=48)


class ResearchCompletionDeliveryError(RuntimeError):
    def __init__(self, run_id: int, error: Exception):
        super().__init__(f"Research completion email for run {run_id} failed: {error}")
        self.run_id = run_id
        self.error = error


def send_research_completion_notifications(
    conn: sqlite3.Connection,
    notifier: Notifier,
    recipient: ResolvedRecipient,
    localizer: Localizer,
    *,
    now: datetime | None = None,
) -> int:
    if recipient.address is None:
        return 0
    now = now or datetime.now(timezone.utc)
    sent_at = now.isoformat()
    sent_count = 0
    failures: list[Exception] = []
    for pending in list_pending_completion_notifications(
            conn, completed_after=(now - STALE_AFTER).isoformat()):
        attempt = mark_completion_notification_attempted(conn, pending["run_id"], sent_at)
        subject = localizer.text(
            "background.research_complete_subject",
            question=pending["question"],
        )
        body = localizer.text(
            "background.research_complete_body",
            question=pending["question"],
            session_id=pending["session_id"],
        )
        try:
            notifier.send(subject, body, to_addr=recipient.address)
        except Exception as exc:
            if attempt >= MAX_COMPLETION_EMAIL_ATTEMPTS:
                _LOGGER.error(
                    "Research run %s: completion email failed %s times, giving up",
                    pending["run_id"], attempt)
            failures.append(ResearchCompletionDeliveryError(pending["run_id"], exc))
            continue
        mark_completion_notification_sent(conn, pending["run_id"], sent_at)
        sent_count += 1
    if failures:
        raise ExceptionGroup("One or more Research completion emails failed", failures)
    return sent_count
