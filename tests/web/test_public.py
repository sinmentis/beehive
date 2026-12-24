import html
import json
import mimetypes
import re
import struct
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from lxml.html import fromstring

from beehive.auth.tokens import sign_session_id
from beehive.channels.product_category import ProductCategory
from beehive.channels.views import (
    MonitorGender,
    MonitorSort,
    TrackerDeadline,
    TrackerStatus,
)
from beehive.connectors.base import RawItem
from beehive.db import app_state
from beehive.db.channels import create_channel
from beehive.db.connection import connect, init_schema
from beehive.db.items import insert_new, mark_read, update_ai_ranking
from beehive.db.sessions import create_session
from beehive.db.sources import create_source, record_fetch_success
from beehive.db.votes import upsert_vote
from beehive.web.app import InsecureSessionSecretError, create_app
from beehive.web.deps import SESSION_COOKIE_NAME
from beehive.web.public import (
    _criteria_toggle_url,
    _monitor_page_url,
    _tracker_page_url,
)
from scripts.set_admin_password import set_admin_password
from starlette.requests import Request


@pytest.fixture
def conn(tmp_path):
    path = str(tmp_path / "test.db")
    c = connect(path)
    init_schema(c)
    return path, c


@pytest.fixture
def client(conn):
    path, _ = conn
    return TestClient(create_app(path))


@pytest.fixture
def db_path(conn):
    path, _ = conn
    return path


@pytest.fixture
def authed_client(db_path, conn):
    _, c = conn
    set_admin_password(db_path, "correct-password")
    create_session(c, "sess1", "csrf1", "2099-01-01T00:00:00")
    client = TestClient(
        create_app(db_path, session_secret="test-secret-at-least-32-characters-long"), follow_redirects=False
    )
    client.cookies.set(SESSION_COOKIE_NAME, sign_session_id("sess1", "test-secret-at-least-32-characters-long"))
    return client


def test_monitor_pagination_url_preserves_monitor_filters():
    page = SimpleNamespace(
        channel_id=6,
        sort=MonitorSort.DISCOUNT,
        pagination=SimpleNamespace(page=1),
        history_pagination=SimpleNamespace(page=3),
        on_sale_only=True,
        min_discount=30,
        vendors=("Arc'teryx", "Patagonia"),
        sources=("example.com/outlet", "second.example/sale"),
        genders=(MonitorGender.WOMEN, MonitorGender.KIDS),
        excluded_vendors=("Teva",),
        excluded_sources=("third.example",),
        excluded_genders=(MonitorGender.UNISEX,),
        categories=(ProductCategory.TOPS, ProductCategory.SHORTS),
        excluded_categories=(ProductCategory.OTHER,),
        search="shell jacket",
        criteria=SimpleNamespace(showing_below_threshold=True),
    )

    url = _monitor_page_url(page, active_page=2)

    assert urlsplit(url).path == "/channels/6"
    assert parse_qs(urlsplit(url).query) == {
        "sort": ["discount"],
        "page": ["2"],
        "history_page": ["3"],
        "on_sale": ["1"],
        "min_discount": ["30"],
        "vendor": ["Arc'teryx", "Patagonia"],
        "source": ["example.com/outlet", "second.example/sale"],
        "gender": ["women", "kids"],
        "not_vendor": ["Teva"],
        "not_source": ["third.example"],
        "not_gender": ["unisex"],
        "type": ["tops", "shorts"],
        "not_type": ["other"],
        "q": ["shell jacket"],
        "show_below": ["1"],
    }


def test_criteria_toggle_url_preserves_repeated_monitor_filters():
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/channels/6",
            "raw_path": b"/channels/6",
            "query_string": (
                b"vendor=Arc%27teryx&vendor=Patagonia"
                b"&source=example.com%2Foutlet&source=second.example%2Fsale"
                b"&gender=women&gender=kids&page=2"
            ),
            "headers": [],
            "client": ("testclient", 50000),
            "server": ("testserver", 443),
        }
    )

    url = _criteria_toggle_url(request, showing_below=False)

    assert parse_qs(urlsplit(url).query) == {
        "vendor": ["Arc'teryx", "Patagonia"],
        "source": ["example.com/outlet", "second.example/sale"],
        "gender": ["women", "kids"],
        "show_below": ["1"],
    }


def test_tracker_pagination_url_preserves_tracker_filters():
    page = SimpleNamespace(
        channel_id=7,
        ending_pagination=SimpleNamespace(page=1),
        upcoming_pagination=SimpleNamespace(page=2),
        history_pagination=SimpleNamespace(page=3),
        search="workshop tools",
        source="All About Auctions",
        category="General Goods",
        status=TrackerStatus.ENDING,
        deadline=TrackerDeadline.DAY,
        minimum_score=80,
        maximum_price=250.0,
        criteria=SimpleNamespace(showing_below_threshold=True),
    )

    url = _tracker_page_url(page, ending_page=2)

    assert urlsplit(url).path == "/channels/7"
    assert parse_qs(urlsplit(url).query) == {
        "ending_page": ["2"],
        "upcoming_page": ["2"],
        "history_page": ["3"],
        "q": ["workshop tools"],
        "source": ["All About Auctions"],
        "category": ["General Goods"],
        "status": ["ending"],
        "deadline": ["day"],
        "min_score": ["80"],
        "max_price": ["250.0"],
        "show_below": ["1"],
    }


def _create_auction_item(c, *, external_id="lot-1", closes_in_hours=2):
    channel = c.execute(
        "SELECT id FROM channels WHERE name = 'Auctions'",
    ).fetchone()
    channel_id = (
        channel["id"]
        if channel is not None
        else create_channel(
            c,
            "Auctions",
            "interesting auction lots",
            kind="tracker",
        )
    )
    source = c.execute(
        """
        SELECT id
        FROM sources
        WHERE channel_id = ? AND type = 'all_about_auctions'
        """,
        (channel_id,),
    ).fetchone()
    source_id = (
        source["id"]
        if source is not None
        else create_source(c, channel_id, "all_about_auctions", {})
    )
    closes_at = datetime.now(timezone.utc) + timedelta(hours=closes_in_hours)
    insert_new(
        c,
        source_id,
        RawItem(
            external_id=external_id,
            title="Vintage camera",
            url="https://auctions.allaboutauctions.co.nz/lot/1",
            raw_metadata={
                "auction_title": "Weekly auction",
                "closing_at": closes_at.isoformat(),
                "currency_code": "NZD",
                "current_bid": 50.0,
            },
        ),
    )
    return c.execute(
        "SELECT id FROM items WHERE external_id = ?",
        (external_id,),
    ).fetchone()[0]


def _story_row(html, item_id):
    """A story's row, as htmx selects it (`#story-{id}`) from the page a post redirects to."""
    match = re.search(rf'<tr class="kb-row[^"]*" id="story-{item_id}".*?</tr>', html, re.DOTALL)
    assert match is not None, f"no row for story {item_id}"
    return match.group(0)


def _section(html, key):
    match = re.search(rf'<section class="chan-sec" id="{key}".*?</section>', html, re.DOTALL)
    assert match is not None, key
    return match.group(0)


def _item_id(c, external_id):
    return c.execute("SELECT id FROM items WHERE external_id = ?", (external_id,)).fetchone()[0]


def _row(html, row_id):
    """A listing or lot by its id (`listing-{id}` or `lot-{id}`): a table row in list view, a
    plate in the gallery."""
    match = re.search(rf'<(tr|li)\b[^>]*\bid="{row_id}"[^>]*>.*?</\1>', html, re.DOTALL)
    assert match is not None, row_id
    return match.group(0)


def _pager(html):
    match = re.search(r'<nav class="pager"[^>]*>(.*?)</nav>', html, re.DOTALL)
    assert match is not None, "no pager"
    return match.group(1)


def _channel_of(c, item_id):
    return c.execute(
        "SELECT sources.channel_id FROM items JOIN sources ON sources.id = items.source_id "
        "WHERE items.id = ?",
        (item_id,),
    ).fetchone()[0]


def _stories(c, source_id, count, *, title, fetched_at="2026-07-05T08:00:00"):
    """`count` stories titled "{title} 0" onwards, all fetched at one moment, so they page in id
    order. 08:00 UTC is 20:00 the same day in Auckland (NZST)."""
    for index in range(count):
        external_id = f"{title}-{index}"
        insert_new(
            c,
            source_id,
            RawItem(external_id=external_id, title=f"{title} {index}", url=f"https://x/{index}"),
        )
        c.execute(
            "UPDATE items SET fetched_at = ? WHERE external_id = ?", (fetched_at, external_id)
        )
    c.commit()


def test_home_desk_gives_each_channel_a_section_with_its_state(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")
    record_fetch_success(c, source_id, "2026-07-09T00:00:00+00:00")

    resp = authed_client.get("/")
    assert resp.status_code == 200
    assert f'<section class="desk-sec" id="desk-{channel_id}"' in resp.text
    assert '<span class="no">1.1</span><span>NZ Finance</span>' in resp.text
    assert '<span class="desk-state nw">1 in 24 hours</span>' in resp.text
    assert '<span class="desk-state nw">1 unread</span>' in resp.text
    assert (
        f'<a class="btn btn-sm" href="/channels/{channel_id}">Open channel'
        '<span class="sr-only">: NZ Finance</span></a>'
    ) in resp.text
    assert "RBNZ 降息" in resp.text


def test_dashboard_renders_fingerprinted_static_assets(client):
    resp = client.get("/")
    assert resp.status_code == 200
    match = re.search(r'href="/static/admin\.css\?v=([0-9a-f]{12})"', resp.text)
    assert match is not None
    assert f'src="/static/beehive.js?v={match.group(1)}"' in resp.text


def test_public_pages_allow_https_listing_images(client):
    response = client.get("/")
    assert "img-src 'self' data: https:" in response.headers["content-security-policy"]


def test_dashboard_shows_unread_count(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="A", url="https://x"))
    insert_new(c, source_id, RawItem(external_id="t2", title="B", url="https://y"))
    update_ai_ranking(c, source_id, "t1", score=90, summary="A", rationale="r")
    update_ai_ranking(c, source_id, "t2", score=80, summary="B", rationale="r")

    resp = authed_client.get("/")
    assert (
        '<span class="toc-n" title="2 unread featured stories">'
        '<span aria-hidden="true">2</span>'
    ) in resp.text


def test_dashboard_renders_with_no_channels(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Start with your first channel" in resp.text
    assert 'class="toc-n"' not in resp.text


def test_create_app_bootstraps_schema_on_fresh_db(tmp_path):
    """Regression test: a freshly-deployed beehive-data.volume has no tables until
    something calls init_schema. create_app must bootstrap the schema itself so a brand
    new DB file (never passed through the conn/init_schema fixture above) still serves a
    working Dashboard instead of crashing with "no such table: channels"."""
    fresh_path = str(tmp_path / "brand_new.db")
    fresh_client = TestClient(create_app(fresh_path))
    resp = fresh_client.get("/")
    assert resp.status_code == 200
    assert "Start with your first channel" in resp.text
    assert " · 0 new</span>" not in resp.text


def test_channel_drilldown_shows_item_with_source_badge_and_link(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1",
            title="Rates fall",
            url="https://reddit.com/r/x/comments/t1",
            raw_metadata={"score": 412, "num_comments": 189},
        ),
    )
    update_ai_ranking(
        c, source_id, "t1", score=91, summary="RBNZ 降息", rationale="匹配利率变化"
    )

    resp = client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    item_id = _item_id(c, "t1")
    row = _story_row(resp.text, item_id)
    # The byline names the subreddit and its engagement.
    assert (
        '<td class="c-src" data-label="Source">'
        "r/PersonalFinanceNZ · 412 upvotes · 189 comments</td>"
    ) in row
    assert '<small class="why">匹配利率变化</small>' in row
    # The summary is the story's one link out; the original title sits beneath it.
    assert (
        f'<a href="/items/{item_id}/open" target="_blank" rel="noopener noreferrer" '
        "data-kb-open>RBNZ 降息"
    ) in row
    assert "<small>Rates fall</small>" in row
    assert resp.text.count(f'href="/items/{item_id}/open"') == 1


def test_channel_drilldown_monitor_channel_hides_vote_widget(conn, authed_client):
    """A monitor Channel's items still render without the vote widget, since voting is an
    editorial "is this interesting" signal that a deterministic monitor item has no use for."""
    _, c = conn
    channel_id = create_channel(
        c, "Arcteryx Outlet", "watch for price drops", kind="monitor"
    )
    source_id = create_source(
        c, channel_id, "shopify_collection",
        {"collection_url": "https://arcteryx.co.nz/collections/outlet"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1", title="Beta jacket $199", url="https://example.com/t1"
        ),
    )

    resp = authed_client.get(f"/channels/{channel_id}", params={"view": "list"})
    assert resp.status_code == 200
    assert "Beta jacket $199" in resp.text
    item_id = _item_id(c, "t1")
    assert f'action="/items/{item_id}/vote"' not in resp.text
    # The Owner rates a listing with relevance feedback instead, in the list view only.
    assert f'<form class="vote" method="post" action="/items/{item_id}/relevance"' in resp.text
    gallery = authed_client.get(f"/channels/{channel_id}", params={"view": "gallery"}).text
    assert f'action="/items/{item_id}/relevance"' not in gallery


def test_monitor_channel_accepts_newest_fetched_sort(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Outlet", "new products", kind="monitor")
    create_source(
        c,
        channel_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet"},
    )

    resp = client.get(f"/channels/{channel_id}?sort=newest")

    assert resp.status_code == 200
    assert '<option value="newest" selected>' in resp.text
    assert "Newest fetched" in resp.text


def test_monitor_channel_appears_in_dashboard_and_channel_nav(conn, client):
    """Monitor Channels are reachable from the home page like editorial Channels, as a chapter
    in the rail and a section on the desk -- they are no longer a URL-only, unlinked page."""
    _, c = conn
    channel_id = create_channel(
        c, "Arcteryx Outlet", "watch for price drops", kind="monitor"
    )
    create_source(
        c, channel_id, "shopify_collection",
        {"collection_url": "https://arcteryx.co.nz/collections/outlet"})

    dashboard_resp = client.get("/")
    assert dashboard_resp.status_code == 200
    assert f'href="/channels/{channel_id}"' in dashboard_resp.text
    assert "Arcteryx Outlet" in dashboard_resp.text
    assert 'aria-label="Arcteryx Outlet,' not in dashboard_resp.text

    drilldown_resp = client.get(f"/channels/{channel_id}")
    assert drilldown_resp.status_code == 200
    assert f'href="/channels/{channel_id}"' in drilldown_resp.text


def test_channel_drilldown_shows_shopify_collection_source_label_and_discount(
    conn, client
):
    _, c = conn
    channel_id = create_channel(
        c, "Arcteryx Outlet", "watch for price drops", kind="monitor"
    )
    source_id = create_source(
        c,
        channel_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet/products.json"},
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="p1:199.00",
            title="Beta Jacket",
            url="https://example.com/products/beta",
            raw_metadata={
                "price": 199.0,
                "compare_at_price": 299.0,
                "on_sale": True,
                "available": True,
                "vendor": "Arc'teryx",
                "product_type": "Jackets",
                "tags": [],
            },
        ),
    )
    update_ai_ranking(
        c, source_id, "p1:199.00", score=91, summary="On sale", rationale="r"
    )

    resp = client.get(f"/channels/{channel_id}", params={"view": "list"})
    assert resp.status_code == 200
    # A store's collection reads as the store itself.
    assert "Sources: example.com</span>" in resp.text
    byline = re.search(r'<span class="lot-where">([^<]*)</span>', resp.text)
    assert byline is not None
    assert byline.group(1) == "Arc&#39;teryx · Jackets · example.com"
    assert '<s class="price-was">299</s>' in resp.text
    assert '<span class="price-off">33% off</span>' in resp.text  # round((299-199)/299*100)


