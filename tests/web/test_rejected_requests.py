"""What the owner sees when a request is refused: the form with the reason and every value still in
it, or an error page with a way back. Never raw JSON and never a bare server error."""
from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from lxml.html import fromstring

from beehive.auth.tokens import sign_session_id
from beehive.db.channels import create_channel, get_channel, list_channels
from beehive.db.connection import connect, init_schema
from beehive.db.email_groups import (
    assign_channel,
    create_email_group,
    get_email_group,
    get_monitor_minimum_discount,
    list_email_groups,
    set_monitor_minimum_discount,
)
from beehive.db.sessions import create_session
from beehive.db.sources import create_source, get_source
from beehive.reading_access import set_reading_private
from beehive.web.app import create_app
from beehive.web.deps import SESSION_COOKIE_NAME
from tests.conftest import TEST_SESSION_SECRET

_BROWSER = {"accept": "text/html"}
_GROUP_FORM = {
    "csrf_token": "csrf1",
    "name": "Weekly",
    "subject_template": "News of the week",
    "recipient_email": "owner@example.com",
    "send_interval_hours": "24",
}


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    conn = connect(path)
    init_schema(conn)
    create_session(conn, "sess1", "csrf1", "2099-01-01T00:00:00")
    conn.close()
    return path


@pytest.fixture
def conn(db_path):
    connection = connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def anonymous(db_path):
    # A server error is an answer to check here, not an exception to raise in the test.
    return TestClient(create_app(db_path), follow_redirects=False, raise_server_exceptions=False)


@pytest.fixture
def owner(db_path):
    client = TestClient(create_app(db_path), follow_redirects=False, raise_server_exceptions=False)
    client.cookies.set(SESSION_COOKIE_NAME, sign_session_id("sess1", TEST_SESSION_SECRET))
    return client


def _field(response, name):
    return fromstring(response.text).xpath(f'//input[@name="{name}"]')[0]


# --- An expired sign-in (1-4) ------------------------------------------------------------------


def test_an_expired_session_moves_an_htmx_owner_request_to_sign_in(anonymous):
    """htmx follows a 303 by itself and then swapped the sign-in page's missing fragment over the
    vote buttons, so the click silently did nothing."""
    response = anonymous.post(
        "/items/7/vote",
        data={"csrf_token": "x", "value": "1"},
        headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/channels/3?page=2"},
    )

    assert response.status_code == 401
    assert response.headers["hx-redirect"] == (
        "/admin/login?next=%2Fchannels%2F3%3Fpage%3D2%26reauth%3D1")


@pytest.mark.parametrize("page", [
    "https://evil.example/channels/3", "http://testserver//evil.example", "http://[broken",
])
def test_the_return_page_never_leaves_the_site(anonymous, page):
    for headers in ({"HX-Request": "true", "HX-Current-URL": page}, {"Referer": page}):
        response = anonymous.post("/items/7/vote", data={"csrf_token": "x"}, headers=headers)
        target = response.headers.get("hx-redirect") or response.headers["location"]
        assert target == "/admin/login?next=%2Fadmin%2F%3Freauth%3D1"


def test_a_private_site_sends_an_htmx_fragment_back_to_the_page_not_the_fragment(anonymous, conn):
    channel_id = create_channel(conn, "News", "news")
    set_reading_private(conn, True)

    response = anonymous.get(
        f"/channels/{channel_id}?panel=rows",
        headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/archive?q=rates"},
    )

    assert response.headers["hx-redirect"] == "/admin/login?next=%2Farchive%3Fq%3Drates"


# --- Email groups (1-7, 1-8, 1-13, 9-5) --------------------------------------------------------


def test_a_group_name_that_is_taken_keeps_the_form(owner, conn):
    create_email_group(conn, "Weekly")
    other = create_email_group(conn, "Other")

    created = owner.post("/admin/email-groups/new", data=_GROUP_FORM)
    updated = owner.post(f"/admin/email-groups/{other}/edit", data=_GROUP_FORM)

    for response in (created, updated):
        assert response.status_code == 400
        assert "An email group already uses this name" in response.text
        assert _field(response, "name").get("value") == "Weekly"
        assert fromstring(response.text).xpath(
            'string(//textarea[@name="subject_template"])').strip() == "News of the week"
    assert get_email_group(conn, other)["name"] == "Other"


def test_a_group_name_of_spaces_is_refused(owner, conn):
    before = len(list_email_groups(conn))
    response = owner.post("/admin/email-groups/new", data={**_GROUP_FORM, "name": "   "})
    assert response.status_code == 400
    assert "Enter a name" in response.text
    assert len(list_email_groups(conn)) == before


