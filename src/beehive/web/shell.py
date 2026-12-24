"""The application shell: one navigation for every page, whichever area renders it.

The reading pages, the Owner's workspace and the admin used to carry three different rails, so
moving between them swapped the whole navigation and the Watch List and Research sat in small
print at the foot. There is now one list of destinations. Its first group is the same on every
page; the second is contextual: the Channels, or the admin's own pages while the Owner is there.

An entry can carry one of three counts. `tally` is a quiet number (unread stories), `unread` marks
finished research nobody has opened, and `attention` is something that needs fixing."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from fastapi import Request

from beehive.db.research_sessions import count_unread_completed_research_sessions
from beehive.db.tracker_watches import count_failed_tracker_reminders
from beehive.localization import Localizer
from beehive.web.formatting import format_count, host_local_time_label

THEME_COOKIE = "beehive_theme"
THEMES = ("light", "dark")

_CHANNEL_ICONS = {"editorial": "newspaper", "monitor": "tag", "tracker": "gavel"}
_ADMIN_ICONS = {"channels": "layers", "groups": "mail", "settings": "sliders", "system": "activity"}


def chosen_theme(request: Request) -> str | None:
    """The theme the visitor picked, or None to follow the system. beehive.js writes the cookie;
    reading it here renders the right colours at once, with no flash while a script runs."""
    value = request.cookies.get(THEME_COOKIE)
    return value if value in THEMES else None


def _primary_links(
    conn: sqlite3.Connection, t: Localizer, *, is_owner: bool, featured_unread: int | None
) -> list[dict]:
    featured = {
        "key": "featured", "icon": "home", "label": t.text("web.dashboard.heading"), "href": "/",
    }
    if featured_unread is not None:
        # A quiet count, not an alert: the Owner sees 0 once everything is read.
        number = format_count(featured_unread, t.code)
        featured["tally"] = number
        featured["tally_label"] = t.text(
            "web.reading.shell.featured_unread", count=featured_unread, number=number
        )
    links = [
        featured,
        {"key": "search", "icon": "search", "label": t.text("web.search.heading"), "href": "/search"},
    ]
    if is_owner:
        links += [
            {
                "key": "watchlist", "icon": "bell", "label": t.text("web.nav.watchlist"),
                "href": "/watchlist", "attention": count_failed_tracker_reminders(conn),
            },
            {
                "key": "research", "icon": "telescope", "label": t.text("web.nav.research"),
                "href": "/research", "unread": count_unread_completed_research_sessions(conn),
            },
        ]
    links.append(
        {"key": "archive", "icon": "archive", "label": t.text("web.nav.archive"), "href": "/archive"}
    )
    return links


def _channel_links(channels: list[dict]) -> list[dict]:
    return [
        {
            "key": f"channel-{channel['id']}",
            "icon": _CHANNEL_ICONS.get(channel["kind"], "newspaper"),
            "label": channel["name"],
            "href": f"/channels/{channel['id']}",
        }
        for channel in channels
    ]


def _admin_links(t: Localizer, attention: dict[str, int]) -> list[dict]:
    return [
        {
            "key": key,
            "icon": _ADMIN_ICONS[key],
            "label": t.text(f"web.admin.chapter.{key}"),
            "href": f"/admin/?tab={key}",
            "attention": count,
        }
        for key, count in attention.items()
    ]


def build_shell(
    conn: sqlite3.Connection,
    t: Localizer,
    *,
    is_owner: bool,
    channels: list[dict] = (),
    featured_unread: int | None = None,
    admin_attention: dict[str, int] | None = None,
) -> dict:
    """`featured_unread` is None for an anonymous reader, who has no read state.
    `admin_attention` maps each admin page to its open problems, and marks the admin area."""
    in_admin = admin_attention is not None
    primary = {
        "key": "primary",
        "label": "",
        "links": _primary_links(conn, t, is_owner=is_owner, featured_unread=featured_unread),
    }
    context = (
        {"key": "admin", "label": t.text("web.nav.admin"), "links": _admin_links(t, admin_attention)}
        if in_admin
        else {
            "key": "channels", "label": t.text("web.admin.chapter.channels"),
            "links": _channel_links(channels),
        }
    )
    groups = [group for group in (primary, context) if group["links"]]
    return {
        "in_admin": in_admin,
        "groups": groups,
        "links": {link["key"]: link for group in groups for link in group["links"]},
        "clock": t.text(
            "web.admin.shell.clock",
            time=host_local_time_label(datetime.now(timezone.utc).isoformat()),
        ),
    }