def test_channel_drilldown_shopify_item_not_on_sale_shows_vendor(conn, client):
    _, c = conn
    channel_id = create_channel(
        c, "Arcteryx Outlet", "watch for price drops", kind="monitor"
    )
    source_id = create_source(
        c,
        channel_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet/products.json"},
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="p2:60.00",
            title="Cerium Vest",
            url="https://example.com/products/cerium",
            raw_metadata={
                "price": 60.0,
                "compare_at_price": None,
                "on_sale": False,
                "available": True,
                "vendor": "Arc'teryx",
                "product_type": "Vests",
                "tags": [],
            },
        ),
    )
    update_ai_ranking(
        c, source_id, "p2:60.00", score=40, summary="Regular price", rationale="r"
    )

    resp = client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    assert "Arc&#39;teryx" in resp.text or "Arc'teryx" in resp.text


def test_channel_drilldown_shows_land_sea_collection_source_label_and_discount(
    conn, client
):
    _, c = conn
    channel_id = create_channel(
        c, "Land Sea Sale", "watch for price drops", kind="monitor"
    )
    source_id = create_source(
        c,
        channel_id,
        "land_sea_collection",
        {"collection_url": "https://www.land-sea.co.nz/sale"},
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="1001",
            title="Teva Women's Tirra",
            url="https://www.land-sea.co.nz/product/1001/teva-womens-tirra",
            raw_metadata={
                "price": 152.0,
                "compare_at_price": 189.0,
                "on_sale": True,
                "available": True,
                "vendor": "Teva",
                "product_type": None,
                "tags": [],
            },
        ),
    )
    update_ai_ranking(
        c, source_id, "1001", score=91, summary="On sale", rationale="r"
    )

    resp = client.get(f"/channels/{channel_id}", params={"view": "list"})
    assert resp.status_code == 200
    assert "land-sea.co.nz</span>" in resp.text
    byline = re.search(r'<span class="lot-where">([^<]*)</span>', resp.text)
    assert byline is not None
    assert byline.group(1).startswith("Teva · ")
    assert byline.group(1).endswith("land-sea.co.nz")
    assert '<s class="price-was">189</s>' in resp.text
    assert '<span class="price-off">19% off</span>' in resp.text  # (189-152)/189 is 19.6%, rounded down


def test_channel_drilldown_land_sea_collection_item_not_on_sale_shows_vendor(
    conn, client
):
    _, c = conn
    channel_id = create_channel(
        c, "Land Sea Sale", "watch for price drops", kind="monitor"
    )
    source_id = create_source(
        c,
        channel_id,
        "land_sea_collection",
        {"collection_url": "https://www.land-sea.co.nz/sale"},
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="1002",
            title="Teva Sandal",
            url="https://www.land-sea.co.nz/product/1002/teva-sandal",
            raw_metadata={
                "price": 60.0,
                "compare_at_price": None,
                "on_sale": False,
                "available": True,
                "vendor": "Teva",
                "product_type": None,
                "tags": [],
            },
        ),
    )
    update_ai_ranking(
        c, source_id, "1002", score=40, summary="Regular price", rationale="r"
    )

    resp = client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    assert "Teva" in resp.text


def test_channel_drilldown_gender_filter_accepts_multiple_values(conn, client):
    _, c = conn
    channel_id = create_channel(
        c, "Outdoor Outlet", "watch outdoor products", kind="monitor"
    )
    source_id = create_source(
        c,
        channel_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet"},
    )
    products = (
        ("women", "Women's Rain Jacket", "Jackets", []),
        ("men", "Alpine Shell", "Jackets", ["Mens"]),
        ("kids", "Quest Shell", "Kids Jackets", []),
        ("unisex", "Bird Word Trucker", "Hats", []),
    )
    for external_id, title, product_type, tags in products:
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=title,
                url=f"https://example.com/products/{external_id}",
                raw_metadata={
                    "price": 100.0,
                    "compare_at_price": None,
                    "on_sale": False,
                    "available": True,
                    "vendor": "Example",
                    "product_type": product_type,
                    "tags": tags,
                },
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=80,
            summary="Available",
            rationale="r",
        )

    resp = client.get(
        f"/channels/{channel_id}?gender=women&gender=kids"
    )

    assert resp.status_code == 200
    assert "Women&#39;s Rain Jacket" in resp.text or "Women's Rain Jacket" in resp.text
    assert "Quest Shell" in resp.text
    assert "Alpine Shell" not in resp.text
    assert "Bird Word Trucker" not in resp.text
    assert 'name="gender" value="women" checked' in resp.text
    assert 'name="gender" value="kids" checked' in resp.text


def test_channel_drilldown_shows_all_about_auctions_context(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Auction watch", "Makita tools", kind="tracker")
    source_id = create_source(c, channel_id, "all_about_auctions", {})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="1-LOT",
            title="MAKITA BL CORDLESS HEDGE TRIMMER",
            url="https://auctions.allaboutauctions.co.nz/lots/view/1-LOT/makita-trimmer",
            raw_metadata={
                "available": True,
                "listing_kind": "auction_lot",
                "auction_title": "Timed Online Only General Goods Auction",
                "currency_code": "NZD",
                "current_bid": 500.0,
                "buyer_premium_rate": 0.17,
                "estimated_cost": 585.0,
                "rrp": 1040.0,
                "rrp_excludes_gst": True,
                "estimate_low": 700.0,
                "estimate_high": 900.0,
            },
        ),
    )
    update_ai_ranking(
        c, source_id, "1-LOT", score=91, summary="Strong match", rationale="r"
    )

    resp = client.get(f"/channels/{channel_id}")

    assert resp.status_code == 200
    assert "All About Auctions" in resp.text
    assert "Timed Online Only General Goods Auction" in resp.text
    assert "Current bid: NZD 500" in resp.text
    assert "Est. with 17% premium: NZD 585" in resp.text
    assert "Seller RRP: NZD 1,040 + GST" in resp.text
    assert "Estimate: NZD 700–NZD 900" in resp.text


def test_tracker_category_filter_accepts_blank_optional_numeric_fields(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Auction watch", "Tile auctions", kind="tracker")
    source_id = create_source(c, channel_id, "all_about_auctions", {})
    category = (
        "*MANUKAU* Timed Online Only Auction for Bath n Tile Ltd "
        "(in liquidation) #1"
    )
    for external_id, title, auction_title in (
        ("matching", "Matching tile lot", category),
        ("other", "Other auction lot", "Other auction"),
    ):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=title,
                url=f"https://auctions.allaboutauctions.co.nz/lots/view/{external_id}",
                raw_metadata={
                    "listing_kind": "auction_lot",
                    "auction_title": auction_title,
                    "currency_code": "NZD",
                    "current_bid": 50.0,
                },
            ),
        )

    resp = client.get(
        f"/channels/{channel_id}",
        params={
            "category": category,
            "min_score": "",
            "max_price": "",
        },
    )

    assert resp.status_code == 200
    page = resp.context["page"]
    assert page.category == category
    assert page.minimum_score is None
    assert page.maximum_price is None
    visible_items = (*page.watched, *page.ending_soon, *page.upcoming, *page.history)
    assert [item.title for item in visible_items] == ["Matching tile lot"]


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("min_score", "-1"),
        ("min_score", "101"),
        ("min_score", "invalid"),
        ("max_price", "-0.01"),
        ("max_price", "invalid"),
    ),
)
def test_tracker_numeric_filters_reject_invalid_values(
    conn, client, field, value
):
    _, c = conn
    channel_id = create_channel(c, "Auction watch", "Tile auctions", kind="tracker")

    resp = client.get(f"/channels/{channel_id}", params={field: value})

    assert resp.status_code == 422


def test_channel_drilldown_distinguishes_no_public_auction_bid_from_zero(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Auction watch", "Makita tools", kind="tracker")
    source_id = create_source(c, channel_id, "all_about_auctions", {})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="1-NOBID",
            title="No-bid auction lot",
            url="https://auctions.allaboutauctions.co.nz/lots/view/1-NOBID",
            raw_metadata={
                "listing_kind": "auction_lot",
                "currency_code": "NZD",
                "current_bid": None,
                "buyer_premium_rate": 0.17,
            },
        ),
    )
    update_ai_ranking(
        c, source_id, "1-NOBID", score=80, summary="No-bid lot", rationale="r"
    )

    resp = client.get(f"/channels/{channel_id}")

    assert resp.status_code == 200
    assert "No public bid" in resp.text
    assert "Current bid: NZD 0" not in resp.text


def test_channel_drilldown_shows_google_news_source_label_and_summary(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Tech News", "AI industry news")
    source_id = create_source(c, channel_id, "google_news_query", {"query": "OpenAI"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="g1",
            title="A story",
            url="https://news.google.com/rss/articles/abc?oc=5",
        ),
    )
    update_ai_ranking(c, source_id, "g1", score=91, summary="摘要", rationale="r")

    resp = client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    # Jinja auto-escapes the label's double quotes, so compare against the unescaped HTML.
    assert '"OpenAI"' in html.unescape(resp.text)


def test_channel_drilldown_shows_google_news_item_with_publisher_engagement_label(
    conn, client
):
    _, c = conn
    channel_id = create_channel(c, "Tech News", "AI industry news")
    source_id = create_source(c, channel_id, "google_news_query", {"query": "OpenAI"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="g1",
            title="Apple sues OpenAI - BBC",
            url="https://news.google.com/rss/articles/abc123?oc=5",
            raw_metadata={"source_name": "Reuters"},
        ),
    )
    update_ai_ranking(
        c, source_id, "g1", score=91, summary="苹果起诉OpenAI", rationale="重大科技新闻"
    )

    resp = client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    assert "Reuters" in resp.text
    assert "0 upvotes · 0 comments" not in resp.text


def test_channel_drilldown_google_news_item_with_no_source_name_shows_no_engagement_label(
    conn, client
):
    _, c = conn
    channel_id = create_channel(c, "Tech News", "AI industry news")
    source_id = create_source(c, channel_id, "google_news_query", {"query": "OpenAI"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="g1",
            title="Some story",
            url="https://news.google.com/rss/articles/abc?oc=5",
            raw_metadata={},
        ),
    )
    update_ai_ranking(c, source_id, "g1", score=91, summary="摘要", rationale="r")

    resp = client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    assert "0 upvotes · 0 comments" not in resp.text


def test_channel_drilldown_splits_highlighted_and_folded(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    for i in range(10):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=f"t{i}",
                title=f"Item {i}",
                url=f"https://x/{i}",
                raw_metadata={},
            ),
        )
        update_ai_ranking(
            c, source_id, f"t{i}", score=100 - i, summary=f"summary {i}", rationale="r"
        )

    resp = client.get(f"/channels/{channel_id}")
    assert "summary 0" in resp.text  # rank 0 is in the highlighted tier
    assert (
        "summary 9" in resp.text
    )  # rank 9 is folded but still rendered as a one-liner


def test_channel_drilldown_uses_configured_highlight_count(conn, client):
    _, c = conn
    channel_id = create_channel(
        c,
        "NZ Finance",
        "economic news",
        highlight_count=2,
    )
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for i in range(3):
        insert_new(
            c,
            source_id,
            RawItem(external_id=f"t{i}", title=f"Item {i}", url=f"https://x/{i}"),
        )
        update_ai_ranking(
            c,
            source_id,
            f"t{i}",
            score=100 - i,
            summary=f"summary {i}",
            rationale="r",
        )

    resp = client.get(f"/channels/{channel_id}")

    assert len(resp.context["page"].highlighted) == 2
    assert len(resp.context["page"].folded) == 1


def test_editorial_channel_paginates_folded_items_and_preserves_search(conn, client):
    _, c = conn
    channel_id = create_channel(
        c,
        "NZ Finance",
        "economic news",
        highlight_count=1,
        minimum_score=0,
    )
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for index in range(27):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=f"rates-{index}",
                title=f"Rates {index}",
                url=f"https://x/{index}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            f"rates-{index}",
            score=100 - index,
            summary=f"Rates summary {index}",
            rationale="r",
        )

    first = client.get(f"/channels/{channel_id}?q=Rates")
    second = client.get(f"/channels/{channel_id}?q=Rates&page=2")

    assert first.status_code == 200
    assert len(first.context["page"].highlighted) == 1
    assert len(first.context["page"].folded) == 24
    assert f"/channels/{channel_id}?q=Rates&amp;page=2" in first.text
    assert second.context["page"].highlighted == ()
    assert len(second.context["page"].folded) == 2
    assert "Rates summary 0" not in second.text


def test_editorial_page_emptied_by_a_read_keeps_its_section_and_pager(conn, authed_client):
    """Reading the last unread story on a later page leaves that page empty. It keeps its
    section, saying so, with the pager back to the stories before it."""
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news", highlight_count=1)
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    # One highlight and 24 folded stories fill page 1, which leaves the lowest-scored for page 2.
    for index in range(26):
        insert_new(
            c, source_id, RawItem(external_id=f"t{index}", title=f"Item {index}", url="https://x")
        )
        update_ai_ranking(
            c, source_id, f"t{index}", score=100 - index, summary=f"Summary {index}", rationale="r"
        )
    page_two = f"/channels/{channel_id}?page=2"
    assert _story_row(authed_client.get(page_two).text, _item_id(c, "t25"))

    marked = authed_client.post(
        f"/items/{_item_id(c, 't25')}/read-state",
        data={"csrf_token": "csrf1", "is_read": "1", "next_url": page_two},
    )
    target = urlsplit(marked.headers["location"])
    assert target.path == f"/channels/{channel_id}"
    assert parse_qs(target.query)["page"] == ["2"]
    assert parse_qs(target.query)["reading_action"]
    response = authed_client.get(page_two)

    assert response.status_code == 200
    more = _section(response.text, "more")
    assert "Nothing is left on this page." in more
    assert '<tr class="kb-row' not in more
    assert f'<a class="btn btn-sm" href="/channels/{channel_id}">Previous</a>' in _pager(more)
    assert '<a href="#more">' in response.text