def test_a_refused_member_leaves_no_half_saved_group(owner, conn):
    """A channel deleted in another tab broke the save after the group was already committed, so
    the retry then failed because the name was taken."""
    kept = create_channel(conn, "Kept", "news")
    before = len(list_email_groups(conn))

    created = owner.post(
        "/admin/email-groups/new", data={**_GROUP_FORM, "channel_ids": [str(kept), "999"]})

    assert created.status_code == 400
    assert _field(created, "name").get("value") == "Weekly"
    assert len(list_email_groups(conn)) == before

    group_id = create_email_group(conn, "Before")
    assign_channel(conn, group_id, kept)
    updated = owner.post(
        f"/admin/email-groups/{group_id}/edit", data={**_GROUP_FORM, "channel_ids": "999"})

    assert updated.status_code == 400
    assert get_email_group(conn, group_id)["name"] == "Before"
    assert conn.execute(
        "SELECT channel_id FROM email_group_channels WHERE email_group_id = ?", (group_id,)
    ).fetchone()["channel_id"] == kept


def test_saving_a_group_with_an_unchanged_monitor_channel_keeps_its_discount(owner, conn):
    channel_id = create_channel(conn, "Deals", "deals", kind="monitor")
    group_id = create_email_group(conn, "Weekly", recipient_email="owner@example.com")
    assign_channel(conn, group_id, channel_id)
    set_monitor_minimum_discount(conn, group_id, 30)

    response = owner.post(
        f"/admin/channels/{channel_id}/delivery",
        data={"csrf_token": "csrf1", "delivery_mode": "existing", "group_id": str(group_id)},
    )

    assert response.status_code == 303
    assert get_monitor_minimum_discount(conn, group_id) == 30


@pytest.mark.parametrize("path", ["/admin/email-groups/new", "/admin/channels/new"])
def test_an_interval_beyond_a_year_is_refused(owner, conn, path):
    """A far larger one overflowed the date arithmetic and broke every page that listed it."""
    response = owner.post(path, headers=_BROWSER, data={
        **_GROUP_FORM, "profile": "news", "kind": "editorial",
        "send_interval_hours": "99999999", "fetch_interval_hours": "99999999",
    })
    assert response.status_code in (400, 422)
    assert "Weekly" not in [row["name"] for row in list_channels(conn) + list_email_groups(conn)]


def _send_test(owner, group_id):
    return owner.post(
        f"/admin/email-groups/{group_id}/test-send", data={"csrf_token": "csrf1"},
        headers=_BROWSER)


def test_a_failed_test_email_says_why_on_the_group_page(owner, conn, monkeypatch):
    monkeypatch.setenv(
        "ACS_CONNECTION_STRING", "endpoint=https://mail.example/;accesskey=c2VjcmV0")
    notifier = MagicMock()
    notifier.send.side_effect = RuntimeError("DomainNotLinked: key c2VjcmV0 refused\nTraceback")
    monkeypatch.setattr(
        "beehive.web.admin.email_groups.build_notifier", lambda *_args, **_kwargs: notifier)
    group_id = create_email_group(conn, "Weekly", recipient_email="owner@example.com")

    response = _send_test(owner, group_id)

    assert response.status_code == 502
    assert "DomainNotLinked: key *** refused" in response.text
    assert "c2VjcmV0" not in response.text
    assert _field(response, "name").get("value") == "Weekly"


def test_a_test_email_without_a_recipient_or_provider_says_so_on_the_group_page(
    owner, conn, monkeypatch
):
    for name in ("DIGEST_EMAIL_TO", "ACS_CONNECTION_STRING", "ACS_SENDER_ADDRESS"):
        monkeypatch.delenv(name, raising=False)
    no_recipient = create_email_group(conn, "Nobody")
    no_provider = create_email_group(conn, "Weekly", recipient_email="owner@example.com")

    for group_id in (no_recipient, no_provider):
        response = _send_test(owner, group_id)
        assert response.status_code == 409
        assert fromstring(response.text).xpath('//*[@role="alert"]')
        assert _field(response, "name").get("value")


# --- Names and confirmations (1-7, 9-5) --------------------------------------------------------


@pytest.mark.parametrize("name, message", [
    ("Taken", "A channel already uses this name"),
    ("  ", "Enter a name"),
])
def test_channel_settings_refuse_a_taken_or_empty_name_in_place(owner, conn, name, message):
    create_channel(conn, "Taken", "news")
    channel_id = create_channel(conn, "News", "news")

    response = owner.post(
        f"/admin/channels/{channel_id}/settings",
        data={"csrf_token": "csrf1", "name": name, "fetch_interval_hours": "12"},
    )

    assert response.status_code == 400
    assert message in response.text
    assert get_channel(conn, channel_id)["name"] == "News"
    assert get_channel(conn, channel_id)["fetch_interval_hours"] != 12


def test_a_channel_name_is_saved_without_the_spaces_around_it(owner, conn):
    owner.post("/admin/channels/new", data={
        "csrf_token": "csrf1", "name": " News ", "profile": "news", "fetch_interval_hours": "6"})
    assert [row["name"] for row in list_channels(conn)] == ["News"]


