"""Phase 2's second SourceConnector. Fetches via Google News's public, unauthenticated RSS
search endpoint (https://news.google.com/rss/search) -- Google News has no official public API
at all; this RSS endpoint is the sanctioned "personal feed reader" surface its own <copyright>
tag describes.
Unlike Reddit's Atom feed this is RSS 2.0 with no XML namespace. The <link>/<guid> are opaque
Google redirect tokens, not the publisher's real URL -- passed through unchanged rather than
resolved server-side (a real
browser resolves them fine, but curl/base64 approaches do not, and reverse-engineering Google's
resolution endpoint is exactly the kind of scraping fragility this project avoids elsewhere).
Tests inject a fake fetch_rss and never touch the network."""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

from beehive.connectors.base import RawItem
from beehive.connectors.http import fetch_bytes
from beehive.connectors.registry import register
from beehive.domain.channels import ChannelKind

_LOGGER = logging.getLogger(__name__)
_FETCH_LIMIT = 50
_USER_AGENT = "beehive/0.1 (by /u/sinmentis)"
_GOOGLE_NEWS_HOSTS = frozenset({"news.google.com"})


def _default_fetch_rss(query: str, limit: int) -> bytes:
    # Google's search RSS endpoint has no documented count/limit parameter -- `limit` is kept as
    # a parameter (matching RedditSubredditConnector's fetch_rss shape) but not used in the URL;
    # the cap is enforced client-side in fetch() after parsing instead.
    params = urlencode({"q": query, "hl": "en-NZ", "gl": "NZ", "ceid": "NZ:en"})
    url = f"https://news.google.com/rss/search?{params}"
    return fetch_bytes(url, allowed_hosts=_GOOGLE_NEWS_HOSTS, user_agent=_USER_AGENT).body


def _published_at(item) -> datetime | None:
    try:
        return parsedate_to_datetime(item.findtext("pubDate") or "")
    except ValueError:
        return None


def _to_raw_item(item) -> RawItem:
    guid, title, link = (item.findtext(tag) for tag in ("guid", "title", "link"))
    if not guid or not title or not link:
        raise ValueError("entry is missing a guid, title, or link")
    source_el = item.find("source")
    raw_metadata = {"source_name": source_el.text} if source_el is not None and source_el.text else {}
    return RawItem(
        external_id=guid,
        title=title,
        url=link,
        body="",
        created_at=_published_at(item),
        raw_metadata=raw_metadata,
    )


class GoogleNewsQueryConnector:
    type_key = "google_news_query"
    supported_channel_kinds = frozenset({ChannelKind.EDITORIAL})

    def __init__(self, fetch_rss=_default_fetch_rss):
        self._fetch_rss = fetch_rss

    def validate_config(self, config: dict) -> None:
        if not config.get("query"):
            raise ValueError("google_news_query config needs a non-empty 'query' key")

    def fetch(self, config: dict) -> list[RawItem]:
        query = config["query"]
        raw_xml = self._fetch_rss(query, _FETCH_LIMIT)
        root = ET.fromstring(raw_xml)  # noqa: S314 (Google's own feed, not user input)
        entries = root.findall(".//item")[:_FETCH_LIMIT]
        items = []
        for entry in entries:
            try:
                items.append(_to_raw_item(entry))
            except ValueError as exc:
                _LOGGER.warning("Skipping malformed Google News entry for %r: %s", query, exc)
        if entries and not items:
            raise ValueError("Google News returned no usable entries")
        return items


register(GoogleNewsQueryConnector())