def test_editorial_page_past_the_end_links_back_to_the_last_page_with_stories(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news", highlight_count=1)
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    # One highlight, then 25 folded stories: 24 on page 1 and the last one on page 2.
    _stories(
        c, source_id, 26, title="Rates",
        fetched_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    )

    response = client.get(f"/channels/{channel_id}?page=5")

    assert response.status_code == 200
    more = _section(response.text, "more")
    assert "Nothing is left on this page." in more
    pager = _pager(more)
    # "Previous" skips the empty pages in between, and the pager counts the pages there are.
    assert f'<a class="btn btn-sm" href="/channels/{channel_id}?page=2">Previous</a>' in pager
    assert "<span>Page 5 of 2</span>" in pager


def test_editorial_read_toggle_swaps_the_mark_all_slot_but_not_the_search_form(
    conn, authed_client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x"))
    item_id = _item_id(c, "t1")

    page = authed_client.get(f"/channels/{channel_id}").text
    toggle = re.search(r'hx-select-oob="([^"]*)"', _story_row(page, item_id))
    assert toggle is not None
    swapped = toggle.group(1).split(",")

    # A toggle updates the mark-all form out of band, and every element it names is on the page.
    assert "#chan-mark-all" in swapped
    for selector in swapped:
        assert f'id="{selector.removeprefix("#")}"' in page, selector
    slot = re.search(r'<div class="swap-slot" id="chan-mark-all">(.*?)</div>', page, re.DOTALL)
    assert slot is not None
    assert f'action="/channels/{channel_id}/mark-all-read"' in slot.group(1)
    # The search form sits outside the slot, so a toggle leaves what is typed in it alone.
    assert 'id="channel-search"' in page
    assert 'id="channel-search"' not in slot.group(1)
    assert 'id="chan-actions"' not in page

    # With nothing left to mark read, the empty slot stays for a later toggle to fill.
    authed_client.post(
        f"/items/{item_id}/read-state", data={"csrf_token": "csrf1", "is_read": "1"}
    )
    emptied = authed_client.get(f"/channels/{channel_id}?show_read=1").text
    assert re.search(r'<div class="swap-slot" id="chan-mark-all">\s*</div>', emptied)


def test_channel_drilldown_hides_items_below_configured_minimum_score(conn, client):
    _, c = conn
    channel_id = create_channel(
        c,
        "NZ Finance",
        "economic news",
        minimum_score=80,
    )
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, score in (("low", 79), ("high", 80)):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=external_id,
                url=f"https://x/{external_id}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=score,
            summary=f"{external_id} summary",
            rationale="r",
        )

    resp = client.get(f"/channels/{channel_id}")

    assert "high summary" in resp.text
    assert "low summary" not in resp.text


def test_owner_can_explain_and_show_items_below_channel_threshold(
    conn, authed_client
):
    _, c = conn
    channel_id = create_channel(
        c,
        "NZ Finance",
        "economic news",
        minimum_score=80,
    )
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, score in (("low", 79), ("high", 80)):
        insert_new(
            c,
            source_id,
            RawItem(external_id=external_id, title=external_id, url="https://x"),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=score,
            summary=f"{external_id} summary",
            rationale="r",
        )

    filtered = authed_client.get(f"/channels/{channel_id}")
    expanded = authed_client.get(f"/channels/{channel_id}?show_below=1")

    assert "1 of 2 collected items match" in filtered.text
    assert "Show 1 below threshold" in filtered.text
    assert "low summary" not in filtered.text
    assert "low summary" in expanded.text
    assert "Apply threshold" in expanded.text


def test_channel_drilldown_folded_item_links_to_the_original_post_in_a_new_tab(
    conn, client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    for i in range(10):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=f"t{i}",
                title=f"Item {i}",
                url=f"https://reddit.com/{i}",
                raw_metadata={},
            ),
        )
        update_ai_ranking(
            c, source_id, f"t{i}", score=100 - i, summary=f"summary {i}", rationale="r"
        )

    resp = client.get(f"/channels/{channel_id}")
    # Rank 9 (score 91) is in the folded tier because the default Channel setting caps highlights
    # at the top 8. Its summary text must link out to the original post like every other post's
    # title/summary does since sub-project B, not stay plain unlinked text.
    item_id = c.execute("SELECT id FROM items WHERE external_id='t9'").fetchone()[0]
    assert (
        f'href="/items/{item_id}/open" target="_blank" rel="noopener noreferrer"'
        in resp.text
    )


def test_folded_items_show_vote_controls_only_to_owner(conn, client, authed_client):
    _, c = conn
    channel_id = create_channel(
        c,
        "NZ Finance",
        "economic news",
        highlight_count=1,
    )
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for index in range(2):
        external_id = f"t{index}"
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id, title=external_id, url=f"https://x/{index}"
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=90 - index,
            summary=f"summary {index}",
            rationale="r",
        )
    folded_id = c.execute("SELECT id FROM items WHERE external_id = 't1'").fetchone()[0]

    anonymous_response = client.get(f"/channels/{channel_id}")
    owner_response = authed_client.get(f"/channels/{channel_id}")

    # The folded story is a row in the "more" section for both readers.
    anonymous_row = _story_row(_section(anonymous_response.text, "more"), folded_id)
    owner_row = _story_row(_section(owner_response.text, "more"), folded_id)
    assert '<form class="vote"' not in anonymous_row
    assert "/vote" not in anonymous_response.text
    # The Owner's toggles post back to this page and swap just this row in from it.
    assert f'<form class="vote" method="post" action="/items/{folded_id}/vote"' in owner_row
    assert f'hx-target="#story-{folded_id}" hx-select="#story-{folded_id}"' in owner_row
    assert f'<input type="hidden" name="next_url" value="/channels/{channel_id}">' in owner_row


def test_folded_vote_redirects_back_and_persists(
    conn,
    authed_client,
    db_path,
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news", highlight_count=1)
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, score in (("t0", 90), ("t1", 70)):
        insert_new(c, source_id, RawItem(external_id=external_id, title="Signal", url="https://x"))
        update_ai_ranking(
            c, source_id, external_id, score=score, summary=f"{external_id} summary", rationale="r"
        )
    item_id = _item_id(c, "t1")

    response = authed_client.post(
        f"/items/{item_id}/vote",
        data={"value": "1", "csrf_token": "csrf1", "next_url": f"/channels/{channel_id}"},
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/channels/{channel_id}"
    page = authed_client.get(response.headers["location"])
    row = _story_row(_section(page.text, "more"), item_id)
    assert 'name="value" value="1" aria-pressed="true"' in row
    assert 'name="value" value="-1" aria-pressed="false"' in row
    conn2 = connect(db_path)
    assert (
        conn2.execute(
            "SELECT value FROM votes WHERE item_id = ?",
            (item_id,),
        ).fetchone()["value"]
        == 1
    )


def test_channel_drilldown_folded_google_news_item_shows_publisher_not_zero_score(
    conn, client
):
    _, c = conn
    channel_id = create_channel(c, "Tech News", "AI industry news")
    source_id = create_source(c, channel_id, "google_news_query", {"query": "OpenAI"})
    for i in range(10):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=f"g{i}",
                title=f"Story {i}",
                url=f"https://news.google.com/rss/articles/{i}?oc=5",
                raw_metadata={"source_name": "Reuters"} if i == 9 else {},
            ),
        )
        update_ai_ranking(
            c, source_id, f"g{i}", score=100 - i, summary=f"summary {i}", rationale="r"
        )

    resp = client.get(f"/channels/{channel_id}")
    # Rank 9 (score 91) lands in the folded tier because the default Channel setting caps highlights
    # at 8. A Google News item has no "score", so the folded tier must render its publisher via
    # item.engagement_label, never the old hardcoded, meaningless "(0 upvotes)".
    assert resp.status_code == 200
    assert "Reuters" in resp.text
    assert "(0 upvotes)" not in resp.text


def test_channel_drilldown_shows_hackernews_feed_label_summary_and_engagement(
    conn, client
):
    _, c = conn
    channel_id = create_channel(c, "Tech", "developer news")
    source_id = create_source(c, channel_id, "hackernews_stories", {"feed": "top"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="48888193",
            title="A useful story",
            url="https://example.com/story",
            raw_metadata={"score": 321, "num_comments": 87, "hn_id": 48888193},
        ),
    )
    update_ai_ranking(
        c, source_id, "48888193", score=91, summary="中文摘要", rationale="重要"
    )

    resp = client.get(f"/channels/{channel_id}")

    assert resp.status_code == 200
    assert "HN · Top" in resp.text
    assert "Sources: HN · Top" in resp.text
    assert "321 points · 87 comments" in resp.text


def test_channel_drilldown_shows_unknown_hackernews_feed_after_prefix(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Tech", "developer news")
    source_id = create_source(
        c, channel_id, "hackernews_stories", {"feed": "front_page"}
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="99",
            title="Unknown feed story",
            url="https://example.com/unknown",
            raw_metadata={"score": 10, "num_comments": 2, "hn_id": 99},
        ),
    )
    update_ai_ranking(c, source_id, "99", score=80, summary="摘要", rationale="重要")

    resp = client.get(f"/channels/{channel_id}")

    assert resp.status_code == 200
    assert "HN · front_page" in resp.text
    assert "hackernews_stories" not in resp.text


def test_channel_drilldown_shows_hackernews_query_label(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Tech", "developer news")
    source_id = create_source(
        c,
        channel_id,
        "hackernews_query",
        {"query": "local-first", "sort": "recent"},
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="42",
            title="Query result",
            url="https://example.com/result",
            raw_metadata={"score": 55, "num_comments": 12, "hn_id": 42},
        ),
    )
    update_ai_ranking(c, source_id, "42", score=90, summary="摘要", rationale="匹配")

    resp = client.get(f"/channels/{channel_id}")

    assert "HN search · local-first" in resp.text
    assert "55 points · 12 comments" in resp.text


def test_folded_hackernews_item_keeps_point_and_comment_engagement(conn, client):
    _, c = conn
    channel_id = create_channel(c, "Tech", "developer news")
    source_id = create_source(c, channel_id, "hackernews_stories", {"feed": "best"})
    for index in range(10):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=str(index),
                title=f"Story {index}",
                url=f"https://example.com/{index}",
                raw_metadata={
                    "score": 55 if index == 9 else index,
                    "num_comments": 12 if index == 9 else index,
                },
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            str(index),
            score=100 - index,
            summary=f"summary {index}",
            rationale="r",
        )

    resp = client.get(f"/channels/{channel_id}")

    assert "summary 9" in resp.text
    assert "55 points · 12 comments" in resp.text


def test_channel_drilldown_shows_unread_count_and_source_summary(
    conn, authed_client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=91, summary="RBNZ 降息", rationale="r")

    resp = authed_client.get(f"/channels/{channel_id}")
    meta = re.search(r'<p class="adm-meta" id="chan-meta">(.*?)</p>', resp.text, re.DOTALL)
    assert meta is not None
    assert '<span class="nw">1 unread</span>' in meta.group(1)
    assert '<p class="adm-meta chan-sources">Sources: r/PersonalFinanceNZ</p>' in resp.text


def test_channel_drilldown_404_for_missing_channel(client):
    resp = client.get("/channels/999")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Channel not found"}


@pytest.mark.parametrize("path", ["/channels", "/channels/"])
def test_channel_index_redirects_to_the_home_desk(client, path):
    # There is no Channel index page: the home page's desk lists every Channel.
    resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/"


def test_unknown_route_uses_branded_not_found_page(client):
    resp = client.get("/this-route-does-not-exist")
    assert resp.status_code == 404
    assert "Page not found" in resp.text
    assert 'href="/"' in resp.text


def test_create_app_reads_session_secret_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "env-secret-at-least-32-characters-long")
    fresh_app = create_app(str(tmp_path / "t.db"))
    assert fresh_app.state.session_secret == "env-secret-at-least-32-characters-long"


def test_create_app_accepts_explicit_session_secret_override(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "env-secret-at-least-32-characters-long")
    fresh_app = create_app(
        str(tmp_path / "t2.db"), session_secret="explicit-secret-at-least-32-chars-long")
    assert fresh_app.state.session_secret == "explicit-secret-at-least-32-chars-long"


@pytest.mark.parametrize("secret", ["", "   ", "too-short", "x" * 31])
def test_create_app_refuses_to_start_without_a_usable_session_secret(
    tmp_path, monkeypatch, secret
):
    """An empty secret is not a degraded mode: `sign_session_id` HMACs with an empty key, so
    anyone can mint a valid-looking admin cookie. Failing at startup is the only safe outcome."""
    monkeypatch.setenv("SESSION_SECRET", secret)
    with pytest.raises(InsecureSessionSecretError):
        create_app(str(tmp_path / "insecure.db"))


def test_create_app_refuses_a_short_explicit_session_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    with pytest.raises(InsecureSessionSecretError):
        create_app(str(tmp_path / "insecure2.db"), session_secret="short")


