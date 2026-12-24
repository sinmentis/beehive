"""The reading pages: the home page, the channel pages, the archive, search and the deep-read
briefs. Each renders through `render_reading`, so the shared navigation is built in one place."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from fastapi import Request
from fastapi.responses import HTMLResponse

from beehive.db.channels import list_channels
from beehive.db.items import count_dashboard_signals
from beehive.featured import featured_utc_bounds, load_featured_window_days
from beehive.localization import Localizer
from beehive.web.shell import build_shell


def reading_channels(conn: sqlite3.Connection, *, is_owner: bool) -> list[dict]:
    """The Channels a reading page lists, in navigation order. One the Owner is still setting up is a
    draft: only the Owner sees it until it is started."""
    return [
        channel for channel in list_channels(conn) if is_owner or not channel["setup_stage"]
    ]


def featured_unread_count(conn: sqlite3.Connection, now: datetime) -> int:
    """The Owner's unread stories in the featured window: the number beside Featured."""
    published_from, published_to = featured_utc_bounds(now, load_featured_window_days(conn))
    return count_dashboard_signals(
        conn, read_state="unread", published_from=published_from, published_to=published_to
    )


def render_reading(
    request: Request,
    t: Localizer,
    template: str,
    context: dict,
    *,
    is_owner: bool,
    channels: list[dict] | None = None,
    featured_unread: int | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render a reading page inside the reading shell. Callers that already hold the Channel
    list or the Owner's featured count pass them in; otherwise they are read here."""
    conn = request.state.db
    if channels is None:
        channels = reading_channels(conn, is_owner=is_owner)
    if is_owner and featured_unread is None:
        featured_unread = featured_unread_count(conn, datetime.now(timezone.utc))
    return request.app.state.templates.TemplateResponse(
        request,
        template,
        {
            **context,
            "shell_nav": build_shell(
                conn,
                t,
                is_owner=is_owner,
                channels=channels,
                featured_unread=featured_unread if is_owner else None,
            ),
        },
        status_code=status_code,
    )
