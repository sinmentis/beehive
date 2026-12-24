"""The Owner's workspace: Research and the Watch List. Every workspace page renders through
`render_workspace`, so it carries the same navigation as the reading pages."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import Request
from fastapi.responses import HTMLResponse

from beehive.localization import Localizer
from beehive.web.reading import featured_unread_count, reading_channels
from beehive.web.shell import build_shell


def render_workspace(
    request: Request,
    t: Localizer,
    template: str,
    context: dict,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    """Render a workspace page inside the shared shell. Only the Owner reaches these pages."""
    conn = request.state.db
    shell = build_shell(
        conn,
        t,
        is_owner=True,
        channels=reading_channels(conn, is_owner=True),
        featured_unread=featured_unread_count(conn, datetime.now(timezone.utc)),
    )
    return request.app.state.templates.TemplateResponse(
        request,
        template,
        {**context, "shell_nav": shell},
        status_code=status_code,
    )