def test_response_includes_security_headers(client):
    resp = client.get("/")
    assert "script-src 'self'" in resp.headers["content-security-policy"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["cache-control"] == "private, no-store"
    assert "cookie" in {
        value.strip().lower() for value in resp.headers["vary"].split(",")
    }


@pytest.mark.parametrize("accept", ["text/html", "application/json"])
def test_an_unhandled_error_response_still_carries_the_security_headers(
    db_path, accept, caplog
):
    """Starlette serves a 500 from ServerErrorMiddleware, which wraps the middleware stack from
    the OUTSIDE -- so the response never passes back through _SecurityHeadersMiddleware. The
    error page used to ship with no CSP, no nosniff, and no `Cache-Control: private, no-store`
    on an HTML page a shared cache was then free to store."""
    app = create_app(db_path)

    @app.get("/boom-for-test")
    def boom():
        raise RuntimeError("kaboom")

    error_client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level("CRITICAL"):
        resp = error_client.get("/boom-for-test", headers={"accept": accept})

    assert resp.status_code == 500
    assert "script-src 'self'" in resp.headers["content-security-policy"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["x-robots-tag"] == "noindex, nofollow"
    assert resp.headers["cache-control"] == "private, no-store"


def test_response_disallows_search_indexing(client):
    resp = client.get("/")
    assert resp.headers["x-robots-tag"] == "noindex, nofollow"
    assert '<meta name="robots" content="noindex, nofollow">' in resp.text
    assert (
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        in resp.text
    )


def test_reading_pages_carry_share_metadata_for_link_previews(client):
    """Out of search results, but a shared link still unfurls: the card image is an absolute URL
    on the host the visitor used, with the scheme the TLS-terminating proxy reports."""
    resp = client.get(
    "/archive", headers={"x-forwarded-proto": "https", "host": "news.example.org"}
    )

    assert '<meta property="og:site_name" content="Beehive">' in resp.text
    assert '<meta property="og:type" content="website">' in resp.text
    assert (
    '<meta property="og:description" content="Beehive turns scattered sources into a '
    'handful of signals worth your attention.">'
    ) in resp.text
    assert re.search(
    r'<meta property="og:image" content="https://news\.example\.org/static/social-card\.png'
    r'\?v=[0-9a-f]{12}">',
    resp.text,
    )
    assert '<meta name="twitter:card" content="summary_large_image">' in resp.text


def test_share_image_takes_only_an_http_or_https_forwarded_scheme(client):
    resp = client.get("/", headers={"x-forwarded-proto": "javascript"})
    assert 'content="http://testserver/static/social-card.png?v=' in resp.text


def test_share_card_and_touch_icon_are_served_at_their_declared_sizes(client):
    page = client.get("/").text
    assert '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png?v=' in page
    assert '<meta property="og:image:width" content="1200">' in page
    assert '<meta property="og:image:height" content="630">' in page
    sizes = {"/static/social-card.png": (1200, 630), "/static/apple-touch-icon.png": (180, 180)}
    for path, size in sizes.items():
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        # A PNG's IHDR chunk holds its width and height right after the signature.
        assert struct.unpack(">II", resp.content[16:24]) == size, path


def test_channel_drilldown_link_has_noopener_and_validated_scheme(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c,
        source_id,
        RawItem(external_id="t1", title="Rates fall", url="javascript:alert(1)"),
    )
    update_ai_ranking(c, source_id, "t1", score=91, summary="s", rationale="r")

    resp = client.get(f"/channels/{channel_id}")
    assert 'rel="noopener noreferrer"' in resp.text
    assert "javascript:alert" not in resp.text


def test_static_htmx_file_is_served(client):
    resp = client.get("/static/htmx.min.js")
    assert resp.status_code == 200
    assert "htmx" in resp.text.lower()


def test_self_hosted_font_is_served_as_woff2_without_system_mime_types(tmp_path, monkeypatch):
    # Python's own table, without the /etc/mime.types the slim container image lacks.
    monkeypatch.setattr(mimetypes, "_db", mimetypes.MimeTypes())
    app = create_app(str(tmp_path / "fonts.db"), session_secret="s" * 32)

    resp = TestClient(app).get("/static/fonts/archivo-latin.woff2")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "font/woff2"


def test_csp_allows_self_hosted_scripts(client):
    resp = client.get("/")
    assert "script-src 'self'" in resp.headers["content-security-policy"]
    assert "script-src 'none'" not in resp.headers["content-security-policy"]


def test_drilldown_shows_interactive_vote_buttons_when_authenticated(
    conn, authed_client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=91, summary="s", rationale="r")

    resp = authed_client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    assert "hx-post=" in resp.text
    assert "csrf_token" in resp.text
    assert "/static/htmx.min.js" in resp.text


def test_drilldown_shows_static_vote_state_when_anonymous(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id in ("t1", "t2"):
        insert_new(
            c, source_id, RawItem(external_id=external_id, title="Rates fall", url="https://x")
        )
        update_ai_ranking(c, source_id, external_id, score=91, summary="s", rationale="r")
    item_id = _item_id(c, "t1")
    down_id = _item_id(c, "t2")
    upsert_vote(c, item_id, 1)
    upsert_vote(c, down_id, -1)

    resp = client.get(f"/channels/{channel_id}")
    assert resp.status_code == 200
    assert "hx-post=" not in resp.text
    assert '<form class="vote"' not in resp.text
    assert '<span class="st">Relevant</span>' in _story_row(resp.text, item_id)
    assert '<span class="st st-never">Not relevant</span>' in _story_row(resp.text, down_id)


def test_vote_controls_restore_focus_and_announce_status(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=91, summary="s", rationale="r")
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = authed_client.get(f"/channels/{channel_id}")

    row = _story_row(resp.text, item_id)
    assert f'<form class="vote" method="post" action="/items/{item_id}/vote"' in row
    assert f'data-focus-key="vote-{item_id}-up"' in row
    assert f'data-focus-key="vote-{item_id}-down"' in row
    assert f'data-focus-key="reason-{item_id}"' not in row
    assert row.count('aria-pressed="false"') == 2
    assert 'data-feedback-message="Marked this item as useful"' in row
    assert 'data-feedback-message="Marked this item as not relevant"' in row
    assert '<p id="feedback-status" class="sr-only" role="status" aria-live="polite"></p>' in (
        resp.text
    )
    assert '<script src="/static/beehive.js?v=' in resp.text


def test_drilldown_hides_vote_reason_when_anonymous(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=91, summary="s", rationale="r")
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]
    upsert_vote(c, item_id, -1, "this is a private reason nobody else should see")

    resp = client.get(f"/channels/{channel_id}")
    assert "this is a private reason nobody else should see" not in resp.text


def test_vote_route_requires_session(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="T", url="https://x"))
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = client.post(
        f"/items/{item_id}/vote",
        data={"value": "1", "csrf_token": "x"},
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_vote_route_rejects_monitor_item(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "Outlet", "deals", kind="monitor")
    source_id = create_source(
        c,
        channel_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet"},
    )
    insert_new(
        c,
        source_id,
        RawItem(external_id="product-1", title="Listing", url="https://example.com/p"),
    )
    item_id = c.execute(
        "SELECT id FROM items WHERE external_id = 'product-1'"
    ).fetchone()[0]

    response = authed_client.post(
        f"/items/{item_id}/vote",
        data={"value": "1", "csrf_token": "csrf1"},
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": "This action is only available for Editorial items"
    }
    assert c.execute("SELECT 1 FROM votes WHERE item_id = ?", (item_id,)).fetchone() is None


def test_vote_route_casts_upvote_and_redirects_to_the_channel(conn, authed_client, db_path):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = authed_client.post(
        f"/items/{item_id}/vote", data={"value": "1", "csrf_token": "csrf1"}
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/channels/{channel_id}"

    conn2 = connect(db_path)
    vote = conn2.execute("SELECT * FROM votes WHERE item_id=?", (item_id,)).fetchone()
    assert vote["value"] == 1
    # The page it redirects to carries the row htmx swaps in, with the up vote pressed.
    row = _story_row(authed_client.get(resp.headers["location"]).text, item_id)
    assert 'name="value" value="1" aria-pressed="true"' in row
    assert 'name="value" value="-1" aria-pressed="false"' in row


def test_vote_route_clicking_same_polarity_again_unvotes(conn, authed_client, db_path):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    first = authed_client.post(
        f"/items/{item_id}/vote", data={"value": "1", "csrf_token": "csrf1"}
    )
    assert first.status_code == 303
    resp = authed_client.post(
        f"/items/{item_id}/vote", data={"value": "1", "csrf_token": "csrf1"}
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/channels/{channel_id}"

    conn2 = connect(db_path)
    assert (
        conn2.execute("SELECT * FROM votes WHERE item_id=?", (item_id,)).fetchone()
        is None
    )
    row = _story_row(authed_client.get(resp.headers["location"]).text, item_id)
    assert 'aria-pressed="true"' not in row


def test_vote_route_reason_update_keeps_polarity(conn, authed_client, db_path):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    authed_client.post(
        f"/items/{item_id}/vote", data={"value": "-1", "csrf_token": "csrf1"}
    )
    resp = authed_client.post(
        f"/items/{item_id}/vote",
        data={"value": "-1", "reason": "too niche", "csrf_token": "csrf1"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/channels/{channel_id}?keep={item_id}"

    conn2 = connect(db_path)
    vote = conn2.execute("SELECT * FROM votes WHERE item_id=?", (item_id,)).fetchone()
    assert vote["value"] == -1
    assert vote["reason"] == "too niche"
    # The down vote stays pressed and its reason form shows the saved note.
    row = _story_row(authed_client.get(resp.headers["location"]).text, item_id)
    assert 'name="value" value="-1" aria-pressed="true"' in row
    assert (
        f'<input class="inp inp-grow" id="reason-{item_id}" type="text" name="reason" '
        'value="too niche"'
    ) in row


def test_vote_route_redirects_to_a_safe_next_url_or_the_items_channel(conn, authed_client):
    _, c = conn
    other_id = create_channel(c, "Other", "profile")
    channel_id = create_channel(c, "NZ Finance", "economic news")
    assert other_id != channel_id
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x"))
    item_id = _item_id(c, "t1")

    # The page the vote came from, with its filters, so htmx can select the row from it.
    back = f"/channels/{channel_id}?show_read=1&q=Rates&page=2"
    resp = authed_client.post(
        f"/items/{item_id}/vote",
        data={"value": "1", "csrf_token": "csrf1", "next_url": back},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == back

    # A missing or unsafe return URL falls back to the story's own Channel, and the old
    # fragment fields change nothing.
    for extra in (
        {},
        {"next_url": "https://evil.example/"},
        {"next_url": "//evil.example/"},
        {"next_url": "javascript:alert(1)"},
        {"origin": "folded", "editorial_page": "3", "editorial_show_read": "true"},
    ):
        resp = authed_client.post(
            f"/items/{item_id}/vote", data={"value": "1", "csrf_token": "csrf1", **extra}
        )
        assert resp.status_code == 303, extra
        assert resp.headers["location"] == f"/channels/{channel_id}", extra


@pytest.mark.parametrize(
    "next_url", ["/\\evil.example/", "/\\/evil.example/", "/channels/1\\..\\admin"]
)
def test_vote_route_rejects_a_return_url_with_a_backslash(conn, authed_client, next_url):
    # Browsers read a backslash as a slash, so "/\evil.example" would leave the site like
    # "//evil.example" does.
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x"))

    resp = authed_client.post(
        f"/items/{_item_id(c, 't1')}/vote",
        data={"value": "1", "csrf_token": "csrf1", "next_url": next_url},
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/channels/{channel_id}"


def test_vote_route_rejects_wrong_csrf(conn, authed_client, db_path):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="T", url="https://x"))
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = authed_client.post(
        f"/items/{item_id}/vote", data={"value": "1", "csrf_token": "wrong"}
    )
    assert resp.status_code == 403

    conn2 = connect(db_path)
    assert (
        conn2.execute("SELECT * FROM votes WHERE item_id=?", (item_id,)).fetchone()
        is None
    )


def test_viewing_drilldown_as_owner_does_not_implicitly_mark_items_read(
    conn, authed_client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=91, summary="s", rationale="r")

    first = authed_client.get(f"/channels/{channel_id}")
    second = authed_client.get(f"/channels/{channel_id}")

    for response in (first, second):
        meta = re.search(r'<p class="adm-meta" id="chan-meta">(.*?)</p>', response.text, re.DOTALL)
        assert meta is not None
        assert '<span class="nw">1 unread</span>' in meta.group(1)
    item = c.execute("SELECT is_read FROM items WHERE external_id='t1'").fetchone()
    assert item["is_read"] == 0


def test_viewing_drilldown_anonymously_does_not_mark_items_read(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=91, summary="s", rationale="r")

    client.get(f"/channels/{channel_id}")
    client.get(f"/channels/{channel_id}")  # visiting twice as an anonymous reader

    item = c.execute("SELECT is_read FROM items WHERE external_id='t1'").fetchone()
    assert item["is_read"] == 0


@pytest.mark.parametrize(
    ("kind", "source_type", "config"),
    [
        (
            "monitor",
            "shopify_collection",
            {"collection_url": "https://example.com/collections/outlet"},
        ),
        ("tracker", "all_about_auctions", {}),
    ],
)
def test_viewing_snapshot_channel_as_owner_does_not_mark_items_read(
    conn, authed_client, kind, source_type, config
):
    _, c = conn
    channel_id = create_channel(c, f"{kind} Channel", "profile", kind=kind)
    source_id = create_source(c, channel_id, source_type, config)
    insert_new(
        c,
        source_id,
        RawItem(
            external_id=f"{kind}-item",
            title="Listing",
            url="https://example.com/listing",
        ),
    )

    response = authed_client.get(f"/channels/{channel_id}")

    assert response.status_code == 200
    item = c.execute(
        "SELECT is_read FROM items WHERE external_id = ?", (f"{kind}-item",)
    ).fetchone()
    assert item["is_read"] == 0


def test_mark_all_read_route_marks_channel_and_redirects(conn, authed_client, db_path):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="T", url="https://x"))

    resp = authed_client.post(
        f"/channels/{channel_id}/mark-all-read", data={"csrf_token": "csrf1"}
    )
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith(f"/channels/{channel_id}?read_batch=")

    conn2 = connect(db_path)
    item = conn2.execute("SELECT is_read FROM items WHERE external_id='t1'").fetchone()
    assert item["is_read"] == 1

    # The page it returns to says what it did and offers to take it back.
    page = authed_client.get(location).text
    assert "Marked 1 story as read." in page
    token = re.search(r'name="token" value="([^"]+)"', page).group(1)
    assert f'name="next_url" value="/channels/{channel_id}"' in page

    undone = authed_client.post(
        "/read-batches/undo",
        data={"csrf_token": "csrf1", "token": token, "next_url": f"/channels/{channel_id}"},
    )
    assert undone.status_code == 303
    assert undone.headers["location"] == f"/channels/{channel_id}"
    item = conn2.execute("SELECT is_read FROM items WHERE external_id='t1'").fetchone()
    assert item["is_read"] == 0
    # An undone batch is gone: the offer disappears and a second undo changes nothing.
    assert "Marked 1 story as read." not in authed_client.get(location).text
    mark_read(conn2, _item_id(conn2, "t1"))
    authed_client.post(
        "/read-batches/undo",
        data={"csrf_token": "csrf1", "token": token, "next_url": f"/channels/{channel_id}"},
    )
    item = conn2.execute("SELECT is_read FROM items WHERE external_id='t1'").fetchone()
    assert item["is_read"] == 1


def test_mark_all_read_route_rejects_snapshot_channel(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "Outlet", "deals", kind="monitor")

    response = authed_client.post(
        f"/channels/{channel_id}/mark-all-read",
        data={"csrf_token": "csrf1"},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "This Channel does not use read state"}


def test_mark_all_read_route_requires_session(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    resp = client.post(
        f"/channels/{channel_id}/mark-all-read",
        data={"csrf_token": "x"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == (
        "/admin/login?next=%2Fadmin%2F%3Freauth%3D1"
    )


def test_owner_can_mark_editorial_item_read_and_unread(conn, authed_client, db_path):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="T", url="https://x"))
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    marked = authed_client.post(
        f"/items/{item_id}/read-state",
        data={
            "csrf_token": "csrf1",
            "is_read": "true",
            "next_url": f"/channels/{channel_id}",
        },
    )
    assert marked.status_code == 303
    assert urlsplit(marked.headers["location"]).path == f"/channels/{channel_id}"
    assert parse_qs(urlsplit(marked.headers["location"]).query)["reading_action"]

    unmarked = authed_client.post(
        f"/items/{item_id}/read-state",
        data={
            "csrf_token": "csrf1",
            "is_read": "false",
            "next_url": "/archive",
        },
    )
    assert unmarked.status_code == 303
    assert urlsplit(unmarked.headers["location"]).path == "/archive"
    assert parse_qs(urlsplit(unmarked.headers["location"]).query)["reading_action"]

    conn2 = connect(db_path)
    assert conn2.execute(
        "SELECT is_read FROM items WHERE id = ?", (item_id,)
    ).fetchone()["is_read"] == 0


def test_read_state_route_rejects_snapshot_item(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "Outlet", "deals", kind="monitor")
    source_id = create_source(
        c,
        channel_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet"},
    )
    insert_new(c, source_id, RawItem(external_id="p1", title="Product", url="https://x"))
    item_id = c.execute("SELECT id FROM items WHERE external_id='p1'").fetchone()[0]

    response = authed_client.post(
        f"/items/{item_id}/read-state",
        data={"csrf_token": "csrf1", "is_read": "true"},
    )

    assert response.status_code == 422


def test_read_state_route_requires_owner(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="T", url="https://x"))
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    response = client.post(
        f"/items/{item_id}/read-state",
        data={"csrf_token": "x", "is_read": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == (
        "/admin/login?next=%2Fadmin%2F%3Freauth%3D1"
    )


def test_archive_shows_items_across_channels_grouped_by_day(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    other_id = create_channel(c, "Tech", "developer news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    other_source_id = create_source(c, other_id, "reddit_subreddit", {"subreddit": "y"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    insert_new(
        c, other_source_id, RawItem(external_id="t2", title="Chips ship", url="https://y")
    )
    # 08:00 UTC is 20:00 the same day in Auckland (NZST).
    c.execute(
        "UPDATE items SET fetched_at = '2026-07-05T08:00:00' WHERE external_id='t1'"
    )
    c.execute(
        "UPDATE items SET fetched_at = '2026-07-04T08:00:00' WHERE external_id='t2'"
    )
    c.commit()

    resp = client.get("/archive")
    assert resp.status_code == 200
    # Newest day first, each day a section numbered under the Archive's chapter, with its count,
    # over its stories, each story naming its Channel.
    newer = _section(resp.text, "day-2026-07-05")
    older = _section(resp.text, "day-2026-07-04")
    assert (
        '<h2 id="day-2026-07-05-h"><span class="no">4.1</span><span>'
        '<time datetime="2026-07-05">2026-07-05</time> Sunday</span>'
    ) in newer
    assert '<span class="no">4.2</span>' in older
    assert '<span class="desk-state nw">1 story</span>' in newer
    rates = _story_row(newer, _item_id(c, "t1"))
    chips = _story_row(older, _item_id(c, "t2"))
    assert resp.text.index(newer) < resp.text.index(older)
    # The rail lists the days on the page under the Archive.
    assert (
        '<a href="#day-2026-07-05"><span class="no">4.1</span><span>2026-07-05 Sunday</span></a>'
    ) in resp.text
    assert "Rates fall" in rates
    assert (
        f'<td class="c-chan" data-label="Channel"><a href="/channels/{channel_id}">'
        "NZ Finance</a></td>"
    ) in rates
    assert f'<a href="/channels/{other_id}">Tech</a>' in chips
    assert '<span title="2026-07-05 20:00 NZST">20:00</span>' in rates
    # The Archive is its own chapter of the reading shell.
    assert '<a href="/archive" aria-current="page">' in resp.text
    assert '<span aria-current="page">4 Archive</span>' in resp.text


def test_archive_files_a_story_under_its_auckland_day_and_time(conn, client):
    """Stored times are UTC, but a day and a time on the Archive are Auckland's: a UTC evening
    is the next morning in Auckland, and grouping on the stored date would file it a day early.
    The zone's rules apply, so summer is NZDT (UTC+13) and winter NZST (UTC+12)."""
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, fetched_at in (
        ("winter", "2026-07-01T20:30:00"),
        ("summer", "2026-01-15T11:30:00+00:00"),
    ):
        insert_new(
            c, source_id, RawItem(external_id=external_id, title=external_id, url="https://x")
        )
        c.execute(
            "UPDATE items SET fetched_at = ? WHERE external_id = ?", (fetched_at, external_id)
        )
    c.commit()

    resp = client.get("/archive")

    assert resp.status_code == 200
    days = resp.context["days"]
    assert [day["key"] for day in days] == ["2026-07-02", "2026-01-16"]
    assert [(row["time"], row["exact"]) for day in days for row in day["rows"]] == [
        ("08:30", "2026-07-02 08:30 NZST"),
        ("00:30", "2026-01-16 00:30 NZDT"),
    ]
    assert '<time datetime="2026-07-02">2026-07-02</time>' in resp.text
    assert '<time datetime="2026-07-01">' not in resp.text
    assert '<span title="2026-07-02 08:30 NZST">08:30</span>' in _story_row(
        resp.text, _item_id(c, "winter")
    )
    assert '<span title="2026-01-16 00:30 NZDT">00:30</span>' in _story_row(
        resp.text, _item_id(c, "summer")
    )


def test_archive_date_filter_matches_the_auckland_day_it_groups_by(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="Morning story", url="https://x"))
    c.execute("UPDATE items SET fetched_at = '2026-07-01T20:30:00' WHERE external_id='t1'")
    c.commit()

    # Listed under 2026-07-02, so filtering on that day finds it and the day before does not.
    shown_on = client.get("/archive?from=2026-07-02&to=2026-07-02")
    day_before = client.get("/archive?from=2026-07-01&to=2026-07-01")

    assert [day["key"] for day in shown_on.context["days"]] == ["2026-07-02"]
    assert day_before.context["days"] == []


def test_archive_filters_by_channel_query_param(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    other_id = create_channel(c, "Other Channel", "profile")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    other_source_id = create_source(c, other_id, "reddit_subreddit", {"subreddit": "y"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates news", url="https://x")
    )
    insert_new(
        c,
        other_source_id,
        RawItem(external_id="t2", title="Other news", url="https://y"),
    )

    resp = client.get(f"/archive?channel={channel_id}")
    assert "Rates news" in resp.text
    assert "Other news" not in resp.text


def test_archive_excludes_monitor_and_tracker_items_and_filters(conn, client):
    _, c = conn
    monitor_id = create_channel(c, "Outlet", "deals", kind="monitor")
    monitor_source = create_source(
        c,
        monitor_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet"},
    )
    insert_new(
        c,
        monitor_source,
        RawItem(
            external_id="product-1",
            title="Monitor listing",
            url="https://example.com/product",
        ),
    )
    tracker_id = create_channel(c, "Auctions", "lots", kind="tracker")
    tracker_source = create_source(c, tracker_id, "all_about_auctions", {})
    insert_new(
        c,
        tracker_source,
        RawItem(
            external_id="lot-1",
            title="Tracker listing",
            url="https://example.com/lot",
        ),
    )

    response = client.get("/archive")

    assert response.status_code == 200
    assert "Monitor listing" not in response.text
    assert "Tracker listing" not in response.text
    assert all(channel["kind"] == "editorial" for channel in response.context["channels"])


def test_global_search_finds_items_across_all_channel_workflows(conn, client):
    _, c = conn
    editorial_id = create_channel(c, "News", "needle", kind="editorial")
    monitor_id = create_channel(c, "Shop", "needle", kind="monitor")
    tracker_id = create_channel(c, "Auctions", "needle", kind="tracker")
    editorial_source = create_source(
        c, editorial_id, "reddit_subreddit", {"subreddit": "x"}
    )
    monitor_source = create_source(
        c,
        monitor_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet"},
    )
    tracker_source = create_source(c, tracker_id, "all_about_auctions", {})
    for source_id, external_id, title in (
        (editorial_source, "news", "Needle policy update"),
        (monitor_source, "product", "Needle hiking jacket"),
        (tracker_source, "lot", "Needle workshop lot"),
    ):
        insert_new(
            c,
            source_id,
            RawItem(external_id=external_id, title=title, url="https://example.com"),
        )

    response = client.get("/search?q=Needle")

    assert response.status_code == 200
    assert "Needle policy update" in response.text
    assert "Needle hiking jacket" in response.text
    assert "Needle workshop lot" in response.text
    assert "Editorial" in response.text
    assert "Monitor" in response.text
    assert "Tracker" in response.text


def _camera_hits(c):
    """A "camera" hit in each kind of Channel, fetched so that the newest hits sit in the rail's
    last Channel, plus a Channel with no hit at all."""
    news_id = create_channel(c, "News", "p")
    shop_id = create_channel(c, "Shop", "p", kind="monitor")
    auctions_id = create_channel(c, "Auctions", "p", kind="tracker")
    quiet_id = create_channel(c, "Quiet", "p")
    news_source = create_source(c, news_id, "reddit_subreddit", {"subreddit": "x"})
    shop_source = create_source(
        c,
        shop_id,
        "shopify_collection",
        {"collection_url": "https://example.com/collections/outlet"},
    )
    insert_new(
        c,
        news_source,
        RawItem(external_id="story", title="Camera rules tighten", url="https://example.com/s"),
    )
    update_ai_ranking(
        c, news_source, "story", score=90, summary="Camera rules tighten", rationale="r"
    )
    insert_new(
        c,
        shop_source,
        RawItem(
            external_id="listing",
            title="Camera bag",
            url="https://example.com/bag",
            raw_metadata={"price": 80.0, "available": True},
        ),
    )
    _create_auction_item(c, external_id="lot")
    _create_auction_item(c, external_id="closed-lot", closes_in_hours=-1)
    for day, external_id in enumerate(("story", "listing", "lot", "closed-lot"), start=1):
        c.execute(
            "UPDATE items SET fetched_at = ? WHERE external_id = ?",
            (f"2026-07-0{day}T08:00:00", external_id),
        )
    c.commit()
    return SimpleNamespace(
        news=news_id,
        shop=shop_id,
        auctions=auctions_id,
        quiet=quiet_id,
        story=_item_id(c, "story"),
        listing=_item_id(c, "listing"),
        lot=_item_id(c, "lot"),
        closed_lot=_item_id(c, "closed-lot"),
    )


def test_search_sorts_hits_into_numbered_channel_sections_in_rail_order(conn, client):
    _, c = conn
    hits = _camera_hits(c)

    html = client.get("/search?q=camera").text

    # One section per Channel with a hit, in the rail's order rather than the hits' newest-first
    # order, numbered under the page's chapter and listed in the rail.
    starts = []
    for channel_id, number, name, count in (
        (hits.news, "1.1", "News", "1 result"),
        (hits.shop, "1.2", "Shop", "1 result"),
        (hits.auctions, "1.3", "Auctions", "2 results"),
    ):
        section = _section(html, f"channel-{channel_id}")
        starts.append(html.index(section))
        assert f'<span class="no">{number}</span><span>{name}</span>' in section
        assert f'<span class="desk-state nw">{count}</span>' in section
        scope = "?q=camera&amp;show_below=1"
        if channel_id == hits.news:
            scope += "&amp;show_read=1"
        assert f'<a class="btn btn-sm" href="/channels/{channel_id}{scope}">Open channel' in section
        assert (
            f'<a href="#channel-{channel_id}">'
            f'<span class="no">{number}</span><span>{name}</span></a>'
        ) in html
    assert starts == sorted(starts)
    assert f'id="channel-{hits.quiet}"' not in html
    # Each section lists its hits, newest first, in its Channel's own rows.
    assert _story_row(_section(html, f"channel-{hits.news}"), hits.story)
    assert _row(_section(html, f"channel-{hits.shop}"), f"listing-{hits.listing}")
    auctions = _section(html, f"channel-{hits.auctions}")
    assert auctions.index(f'id="lot-{hits.closed_lot}"') < auctions.index(
        f'id="lot-{hits.lot}"'
    )
    assert 'is-closed' in _row(auctions, f"lot-{hits.closed_lot}")


def test_search_section_counts_its_channels_hits_on_every_page(conn, client):
    _, c = conn
    news_id = create_channel(c, "News", "p")
    tech_id = create_channel(c, "Tech", "p")
    news_source = create_source(c, news_id, "reddit_subreddit", {"subreddit": "x"})
    tech_source = create_source(c, tech_id, "reddit_subreddit", {"subreddit": "y"})
    _stories(c, news_source, 31, title="Rates update")
    _stories(c, tech_source, 1, title="Rates chips", fetched_at="2026-07-06T08:00:00")

    first = client.get("/search?q=Rates")
    second = client.get("/search?q=Rates&page=2")

    # Thirty hits a page, newest first: Tech's one and 29 of News's 31, then News's last two.
    assert [
        (section["name"], len(section["rows"]), section["total"])
        for section in first.context["sections"]
    ] == [("News", 29, 31), ("Tech", 1, 1)]
    assert [
        (section["name"], len(section["rows"]), section["total"])
        for section in second.context["sections"]
    ] == [("News", 2, 31)]
    for response in (first, second):
        assert '<span class="desk-state nw">31 results</span>' in _section(
            response.text, f"channel-{news_id}"
        )


def test_search_rows_carry_owner_controls_for_the_owner_only(conn, client, authed_client):
    _, c = conn
    hits = _camera_hits(c)

    owner = authed_client.get("/search?q=camera").text
    reader = client.get("/search?q=camera").text

    story = _story_row(owner, hits.story)
    assert f'<form method="post" action="/items/{hits.story}/read-state">' in story
    assert f'<form class="vote" method="post" action="/items/{hits.story}/vote"' in story
    assert (
        f'<form class="deep-read-form" method="post" action="/items/{hits.story}/deep-read">'
    ) in story
    listing = _row(owner, f"listing-{hits.listing}")
    assert f'<form class="vote" method="post" action="/items/{hits.listing}/relevance"' in listing
    lot = _row(owner, f"lot-{hits.lot}")
    assert f'<form class="watch" method="post" action="/items/{hits.lot}/watch"' in lot
    assert f'<form class="vote" method="post" action="/items/{hits.lot}/relevance"' in lot
    # A closed lot can still be rated, but no longer watched.
    closed_lot = _row(owner, f"lot-{hits.closed_lot}")
    assert f'action="/items/{hits.closed_lot}/relevance"' in closed_lot
    assert "/watch" not in closed_lot
    # Without JavaScript, every control brings the Owner back to this search.
    for row in (story, listing, lot):
        assert '<input type="hidden" name="next_url" value="/search?q=camera">' in row

    for row in (
        _story_row(reader, hits.story),
        _row(reader, f"listing-{hits.listing}"),
        _row(reader, f"lot-{hits.lot}"),
        _row(reader, f"lot-{hits.closed_lot}"),
    ):
        assert "<form" not in row


def test_search_page_past_the_end_says_so_and_links_to_the_last_page(conn, client):
    _, c = conn
    channel_id = create_channel(c, "News", "p")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    _stories(c, source_id, 31, title="Rates update")

    response = client.get("/search?q=Rates&page=4")

    assert response.status_code == 200
    assert response.context["sections"] == []
    assert "Nothing is left on this page." in response.text
    assert "No matching items" not in response.text
    # "Previous" skips the empty pages in between, back to the last page with hits, and the
    # pager counts the pages there are.
    pager = _pager(response.text)
    assert '<a class="btn btn-sm" href="/search?q=Rates&amp;page=2">Previous</a>' in pager
    assert '<span class="btn btn-sm" aria-disabled="true">Next</span>' in pager
    assert "<span>Page 4 of 2</span>" in pager


def test_archive_never_marks_anything_read(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )

    client.get("/archive")

    item = c.execute("SELECT is_read FROM items WHERE external_id='t1'").fetchone()
    assert item["is_read"] == 0


def test_archive_paginates_with_page_query_param(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for i in range(35):
        insert_new(
            c,
            source_id,
            RawItem(external_id=f"t{i}", title=f"Title {i}", url="https://x"),
        )
        c.execute(
            "UPDATE items SET fetched_at = ? WHERE external_id = ?",
            (f"2026-07-{(i % 28) + 1:02d}T00:00:00", f"t{i}"),
        )
    c.commit()

    first_page = client.get("/archive")
    second_page = client.get("/archive?page=2")
    assert first_page.status_code == 200
    assert second_page.status_code == 200
    assert first_page.text != second_page.text


def test_archive_pagination_preserves_active_filters(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for index in range(31):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=f"rates-{index}",
                title=f"Rates update {index}",
                url="https://x",
            ),
        )
        c.execute(
            "UPDATE items SET fetched_at = '2026-07-05T08:00:00' "
            "WHERE external_id = ?",
            (f"rates-{index}",),
        )
    c.commit()

    response = authed_client.get(
        "/archive",
        params={
            "channel": channel_id,
            "from": "2026-07-01",
            "to": "2026-07-10",
            "read_state": "unread",
            "q": "Rates",
        },
    )

    assert response.status_code == 200
    assert (
        f"/archive?channel={channel_id}&amp;from=2026-07-01&amp;to=2026-07-10"
        "&amp;read_state=unread&amp;q=Rates&amp;page=2"
    ) in response.text


def test_archive_strips_vote_reason_from_render_context(conn, client, authed_client):
    """The private down-vote reason must never reach an anonymous reader's archive context --
    not just be left unrendered. A resp.text check alone can't catch a route-level regression;
    the context assertion guards the invariant the story view enforces. The Owner sees it in
    the reason field under their own down vote, as on the channel page."""
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]
    upsert_vote(c, item_id, -1, "this is a private reason nobody else should see")

    resp = client.get("/archive")
    assert "this is a private reason nobody else should see" not in resp.text
    rows = [row for day in resp.context["days"] for row in day["rows"]]
    assert rows, "the down-voted item should appear in the archive context"
    assert all(row["story"].vote_reason is None for row in rows)
    assert '<form class="reason"' not in resp.text

    owner = authed_client.get("/archive")
    row = _story_row(owner.text, item_id)
    assert '<form class="reason"' in row
    assert 'value="this is a private reason nobody else should see"' in row


def test_archive_days_are_numbered_after_every_channel_of_any_kind(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    create_channel(c, "Outlet", "deals", kind="monitor")
    create_channel(c, "Auctions", "lots", kind="tracker")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    _stories(c, source_id, 1, title="Rates")

    response = client.get("/archive")

    # Featured is 1 and the three Channels 2 to 4, whatever their kind, so the Archive is 5.
    assert '<span aria-current="page">5 Archive</span>' in response.text
    assert '<h2 id="day-2026-07-05-h"><span class="no">5.1</span>' in response.text
    assert (
        '<a href="#day-2026-07-05"><span class="no">5.1</span><span>2026-07-05 Sunday</span></a>'
    ) in response.text


def test_archive_day_heading_counts_the_whole_day_on_every_page(conn, client):
    """A day's heading counts its stories under the filters on every page, not just the rows on
    this one: 31 stories on one Auckland day fill page 1 with 30 and leave 1 for page 2."""
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    _stories(c, source_id, 31, title="Rates update")
    # The same day, but outside the search below.
    _stories(c, source_id, 1, title="Chips ship")

    first = client.get("/archive?q=Rates")
    second = client.get("/archive?q=Rates&page=2")
    unfiltered = client.get("/archive")

    for response, rows in ((first, 30), (second, 1)):
        assert [
            (day["key"], len(day["rows"]), day["total"]) for day in response.context["days"]
        ] == [("2026-07-05", rows, 31)]
        assert '<span class="desk-state nw">31 stories</span>' in _section(
            response.text, "day-2026-07-05"
        )
    assert [day["total"] for day in unfiltered.context["days"]] == [32]


def test_archive_owner_rates_stories_in_place_and_readers_see_the_rating(
    conn, client, authed_client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x"))
    item_id = _item_id(c, "t1")
    archive_url = "/archive?q=Rates"

    toggles = re.search(
        r'<form class="vote".*?</form>',
        _story_row(authed_client.get(archive_url).text, item_id),
        re.DOTALL,
    )
    assert toggles is not None
    assert f'action="/items/{item_id}/vote"' in toggles.group(0)
    # The toggles post back to this very page, filters and all, and htmx takes the row from it.
    assert f'<input type="hidden" name="next_url" value="{archive_url}">' in toggles.group(0)
    assert f'hx-target="#story-{item_id}" hx-select="#story-{item_id}"' in toggles.group(0)

    voted = authed_client.post(
        f"/items/{item_id}/vote",
        data={"value": "1", "csrf_token": "csrf1", "next_url": archive_url},
    )

    assert voted.status_code == 303
    assert voted.headers["location"] == archive_url
    owner_row = _story_row(authed_client.get(archive_url).text, item_id)
    assert 'name="value" value="1" aria-pressed="true"' in owner_row
    # A reader sees the Owner's rating, with nothing to change it.
    reader = client.get(archive_url)
    assert "/vote" not in reader.text
    assert '<span class="st">Relevant</span>' in _story_row(reader.text, item_id)


def test_archive_page_past_the_end_says_so_and_links_to_the_last_page(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    _stories(c, source_id, 31, title="Rates update")

    response = client.get("/archive?q=Rates&page=5")

    assert response.status_code == 200
    assert response.context["days"] == []
    assert "Nothing is left on this page." in response.text
    assert "No matching content" not in response.text
    # "Previous" skips the empty pages in between, back to the last page with stories, and the
    # pager counts the pages there are.
    pager = _pager(response.text)
    assert '<a class="btn btn-sm" href="/archive?q=Rates&amp;page=2">Previous</a>' in pager
    assert '<span class="btn btn-sm" aria-disabled="true">Next</span>' in pager
    assert "<span>Page 5 of 2</span>" in pager


@pytest.mark.parametrize(
    "url", ["/archive?page=10000000000000000000", "/search?q=Rates&page=10000000000000000000"]
)
def test_a_page_number_beyond_the_database_integers_is_just_past_the_end(conn, client, url):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    _stories(c, source_id, 1, title="Rates")

    response = client.get(url)

    assert response.status_code == 200
    assert "Nothing is left on this page." in response.text


@pytest.mark.parametrize(
    "query",
    [
        "from=2026-07-03&to=9999-12-31",
        "from=0001-01-01&to=2026-07-03",
        "from=2026-02-31&to=2026-07-03",
    ],
)
def test_archive_reports_a_date_bound_outside_the_calendar(conn, client, query):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    _stories(c, source_id, 1, title="Early story", fetched_at="2026-07-01T08:00:00")
    _stories(c, source_id, 1, title="Late story", fetched_at="2026-07-05T08:00:00")

    response = client.get(f"/archive?{query}")

    assert response.status_code == 200
    assert "Enter valid dates within the supported calendar range." in response.text
    assert "No matching content" not in response.text
    assert not response.context["days"]


def test_dashboard_header_links_to_archive_and_admin_login(conn, client):
    resp = client.get("/")
    assert 'href="/archive"' in resp.text
    assert 'href="/admin/login"' in resp.text


def test_dashboard_teaser_links_to_the_original_post_in_a_new_tab(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1",
            title="Rates fall",
            url="https://reddit.com/r/x/comments/t1",
        ),
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")

    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = client.get("/")
    assert resp.status_code == 200
    assert (
        f'href="/items/{item_id}/open" target="_blank" rel="noopener noreferrer"'
        in resp.text
    )
    assert "RBNZ 降息" in resp.text


def test_dashboard_card_link_goes_to_the_channel_not_the_post(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")

    resp = client.get("/")
    assert f'href="/channels/{channel_id}"' in resp.text
    # internal site navigation must never carry target="_blank" -- only links to the
    # original post do
    assert f'href="/channels/{channel_id}" target="_blank"' not in resp.text


def test_archive_title_links_to_the_original_post_in_a_new_tab(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1",
            title="Rates fall",
            url="https://reddit.com/r/x/comments/t1",
        ),
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")

    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = client.get("/archive")
    assert (
        f'href="/items/{item_id}/open" target="_blank" rel="noopener noreferrer"'
        in resp.text
    )
    assert "RBNZ 降息" in resp.text


def test_archive_filters_by_search_query_param(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c,
        source_id,
        RawItem(external_id="t1", title="Interest rates rise", url="https://x"),
    )
    insert_new(
        c,
        source_id,
        RawItem(external_id="t2", title="Housing market update", url="https://y"),
    )

    resp = client.get("/archive?q=rates")
    assert "Interest rates rise" in resp.text
    assert "Housing market update" not in resp.text


def test_dashboard_logo_links_to_home(client):
    resp = client.get("/")
    brand, = fromstring(resp.text).xpath('//a[@class="adm-brand"]')
    assert (brand.get("href"), brand.get("title")) == ("/", "Beehive home")
    # Named by its visible text, so a voice command for what is on screen finds it.
    assert brand.get("aria-label") is None
    assert (
        '<a href="/" aria-current="page"><span class="no">1</span><span>Featured</span>'
        in resp.text
    )


def test_dashboard_exposes_accessible_navigation_and_skip_link(client):
    resp = client.get("/")
    assert '<a class="skip-link" href="#main-content">' in resp.text
    assert '<nav aria-label="Reading contents">' in resp.text
    assert '<main id="main-content"' in resp.text


def test_favicon_is_served(client):
    resp = client.get("/static/favicon.svg")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/svg+xml")


def test_interaction_helper_is_served(client):
    resp = client.get("/static/beehive.js")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/javascript")


def test_home_desk_lists_a_channels_top_stories(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1",
            title="Rates fall",
            url="https://reddit.com/r/x/comments/t1",
        ),
    )
    update_ai_ranking(
        c, source_id, "t1", score=95, summary="RBNZ 大幅降息", rationale="r"
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = authed_client.get("/")
    assert resp.status_code == 200
    assert '<table class="tbl tbl-feed">' in resp.text
    assert '<th class="c-score">Score</th>' in resp.text
    assert "<th>Summary</th>" in resp.text
    assert "<th>Source</th>" in resp.text
    assert "<th>Channel</th>" not in resp.text
    assert (
        f'<tr class="kb-row" id="story-{item_id}" tabindex="-1" data-channel="NZ Finance">'
        in resp.text
    )
    assert re.search(r'<span class="score is-high"[^>]*>95</span>', resp.text)
    assert (
        f'<a href="/items/{item_id}/open" target="_blank" rel="noopener noreferrer" '
        "data-kb-open>RBNZ 大幅降息"
    ) in resp.text
    assert "<small>Rates fall</small>" in resp.text
    # A Reddit post with no votes or comments names only its subreddit.
    assert '<td class="c-src" data-label="Source">r/PersonalFinanceNZ</td>' in resp.text

    listed = authed_client.get("/?view=all")
    assert "<th>Channel</th>" in listed.text
    assert (
        f'<td class="c-chan" data-label="Channel"><a href="/channels/{channel_id}">'
        "NZ Finance</a></td>"
    ) in listed.text


def test_home_rail_lists_featured_each_channel_and_the_archive(conn, client):
    _, c = conn
    first = create_channel(c, "NZ Finance", "economic news")
    second = create_channel(c, "Outdoor gear", "deals", kind="monitor")

    response = client.get("/")

    assert (
        '<a href="/" aria-current="page"><span class="no">1</span><span>Featured</span>'
        in response.text
    )
    assert (
        f'<a href="/channels/{first}"><span class="no">2</span><span>NZ Finance</span>'
        in response.text
    )
    assert (
        f'<a href="/channels/{second}"><span class="no">3</span><span>Outdoor gear</span>'
        in response.text
    )
    assert '<a href="/archive"><span class="no">4</span><span>Archive</span>' in response.text
    assert 'class="channel-shelf"' not in response.text


def test_dashboard_default_featured_window_is_the_last_24_hours(
    conn,
    client,
    monkeypatch,
):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 15, 9, 0, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("beehive.web.public.datetime", FixedDatetime)
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, fetched_at in (
        ("outside", "2026-07-14T08:59:59"),
        ("first-day", "2026-07-14T09:00:00"),
        ("today", "2026-07-15T08:00:00"),
    ):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=external_id,
                url=f"https://x/{external_id}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=90,
            summary=f"{external_id} summary",
            rationale="r",
        )
        c.execute(
            "UPDATE items SET fetched_at = ? WHERE external_id = ?",
            (fetched_at, external_id),
        )
    c.commit()

    response = client.get("/")

    assert "first-day summary" in response.text
    assert "today summary" in response.text
    assert "outside summary" not in response.text


def test_dashboard_uses_configured_featured_window(conn, client, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 15, 9, 0, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("beehive.web.public.datetime", FixedDatetime)
    _, c = conn
    app_state.set(c, "featured_window_days", "3")
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, fetched_at in (
        ("previous-day", "2026-07-12T08:59:59"),
        ("today", "2026-07-12T09:00:00"),
    ):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=external_id,
                url=f"https://x/{external_id}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=90,
            summary=f"{external_id} summary",
            rationale="r",
        )
        c.execute(
            "UPDATE items SET fetched_at = ? WHERE external_id = ?",
            (fetched_at, external_id),
        )
    c.commit()

    response = client.get("/")

    assert "today summary" in response.text
    assert "previous-day summary" not in response.text


def test_dashboard_excludes_old_publication_fetched_within_featured_window(
    conn,
    client,
    monkeypatch,
):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 15, 9, 0, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("beehive.web.public.datetime", FixedDatetime)
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, created_at in (
        ("old-publication", datetime(2026, 6, 24, 7, 0, tzinfo=timezone.utc)),
        ("recent-publication", datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc)),
    ):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=external_id,
                url=f"https://x/{external_id}",
                created_at=created_at,
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=90,
            summary=f"{external_id} summary",
            rationale="r",
        )
        c.execute(
            "UPDATE items SET fetched_at = '2026-07-15T08:30:00' WHERE external_id = ?",
            (external_id,),
        )
    c.commit()

    response = client.get("/")

    assert "recent-publication summary" in response.text
    assert "old-publication summary" not in response.text


def test_dashboard_excludes_items_outside_featured_window(conn, client, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 15, 9, 0, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("beehive.web.public.datetime", FixedDatetime)
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="old",
            title="Old high score",
            url="https://example.com/old",
        ),
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="today",
            title="Recent lower score",
            url="https://example.com/today",
        ),
    )
    update_ai_ranking(
        c,
        source_id,
        "old",
        score=99,
        summary="Old high score signal",
        rationale="old",
    )
    update_ai_ranking(
        c,
        source_id,
        "today",
        score=80,
        summary="Recent lower score signal",
        rationale="recent",
    )
    c.execute(
        "UPDATE items SET fetched_at = '2026-05-01T00:00:00' WHERE external_id = 'old'"
    )
    c.execute(
        "UPDATE items SET fetched_at = '2026-07-15T08:00:00' WHERE external_id = 'today'"
    )
    c.commit()

    response = client.get("/")

    assert response.status_code == 200
    assert "Recent lower score signal" in response.text
    assert "Old high score signal" not in response.text


def test_dashboard_respects_each_channels_minimum_score(conn, client):
    _, c = conn
    strict_channel = create_channel(
        c,
        "Strict",
        "profile",
        minimum_score=80,
    )
    permissive_channel = create_channel(
        c,
        "Permissive",
        "profile",
        minimum_score=0,
    )
    strict_source = create_source(
        c, strict_channel, "reddit_subreddit", {"subreddit": "strict"}
    )
    permissive_source = create_source(
        c,
        permissive_channel,
        "reddit_subreddit",
        {"subreddit": "permissive"},
    )
    for source_id, external_id in (
        (strict_source, "strict"),
        (permissive_source, "permissive"),
    ):
        insert_new(
            c,
            source_id,
            RawItem(external_id=external_id, title=external_id, url="https://x"),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=79,
            summary=f"{external_id} summary",
            rationale="r",
        )

    response = client.get("/")

    assert "permissive summary" in response.text
    assert "strict summary" not in response.text


def test_dashboard_channel_tab_count_excludes_subthreshold_items(conn, authed_client):
    _, c = conn
    channel_id = create_channel(
        c,
        "Strict",
        "profile",
        minimum_score=80,
    )
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "strict"}
    )
    for external_id, score in (("hidden", 79), ("visible", 80)):
        insert_new(
            c,
            source_id,
            RawItem(external_id=external_id, title=external_id, url="https://x"),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=score,
            summary=f"{external_id} summary",
            rationale="r",
        )

    response = authed_client.get("/")

    assert '<span class="desk-state nw">1 in 24 hours</span>' in response.text
    assert '<span class="desk-state nw">1 unread</span>' in response.text
    assert "visible summary" in response.text
    assert "hidden summary" not in response.text


def test_dashboard_filters_and_counts_read_state(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    summaries = {"unread": "fresh item", "read": "seen item"}
    for external_id in ("unread", "read"):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=external_id,
                url=f"https://x/{external_id}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=90,
            summary=summaries[external_id],
            rationale="r",
        )
    c.execute("UPDATE items SET is_read = 1 WHERE external_id = 'read'")
    c.commit()

    all_response = authed_client.get("/?view=all")
    unread_response = authed_client.get("/?view=unread")
    read_response = authed_client.get("/?view=read")

    assert 'All <span class="n">2</span>' in all_response.text
    assert 'Unread <span class="n">1</span>' in all_response.text
    assert 'Read <span class="n">1</span>' in all_response.text
    assert "fresh item" in unread_response.text
    assert "seen item" not in unread_response.text
    assert "seen item" in read_response.text
    assert "fresh item" not in read_response.text
    assert f'<tr class="kb-row is-read" id="story-{_item_id(c, "read")}"' in all_response.text
    assert f'<tr class="kb-row" id="story-{_item_id(c, "unread")}"' in all_response.text
    assert '<a href="/?view=unread" aria-current="page">Unread' in unread_response.text


def test_anonymous_dashboard_does_not_expose_owner_read_state(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id in ("unread", "read"):
        insert_new(
            c,
            source_id,
            RawItem(external_id=external_id, title=external_id, url="https://x"),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=90,
            summary=f"{external_id} summary",
            rationale="r",
        )
    c.execute("UPDATE items SET is_read = 1 WHERE external_id = 'read'")
    c.commit()

    response = client.get("/?view=unread")

    assert "unread summary" in response.text
    assert "read summary" in response.text
    assert "Unread 1" not in response.text
    assert "Read 1" not in response.text
    assert "is-unread" not in response.text
    assert "is-read" not in response.text
    assert 'data-column-header="state"' not in response.text


def test_dashboard_never_shows_vote_controls(conn, client, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="t1", title="Signal", url="https://x"))
    update_ai_ranking(c, source_id, "t1", score=90, summary="summary", rationale="r")
    item_id = c.execute("SELECT id FROM items WHERE external_id = 't1'").fetchone()[0]

    anonymous_response = client.get("/")
    owner_response = authed_client.get("/")

    for response in (anonymous_response, owner_response):
        assert 'class="signal-votes"' not in response.text
        assert f'action="/items/{item_id}/vote"' not in response.text


def test_ranked_list_shows_an_empty_state_when_nothing_qualifies(client):
    resp = client.get("/?view=all")
    assert resp.status_code == 200
    assert '<table class="tbl tbl-feed">' not in resp.text
    assert "No signals match this view" in resp.text


def test_dashboard_requests_twenty_four_ranked_signals(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for index in range(25):
        external_id = f"signal-{index}"
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=f"Signal {index}",
                url=f"https://example.com/{index}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=float(index),
            summary=f"摘要 {index}",
            rationale="r",
        )

    desk = client.get("/")
    assert [story.ai_summary for story in desk.context["desk"][0].stories] == [
        "摘要 24", "摘要 23", "摘要 22", "摘要 21",
    ]
    assert "摘要 20" not in desk.text

    resp = client.get("/?view=all")

    assert resp.status_code == 200
    assert len(resp.context["ranked"]) == 24
    assert resp.context["pagination"].has_next is True
    assert "Page 1 of 2" in resp.text
    assert 'href="/?view=all&amp;page=2"' in resp.text
    assert "摘要 24" in resp.text
    assert "摘要 0" not in resp.text

    second = client.get("/?view=all&page=2")
    assert second.status_code == 200
    assert len(second.context["ranked"]) == 1
    assert "摘要 0" in second.text
    assert 'href="/?view=all"' in second.text

    past_the_end = client.get("/?view=all&page=9")
    assert past_the_end.context["pagination"].page == 2
    assert "摘要 0" in past_the_end.text


def test_dashboard_counts_all_pending_high_priority_signals(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for index in range(25):
        external_id = f"signal-{index}"
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=f"Signal {index}",
                url=f"https://example.com/{index}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=90 + index,
            summary=f"摘要 {index}",
            rationale="r",
        )

    resp = client.get("/")
    assert resp.context["high_priority_count"] == 25
    assert "25 at 90 or above" in resp.text

    listed = client.get("/?minimum_score=90")
    assert listed.context["pending_signal_count"] == 25
    assert "Page 1 of 2" in listed.text


def test_dashboard_high_priority_tab_filters_signals(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, score, summary in (
        ("low", 89, "低分摘要"),
        ("high", 90, "高分摘要"),
    ):
        insert_new(
            c,
            source_id,
            RawItem(
                external_id=external_id,
                title=external_id,
                url=f"https://example.com/{external_id}",
            ),
        )
        update_ai_ranking(
            c,
            source_id,
            external_id,
            score=score,
            summary=summary,
            rationale="r",
        )

    default_resp = client.get("/")
    filtered_resp = client.get("/?minimum_score=90")

    assert (
        '<a class="meta-link nw" href="/?view=all&amp;minimum_score=90">1 at 90 or above</a>'
        in default_resp.text
    )
    assert (
        '<a href="/?view=all&amp;minimum_score=90" aria-current="page">'
        'Score 90+ <span class="n">1</span></a>'
    ) in filtered_resp.text
    assert '<a href="/?view=all">All <span class="n">2</span></a>' in filtered_resp.text
    assert "高分摘要" in filtered_resp.text
    assert "低分摘要" not in filtered_resp.text
    assert filtered_resp.context["pending_signal_count"] == 1


def test_archive_treats_empty_channel_query_param_as_no_filter(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )

    # An HTML <select> with an empty-value "全部" (all) option submits channel="" when that
    # option is chosen, not an omitted param -- this must behave like "no channel filter",
    # not crash with a 422 (int_parsing) error.
    resp = client.get("/archive?channel=")
    assert resp.status_code == 200
    assert "Rates fall" in resp.text


def test_archive_treats_non_numeric_channel_query_param_as_no_filter(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )

    # A hand-crafted non-numeric value (never produced by the <select>, whose only non-empty
    # options are real channel ids) must not 500 -- treat it the same as "no filter".
    resp = client.get("/archive?channel=not-a-number")
    assert resp.status_code == 200
    assert "Rates fall" in resp.text


def test_archive_treats_empty_date_query_params_as_no_filter(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )

    # An unfilled <input type="date"> submits from=/to="" (empty string), not an omitted
    # param -- this must behave like "no date filter", not silently exclude every row
    # (date('') is NULL in SQLite, so a naive `>= date('')` comparison matches nothing).
    resp = client.get("/archive?from=&to=")
    assert resp.status_code == 200
    assert "Rates fall" in resp.text


def test_dashboard_teaser_carries_an_exact_time_tooltip(conn, client, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 9, 9, 0, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("beehive.web.public.datetime", FixedDatetime)
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1",
            title="Rates fall",
            url="https://x",
            created_at=datetime(2026, 7, 9, 0, 0, tzinfo=timezone.utc),
        ),
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")

    resp = client.get("/")
    assert 'title="2026-07-09 12:00 NZST"' in resp.text


def test_dashboard_shows_each_channels_own_next_fetch_countdown(
    conn,
    client,
    monkeypatch,
):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 13, 9, 59, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("beehive.web.public.datetime", FixedDatetime)
    _, c = conn
    daily_id = create_channel(
        c,
        "Daily",
        "profile",
        fetch_interval_hours=24,
    )
    new_id = create_channel(
        c,
        "Never fetched",
        "profile",
        fetch_interval_hours=24,
    )
    daily_source = create_source(
        c, daily_id, "reddit_subreddit", {"subreddit": "daily"}
    )
    create_source(c, new_id, "reddit_subreddit", {"subreddit": "new"})
    record_fetch_success(c, daily_source, "2026-07-13T07:00:00+00:00")

    resp = client.get("/")

    assert resp.status_code == 200
    assert resp.text.count("Fetching in 21 hours") == 1
    assert resp.text.count("Fetching in 1 minute") == 1


def test_dashboard_hides_next_fetch_for_channel_without_sources(
    conn,
    client,
    monkeypatch,
):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 7, 13, 9, 59, tzinfo=timezone.utc)
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr("beehive.web.public.datetime", FixedDatetime)
    _, c = conn
    create_channel(c, "Empty", "profile", fetch_interval_hours=24)

    resp = client.get("/")

    assert resp.status_code == 200
    assert "Fetching in" not in resp.text


def test_dashboard_freshness_has_exact_time_tooltip(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    record_fetch_success(c, source_id, "2026-07-09T03:00:00")

    resp = client.get("/")
    assert 'title="2026-07-09 15:00 NZST ·' in resp.text


def test_channel_drilldown_freshness_has_exact_time_tooltip(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    record_fetch_success(c, source_id, "2026-07-09T03:00:00")

    resp = client.get(f"/channels/{channel_id}")
    assert 'title="2026-07-09 15:00 NZST"' in resp.text


def test_open_item_route_redirects_to_the_real_url_and_marks_it_read(
    conn, authed_client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1",
            title="Rates fall",
            url="https://reddit.com/r/x/comments/t1",
        ),
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = authed_client.get(f"/items/{item_id}/open", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://reddit.com/r/x/comments/t1"

    row = c.execute(
        "SELECT opened_at, is_read FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    assert row["opened_at"] is not None
    assert row["is_read"] == 1


def test_anonymous_open_redirect_does_not_mutate_owner_state(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c,
        source_id,
        RawItem(
            external_id="t1",
            title="Rates fall",
            url="https://reddit.com/r/x/comments/t1",
        ),
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    response = client.get(f"/items/{item_id}/open", follow_redirects=False)

    assert response.status_code == 302
    row = c.execute(
        "SELECT opened_at, is_read FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    assert row["opened_at"] is None
    assert row["is_read"] == 0


@pytest.mark.parametrize(
    ("kind", "source_type", "config"),
    [
        (
            "monitor",
            "shopify_collection",
            {"collection_url": "https://example.com/collections/outlet"},
        ),
        ("tracker", "all_about_auctions", {}),
    ],
)
def test_open_item_records_snapshot_open_without_marking_it_read(
    conn, authed_client, kind, source_type, config
):
    _, c = conn
    channel_id = create_channel(c, f"{kind} Channel", "profile", kind=kind)
    source_id = create_source(c, channel_id, source_type, config)
    insert_new(
        c,
        source_id,
        RawItem(
            external_id=f"{kind}-1",
            title="Listing",
            url="https://example.com/listing",
        ),
    )
    item_id = c.execute(
        "SELECT id FROM items WHERE external_id = ?", (f"{kind}-1",)
    ).fetchone()[0]

    response = authed_client.get(f"/items/{item_id}/open", follow_redirects=False)

    assert response.status_code == 302
    row = c.execute(
        "SELECT opened_at, is_read FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    assert row["opened_at"] is not None
    assert row["is_read"] == 0


def test_open_item_route_404s_for_a_missing_item(client):
    resp = client.get("/items/999/open", follow_redirects=False)
    assert resp.status_code == 404


def test_dashboard_teaser_link_goes_through_the_open_tracking_route(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(
        c, channel_id, "reddit_subreddit", {"subreddit": "PersonalFinanceNZ"}
    )
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]

    resp = client.get("/")
    assert f'href="/items/{item_id}/open"' in resp.text
    assert (
        'href="https://x" target="_blank"' not in resp.text
    )  # no longer a direct link


def test_dashboard_shows_fetch_stats(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    record_fetch_success(
        c, source_id, "2026-07-09T03:00:00", raw_count=50, new_count=20
    )

    resp = client.get("/")
    assert "50" in resp.text and "20" in resp.text and "40%" in resp.text


def test_channel_drilldown_hides_read_items_by_default(conn, authed_client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Unread item", url="https://x")
    )
    insert_new(
        c, source_id, RawItem(external_id="t2", title="Read item", url="https://y")
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t2'").fetchone()[0]
    c.execute("UPDATE items SET is_read = 1 WHERE id = ?", (item_id,))
    c.commit()

    resp = authed_client.get(f"/channels/{channel_id}")
    assert "Unread item" in resp.text
    assert "Read item" not in resp.text
    assert f'<tr class="kb-row is-read" id="story-{item_id}"' not in resp.text
    # The read filter says what is hidden and links to the full list.
    seg = re.search(r'<nav class="seg" aria-label="Read state">(.*?)</nav>', resp.text, re.DOTALL)
    assert seg is not None
    assert (
        f'<a href="/channels/{channel_id}" aria-current="page">Unread <span class="n">1</span></a>'
        in seg.group(1)
    )
    assert (
        f'<a href="/channels/{channel_id}?show_read=1">All <span class="n">2</span></a>'
        in seg.group(1)
    )


def test_editorial_read_filter_links_keep_the_search_and_mark_the_current_view(
    conn, authed_client, client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    for external_id, title in (("new", "Rates rise"), ("seen", "Rates fall")):
        insert_new(c, source_id, RawItem(external_id=external_id, title=title, url="https://x"))
    c.execute("UPDATE items SET is_read = 1 WHERE external_id = 'seen'")
    c.commit()

    def seg(response):
        match = re.search(
            r'<nav class="seg" aria-label="Read state">(.*?)</nav>', response.text, re.DOTALL
        )
        assert match is not None
        return match.group(1)

    unread_view = authed_client.get(f"/channels/{channel_id}?q=Rates")
    all_view = authed_client.get(f"/channels/{channel_id}?show_read=1&q=Rates")

    unread_link = f'<a href="/channels/{channel_id}?q=Rates"'
    all_link = f'<a href="/channels/{channel_id}?show_read=1&amp;q=Rates"'
    assert f'{unread_link} aria-current="page">Unread <span class="n">1</span></a>' in seg(
        unread_view
    )
    assert f'{all_link}>All <span class="n">2</span></a>' in seg(unread_view)
    assert f'{unread_link}>Unread <span class="n">1</span></a>' in seg(all_view)
    assert f'{all_link} aria-current="page">All <span class="n">2</span></a>' in seg(all_view)
    assert "Rates fall" not in unread_view.text
    assert "Rates fall" in all_view.text
    # Clearing the search keeps the read view.
    assert (
        f'Searching “Rates” <a class="lnk" href="/channels/{channel_id}?show_read=1">Clear</a>'
        in all_view.text
    )
    # Anonymous readers have no read state to filter on.
    anonymous = client.get(f"/channels/{channel_id}?q=Rates")
    assert '<nav class="seg"' not in anonymous.text
    assert "Rates fall" in anonymous.text


def test_channel_drilldown_shows_read_items_when_show_read_param_present(
    conn, authed_client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Unread item", url="https://x")
    )
    insert_new(
        c, source_id, RawItem(external_id="t2", title="Read item", url="https://y")
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t2'").fetchone()[0]
    c.execute("UPDATE items SET is_read = 1 WHERE id = ?", (item_id,))
    c.commit()

    resp = authed_client.get(f"/channels/{channel_id}?show_read=1")
    assert "Unread item" in resp.text
    assert "Read item" in resp.text


def test_anonymous_channel_shows_all_items_without_owner_read_state(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(c, source_id, RawItem(external_id="unread", title="Unread", url="https://x"))
    insert_new(c, source_id, RawItem(external_id="read", title="Read", url="https://y"))
    c.execute("UPDATE items SET is_read = 1 WHERE external_id = 'read'")
    c.commit()

    response = client.get(f"/channels/{channel_id}")

    assert "Unread" in response.text
    assert "Read" in response.text
    # Both stories are listed with no read state: no unread count, filter or toggles.
    assert _story_row(response.text, _item_id(c, "unread"))
    assert _story_row(response.text, _item_id(c, "read"))
    assert " unread</span>" not in response.text
    assert 'id="chan-seg"' not in response.text
    assert "is-read" not in response.text
    assert "/read-state" not in response.text


def test_channel_read_filter_counts_match_when_nothing_is_read(conn, authed_client):
    # With nothing read there is no read story to reveal: All counts the same as Unread.
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Unread item", url="https://x")
    )

    resp = authed_client.get(f"/channels/{channel_id}")
    seg = re.search(r'<nav class="seg" aria-label="Read state">(.*?)</nav>', resp.text, re.DOTALL)
    assert seg is not None
    assert 'aria-current="page">Unread <span class="n">1</span></a>' in seg.group(1)
    assert '>All <span class="n">1</span></a>' in seg.group(1)


def test_channel_drilldown_shows_best_comment_summary_when_present(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]
    c.execute(
        "UPDATE items SET best_comment_summary = ? WHERE id = ?",
        ("有人指出实际数字不同", item_id),
    )
    c.commit()

    resp = client.get(f"/channels/{channel_id}")
    assert (
        '<details class="cmt"><summary>Top comment</summary><p>有人指出实际数字不同</p></details>'
        in _story_row(resp.text, item_id)
    )


def test_channel_drilldown_shows_nothing_extra_when_best_comment_summary_is_absent(
    conn, client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")

    resp = client.get(f"/channels/{channel_id}")
    assert _story_row(resp.text, _item_id(c, "t1"))
    assert 'class="cmt"' not in resp.text


def test_dashboard_signal_shows_best_comment_summary_when_present(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(
        c, source_id, "t1", score=95, summary="RBNZ 大幅降息", rationale="r"
    )
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]
    c.execute(
        "UPDATE items SET best_comment_summary = ? WHERE id = ?",
        ("有人指出实际数字不同", item_id),
    )
    c.commit()

    resp = client.get("/")
    assert (
        '<details class="cmt"><summary>Top comment</summary><p>有人指出实际数字不同</p></details>'
        in resp.text
    )


def test_dashboard_signal_shows_nothing_extra_when_best_comment_summary_is_absent(
    conn, client
):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(
        c, source_id, "t1", score=95, summary="RBNZ 大幅降息", rationale="r"
    )

    resp = client.get("/")
    assert _story_row(resp.text, _item_id(c, "t1"))
    assert 'class="cmt"' not in resp.text


def test_archive_shows_best_comment_summary_when_present(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")
    item_id = c.execute("SELECT id FROM items WHERE external_id='t1'").fetchone()[0]
    c.execute(
        "UPDATE items SET best_comment_summary = ? WHERE id = ?",
        ("有人指出实际数字不同", item_id),
    )
    c.commit()

    resp = client.get("/archive")
    assert (
        '<details class="cmt"><summary>Top comment</summary><p>有人指出实际数字不同</p></details>'
        in _story_row(resp.text, item_id)
    )


def test_archive_shows_nothing_extra_when_best_comment_summary_is_absent(conn, client):
    _, c = conn
    channel_id = create_channel(c, "NZ Finance", "economic news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c, source_id, RawItem(external_id="t1", title="Rates fall", url="https://x")
    )
    update_ai_ranking(c, source_id, "t1", score=90, summary="RBNZ 降息", rationale="r")

    resp = client.get("/archive")
    assert _story_row(resp.text, _item_id(c, "t1"))
    assert 'class="cmt"' not in resp.text


def test_official_source_label_uses_fixed_public_label():
    from beehive.localization import localizer_for
    from beehive.source_labels import source_label

    assert source_label("rbnz_news", {}, localizer_for("en")) == "RBNZ News"


def test_federal_reserve_category_is_the_secondary_label():
    from beehive.localization import localizer_for
    from beehive.channels.views import _editorial_engagement_label

    item = {
        "source_type": "federal_reserve_news",
        "source_config": "{}",
        "raw_metadata": {"publisher": "Federal Reserve", "category": "Monetary Policy"},
    }
    assert _editorial_engagement_label(item, localizer_for("en")) == "Monetary Policy"


def test_official_feed_without_category_has_no_secondary_label():
    from beehive.localization import localizer_for
    from beehive.channels.views import _editorial_engagement_label

    item = {
        "source_type": "nz_government_news",
        "source_config": "{}",
        "raw_metadata": {"publisher": "NZ Government"},
    }
    assert _editorial_engagement_label(item, localizer_for("en")) == ""


def test_official_source_summary_uses_public_label():
    from beehive.localization import localizer_for
    from beehive.web.public import _source_summary

    sources = [{"type": "nz_government_news", "config": "{}"}]
    assert _source_summary(sources, localizer_for("en")) == "NZ Government"


def test_owner_can_toggle_auction_watch_from_channel(conn, authed_client, db_path):
    _, c = conn
    item_id = _create_auction_item(c)
    channel_id = c.execute(
        """
        SELECT sources.channel_id
        FROM items
        JOIN sources ON sources.id = items.source_id
        WHERE items.id = ?
        """,
        (item_id,),
    ).fetchone()[0]

    page = authed_client.get(f"/channels/{channel_id}")
    assert page.status_code == 200
    assert f'hx-post="/items/{item_id}/watch"' in page.text
    assert 'aria-pressed="false"' in page.text

    watched = authed_client.post(
        f"/items/{item_id}/watch",
        data={
            "csrf_token": "csrf1",
            "origin": "channel",
            "channel_id": str(channel_id),
        },
        headers={"HX-Request": "true"},
    )
    assert watched.status_code == 200
    assert 'aria-pressed="true"' in watched.text
    assert "Watching" in watched.text

    conn2 = connect(db_path)
    assert (
        conn2.execute(
            "SELECT 1 FROM auction_watches WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        is not None
    )

    unwatched = authed_client.post(
        f"/items/{item_id}/watch",
        data={
            "csrf_token": "csrf1",
            "origin": "channel",
            "channel_id": str(channel_id),
        },
        headers={"HX-Request": "true"},
    )
    assert unwatched.status_code == 200
    assert 'aria-pressed="false"' in unwatched.text


def test_watch_without_javascript_returns_to_the_page_it_came_from(conn, authed_client):
    _, c = conn
    item_id = _create_auction_item(c)
    back = f"/channels/{_channel_of(c, item_id)}?q=camera"

    watch = re.search(
        r'<form class="watch".*?</form>',
        _row(authed_client.get(back).text, f"lot-{item_id}"),
        re.DOTALL,
    )
    assert watch is not None
    # The watch form carries the page it sits on, filters and all.
    assert f'<input type="hidden" name="next_url" value="{back}">' in watch.group(0)

    response = authed_client.post(
        f"/items/{item_id}/watch",
        data={"csrf_token": "csrf1", "origin": "channel", "next_url": back},
    )

    assert response.status_code == 303
    assert response.headers["location"] == back


@pytest.mark.parametrize(
    "next_url", ["//evil.example/", "/\\evil.example/", "https://evil.example/"]
)
def test_watch_falls_back_to_the_lots_channel_for_an_unsafe_return_url(
    conn, authed_client, next_url
):
    _, c = conn
    item_id = _create_auction_item(c)

    response = authed_client.post(
        f"/items/{item_id}/watch",
        data={"csrf_token": "csrf1", "origin": "channel", "next_url": next_url},
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/channels/{_channel_of(c, item_id)}"


def test_watch_fragment_keeps_the_pages_return_url(conn, authed_client):
    _, c = conn
    item_id = _create_auction_item(c)
    channel_id = _channel_of(c, item_id)
    back = f"/channels/{channel_id}?q=camera"

    def toggle(next_url):
        return authed_client.post(
            f"/items/{item_id}/watch",
            data={"csrf_token": "csrf1", "origin": "channel", "next_url": next_url},
            headers={"HX-Request": "true"},
        )

    # The swapped-in form still brings a later post without JavaScript back to its page, or to
    # the lot's Channel when the page it was given is not safe to return to.
    assert f'<input type="hidden" name="next_url" value="{back}">' in toggle(back).text
    assert (
        f'<input type="hidden" name="next_url" value="/channels/{channel_id}">'
        in toggle("//evil.example/").text
    )


def test_auction_watch_controls_are_owner_only(conn, client):
    _, c = conn
    item_id = _create_auction_item(c)
    channel_id = c.execute(
        """
        SELECT sources.channel_id
        FROM items
        JOIN sources ON sources.id = items.source_id
        WHERE items.id = ?
        """,
        (item_id,),
    ).fetchone()[0]

    page = client.get(f"/channels/{channel_id}")
    assert page.status_code == 200
    assert f"/items/{item_id}/watch" not in page.text

    response = client.post(
        f"/items/{item_id}/watch",
        data={"csrf_token": "csrf1"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_auction_watch_rejects_wrong_csrf(conn, authed_client):
    _, c = conn
    item_id = _create_auction_item(c)

    response = authed_client.post(
        f"/items/{item_id}/watch",
        data={"csrf_token": "wrong"},
    )

    assert response.status_code == 403
    assert (
        c.execute(
            "SELECT 1 FROM auction_watches WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        is None
    )


def test_auction_watch_rejects_closed_or_non_auction_items(conn, authed_client):
    _, c = conn
    closed_item_id = _create_auction_item(
        c,
        external_id="closed-lot",
        closes_in_hours=-1,
    )

    channel_id = create_channel(c, "News", "news")
    source_id = create_source(c, channel_id, "reddit_subreddit", {"subreddit": "x"})
    insert_new(
        c,
        source_id,
        RawItem(external_id="story", title="Story", url="https://example.com/story"),
    )
    story_id = c.execute(
        "SELECT id FROM items WHERE external_id = 'story'",
    ).fetchone()[0]

    closed = authed_client.post(
        f"/items/{closed_item_id}/watch",
        data={"csrf_token": "csrf1"},
    )
    not_auction = authed_client.post(
        f"/items/{story_id}/watch",
        data={"csrf_token": "csrf1"},
    )

    assert closed.status_code == 422
    assert not_auction.status_code == 422


def test_watchlist_is_owner_only_and_orders_lots_by_closing_time(
    conn,
    authed_client,
    client,
):
    _, c = conn
    later_id = _create_auction_item(
        c,
        external_id="later-lot",
        closes_in_hours=4,
    )
    earlier_id = _create_auction_item(
        c,
        external_id="earlier-lot",
        closes_in_hours=2,
    )
    for item_id in (later_id, earlier_id):
        response = authed_client.post(
            f"/items/{item_id}/watch",
            data={"csrf_token": "csrf1"},
        )
        assert response.status_code == 303

    anonymous = client.get("/watchlist", follow_redirects=False)
    assert anonymous.status_code == 303

    page = authed_client.get("/watchlist")
    assert page.status_code == 200
    assert "Watch List" in page.text
    assert "Vintage camera" in page.text
    assert "Current bid: NZD 50" in page.text
    assert page.text.index(f"watchlist-item-{earlier_id}") < page.text.index(
        f"watchlist-item-{later_id}"
    )
    assert 'href="/admin/?tab=groups#default-recipient"' in page.text
    assert f'hx-post="/items/{earlier_id}/watch"' in page.text
    assert "Active" in page.text
    assert "Remove selected" in page.text


def test_watchlist_bulk_removal_and_closed_filter(conn, authed_client):
    _, c = conn
    active_id = _create_auction_item(c, external_id="active-watch", closes_in_hours=4)
    closed_id = _create_auction_item(c, external_id="closed-watch", closes_in_hours=2)
    for item_id in (active_id, closed_id):
        authed_client.post(
            f"/items/{item_id}/watch",
            data={"csrf_token": "csrf1"},
        )

    row = c.execute(
        "SELECT raw_metadata FROM items WHERE id = ?", (closed_id,)
    ).fetchone()
    metadata = json.loads(row["raw_metadata"])
    metadata["closing_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=5)
    ).isoformat()
    c.execute(
        "UPDATE items SET raw_metadata = ? WHERE id = ?",
        (json.dumps(metadata), closed_id),
    )
    c.commit()

    closed_page = authed_client.get("/watchlist?status=closed")
    assert f"watchlist-item-{closed_id}" in closed_page.text
    assert f"watchlist-item-{active_id}" not in closed_page.text

    removed = authed_client.post(
        "/watchlist/remove-selected",
        data={
            "csrf_token": "csrf1",
            "item_ids": str(closed_id),
            "next_url": "/watchlist?status=closed",
        },
    )
    assert removed.status_code == 303
    assert removed.headers["location"] == "/watchlist?status=closed&removed=1"
    assert c.execute(
        "SELECT 1 FROM auction_watches WHERE item_id = ?", (closed_id,)
    ).fetchone() is None


def test_watchlist_retry_route_sends_only_requested_reminder(
    conn, authed_client, monkeypatch
):
    _, c = conn
    item_id = _create_auction_item(c, external_id="retry-watch", closes_in_hours=0.5)
    authed_client.post(
        f"/items/{item_id}/watch",
        data={"csrf_token": "csrf1"},
    )
    c.execute(
        "UPDATE auction_watches SET last_error = ? WHERE item_id = ?",
        ("provider down", item_id),
    )
    c.commit()

    sent: list[int] = []
    monkeypatch.setattr(
        "beehive.web.public.resolve_default_email",
        lambda *_: type("Recipient", (), {"address": "owner@example.com"})(),
    )
    monkeypatch.setattr("beehive.web.public.build_notifier", lambda *_: object())
    monkeypatch.setattr(
        "beehive.web.public.send_tracker_reminder_for_item",
        lambda _conn, _notifier, _recipient, _t, requested_id: sent.append(requested_id)
        or 1,
    )

    response = authed_client.post(
        f"/items/{item_id}/retry-reminder",
        data={
            "csrf_token": "csrf1",
            "next_url": "/watchlist?status=active",
        },
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/watchlist?status=active&retry=sent"
    assert sent == [item_id]


def test_owner_can_record_relevance_feedback_on_tracker_items(conn, authed_client):
    _, c = conn
    item_id = _create_auction_item(c, external_id="feedback-lot", closes_in_hours=3)
    channel_id = c.execute(
        """
        SELECT sources.channel_id
        FROM items
        JOIN sources ON sources.id = items.source_id
        WHERE items.id = ?
        """,
        (item_id,),
    ).fetchone()["channel_id"]

    page = authed_client.get(f"/channels/{channel_id}")
    assert "Not relevant" in page.text

    response = authed_client.post(
        f"/items/{item_id}/relevance",
        data={
            "csrf_token": "csrf1",
            "value": "-1",
            "next_url": f"/channels/{channel_id}",
        },
    )
    assert response.status_code == 303
    assert c.execute(
        "SELECT value FROM votes WHERE item_id = ?", (item_id,)
    ).fetchone()["value"] == -1

    toggled_off = authed_client.post(
        f"/items/{item_id}/relevance",
        data={
            "csrf_token": "csrf1",
            "value": "-1",
            "next_url": f"/channels/{channel_id}",
        },
    )
    assert toggled_off.status_code == 303
    assert c.execute(
        "SELECT 1 FROM votes WHERE item_id = ?", (item_id,)
    ).fetchone() is None


def test_owner_navigation_links_to_watchlist(client, authed_client):
    assert 'href="/watchlist"' not in client.get("/").text
    owner_page = authed_client.get("/")
    assert 'href="/watchlist"' in owner_page.text
    assert ">Watch List</a>" in owner_page.text