def test_a_mistyped_confirmation_keeps_the_page_and_the_typed_text(owner, conn):
    channel_id = create_channel(conn, "News", "news")
    source_id = create_source(conn, channel_id, "reddit_subreddit", {"subreddit": "nz"})
    group_id = create_email_group(conn, "Weekly")

    for path in (
        f"/admin/channels/{channel_id}/clear-data",
        f"/admin/channels/{channel_id}/delete",
        f"/admin/sources/{source_id}/delete",
        f"/admin/email-groups/{group_id}/delete",
    ):
        response = owner.post(path, data={"csrf_token": "csrf1", "confirmation": "Newz"})
        assert response.status_code == 409, path
        box, = [
            field for field in fromstring(response.text).xpath('//input[@name="confirmation"]')
            if field.get("value") == "Newz"
        ]
        assert box.get("aria-invalid") == "true", path
        assert "does not match" in response.text, path

    assert get_channel(conn, channel_id) is not None
    assert get_source(conn, source_id) is not None
    assert get_email_group(conn, group_id) is not None


def test_a_confirmation_ignores_case_and_a_stored_trailing_space(owner, conn):
    channel_id = create_channel(conn, "News ", "news")
    response = owner.post(
        f"/admin/channels/{channel_id}/delete",
        data={"csrf_token": "csrf1", "confirmation": "news"})
    assert response.status_code == 303
    assert get_channel(conn, channel_id) is None


def test_an_undo_that_is_refused_explains_itself_on_the_system_page(owner, conn):
    channel_id = create_channel(conn, "News", "news")
    owner.post(f"/admin/channels/{channel_id}/delete",
               data={"csrf_token": "csrf1", "confirmation": "News"})
    action_id = conn.execute(
        "SELECT id FROM admin_actions WHERE undo_payload IS NOT NULL").fetchone()["id"]
    create_channel(conn, "News", "a new channel took the name")

    taken = owner.post(f"/admin/actions/{action_id}/undo", data={"csrf_token": "csrf1"})
    missing = owner.post("/admin/actions/9999/undo", data={"csrf_token": "csrf1"})

    for response in (taken, missing):
        assert response.status_code == 409
        assert "text/html" in response.headers["content-type"]
        assert fromstring(response.text).xpath('//*[@role="alert"]')


# --- Values SQLite cannot hold (1-12) ----------------------------------------------------------


@pytest.mark.parametrize("path", [
    "/channels/{id}", "/items/{id}/deep-read", "/research/{id}", "/research/{id}/sources/1/edit",
    "/admin/channels/{id}/edit", "/admin/sources/{id}/edit", "/admin/email-groups/{id}/edit",
])
def test_an_id_too_large_for_the_database_is_a_bad_request(owner, path):
    response = owner.get(path.format(id=10**20), headers=_BROWSER)
    assert 400 <= response.status_code < 500


def test_an_archive_filter_too_large_for_the_database_is_ignored(anonymous):
    assert anonymous.get(f"/archive?channel={10**20}").status_code == 200


@pytest.mark.parametrize("path, field", [
    ("/admin/email-groups/new", "channel_ids"),
    ("/admin/channels/trigger-fetch", "channel_ids"),
])
def test_a_form_id_too_large_for_the_database_is_a_bad_request(owner, path, field):
    response = owner.post(path, headers=_BROWSER, data={**_GROUP_FORM, field: str(10**20)})
    assert response.status_code == 422


# --- Error pages (7-1) and schema pages (1-14) -------------------------------------------------


def test_a_refused_browser_request_gets_a_page_with_a_way_back(owner):
    response = owner.get(
        "/admin/logout", headers={**_BROWSER, "Referer": "http://testserver/admin/?tab=system"})

    assert response.status_code == 405
    page = fromstring(response.text)
    assert "/admin/?tab=system" in page.xpath('//*[@class="err-act"]/a/@href')
    assert response.headers["allow"] == "POST"


def test_an_error_page_ignores_a_way_back_to_another_site(owner):
    response = owner.get(
        "/admin/logout", headers={**_BROWSER, "Referer": "https://evil.example/x"})
    assert "evil.example" not in response.text


def test_an_api_client_still_gets_json_without_its_own_input(owner):
    refused = owner.get("/admin/logout", headers={"accept": "application/json"})
    assert refused.json() == {"detail": "Method Not Allowed"}

    invalid = owner.post(
        "/admin/channels/new", headers={"accept": "application/json"},
        data={"csrf_token": "csrf1", "name": "News", "fetch_interval_hours": "s3cret"})
    assert invalid.status_code == 422
    assert invalid.json()["detail"][0]["loc"] == ["body", "fetch_interval_hours"]
    assert "s3cret" not in invalid.text


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_route_list_is_not_published(anonymous, path):
    assert anonymous.get(path).status_code == 404


def test_a_database_error_that_is_not_the_name_is_not_called_a_taken_name(owner, conn, monkeypatch):
    def broken(*_args, **_kwargs):
        raise sqlite3.IntegrityError("CHECK constraint failed: something_else")

    monkeypatch.setattr("beehive.web.admin.email_groups.create_email_group", broken)
    assert owner.post("/admin/email-groups/new", data=_GROUP_FORM).status_code == 500
