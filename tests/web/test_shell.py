"""The application shell: one navigation for every area, and the theme the visitor picked."""
import re

import pytest
from fastapi.testclient import TestClient
from lxml.html import fromstring

from beehive.auth.tokens import sign_session_id
from beehive.db.channels import create_channel
from beehive.db.connection import connect, init_schema
from beehive.db.sessions import create_session
from beehive.web.app import create_app
from beehive.web.deps import SESSION_COOKIE_NAME
from scripts.set_admin_password import set_admin_password

SECRET = "test-secret-at-least-32-characters-long"


@pytest.fixture
def path(tmp_path):
    path = str(tmp_path / "test.db")
    conn = connect(path)
    init_schema(conn)
    create_channel(conn, "NZ Finance", "economic news")
    conn.close()
    return path


@pytest.fixture
def client(path):
    return TestClient(create_app(path), follow_redirects=False)


@pytest.fixture
def owner(path):
    set_admin_password(path, "correct-password")
    conn = connect(path)
    create_session(conn, "sess1", "csrf1", "2099-01-01T00:00:00")
    conn.close()
    client = TestClient(create_app(path, session_secret=SECRET), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, sign_session_id("sess1", SECRET))
    return client


def _hrefs(html, area):
    return [link.get("href") for link in fromstring(html).xpath(f"//{area}//a[@href]")]


_PRIMARY = ["/", "/search", "/watchlist", "/research", "/archive"]


@pytest.mark.parametrize("page", ["/", "/archive", "/search", "/watchlist", "/research", "/admin/"])
def test_the_owner_reaches_every_area_from_every_page(owner, page):
    html = owner.get(page).text

    assert _hrefs(html, 'nav[@class="nav"]')[:5] == _PRIMARY
    assert _hrefs(html, 'nav[@class="tabbar"]') == ["/", "/watchlist", "/research", "/archive"]
    assert 'action="/admin/logout"' in html


def test_the_second_group_lists_channels_while_reading_and_admin_pages_in_the_admin(owner):
    reading = _hrefs(owner.get("/").text, 'nav[@class="nav"]')
    admin = _hrefs(owner.get("/admin/").text, 'nav[@class="nav"]')

    assert reading[5:] == ["/channels/1"]
    assert admin[5:] == [f"/admin/?tab={tab}" for tab in ("channels", "groups", "settings", "system")]


def test_a_reader_is_offered_no_owner_pages(client):
    html = client.get("/").text

    assert _hrefs(html, 'nav[@class="nav"]') == ["/", "/search", "/archive", "/channels/1"]
    assert _hrefs(html, 'nav[@class="tabbar"]') == ["/", "/archive"]
    assert _hrefs(html, 'div[@class="sidebar-foot"]') == ["/admin/login"]


def test_the_theme_follows_the_system_until_one_is_picked(client):
    html = client.get("/").text

    assert re.search(r'<html lang="[^"]+">', html)
    assert '<meta name="color-scheme" content="light dark">' in html


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("page", ["/", "/admin/login", "/nowhere"])
def test_a_picked_theme_is_rendered_by_the_server_so_nothing_flashes(client, theme, page):
    client.cookies.set("beehive_theme", theme)

    html = client.get(page).text

    assert f' data-theme="{theme}">' in html
    assert f'<meta name="color-scheme" content="{theme}">' in html


def test_an_unknown_theme_is_ignored(client):
    client.cookies.set("beehive_theme", "neon")

    html = client.get("/").text

    assert "data-theme=" not in html.split(">", 3)[2]
    assert "neon" not in html
