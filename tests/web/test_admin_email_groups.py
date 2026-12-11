from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from lxml.html import fromstring

from beehive.auth.tokens import sign_session_id
from beehive.connectors.base import RawItem
from beehive.db.channels import create_channel
from beehive.db.connection import connect, init_schema
from beehive.db.email_groups import (
    assign_channel,
    create_email_group,
    get_channel_group,
    get_email_group,
    get_monitor_minimum_discount,
    list_email_groups,
    list_member_channels,
    set_monitor_minimum_discount,
)
from beehive.db.item_events import mark_item_events_ready, record_or_coalesce_event
from beehive.db.items import insert_new_returning_id, update_ai_ranking_by_id
from beehive.db.sessions import create_session
from beehive.db.sources import create_source, record_fetch_success
from beehive.web.app import create_app
from beehive.web.deps import SESSION_COOKIE_NAME
from scripts.set_admin_password import set_admin_password


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    conn = connect(path)
    init_schema(conn)
    conn.close()
    set_admin_password(path, "correct-password")
    return path


@pytest.fixture
def authed_client(db_path):
    conn = connect(db_path)
    create_session(conn, "sess1", "csrf1", "2099-01-01T00:00:00")
    conn.close()
    client = TestClient(create_app(db_path, session_secret="test-secret-at-least-32-characters-long"),
                         follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, sign_session_id("sess1", "test-secret-at-least-32-characters-long"))
    return client


# init_schema's one-time migration always seeds a single empty "Default" group (see
# db/connection.py's _migrate_default_email_group) before any test creates its own channels or
# groups -- every assertion below accounts for that pre-existing baseline row.


def test_groups_tab_requires_session(db_path):
    client = TestClient(create_app(db_path, session_secret="test-secret-at-least-32-characters-long"),
                         follow_redirects=False)
    resp = client.get("/admin/?tab=groups")
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/login?next=")


def test_groups_tab_lists_default_group(authed_client):
    resp = authed_client.get("/admin/?tab=groups")
    assert resp.status_code == 200
    assert "Default" in resp.text
    assert "Email groups" in resp.text


def test_groups_tab_shows_empty_state_when_only_default_has_zero_channels(authed_client):
    resp = authed_client.get("/admin/?tab=groups")
    assert "0 channel" in resp.text or "channels" in resp.text


def test_new_email_group_form_requires_session(db_path):
    client = TestClient(create_app(db_path, session_secret="test-secret-at-least-32-characters-long"),
                         follow_redirects=False)
    resp = client.get("/admin/email-groups/new")
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/login?next=")


def test_new_email_group_form_includes_csrf_token(authed_client):
    resp = authed_client.get("/admin/email-groups/new")
    assert 'name="csrf_token" value="csrf1"' in resp.text
    assert 'data-schedule-builder' in resp.text
    assert '/static/beehive.js?v=' in resp.text


def test_new_email_group_form_lists_existing_channels(authed_client, db_path):
    conn = connect(db_path)
    create_channel(conn, "NZ Finance", "economic news")
    create_channel(conn, "Arcteryx Outlet", "watch for price drops", kind="monitor")
    create_channel(conn, "Auctions", "watch closing lots", kind="tracker")
    conn.close()

    resp = authed_client.get("/admin/email-groups/new")
    assert "NZ Finance" in resp.text
    assert "Arcteryx Outlet" in resp.text
    assert "Auctions" in resp.text
    for kind_label in ("Editorial", "Monitor", "Tracker"):
        assert f'<span class="pick-side">{kind_label}</span>' in resp.text


def test_new_email_group_form_notes_channel_already_in_another_group(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    assign_channel(conn, group_id, channel_id)
    conn.close()

    resp = authed_client.get("/admin/email-groups/new")
    assert "In Weekly now; ticking it moves it here" in resp.text


def test_create_email_group_succeeds_and_redirects_to_edit_page(authed_client, db_path):
    conn = connect(db_path)
    store = create_channel(conn, "Store", "", kind="monitor")
    conn.close()
    resp = authed_client.post("/admin/email-groups/new", data={
        "name": "Weekly Roundup",
        "subject_template": "Weekly \u00b7 {date}",
        "recipient_email": "owner@example.com",
        "send_interval_hours": "168",
        "minimum_discount_percent": "30",
        "channel_ids": [str(store)],
        "csrf_token": "csrf1",
    })
    assert resp.status_code == 303

    conn = connect(db_path)
    groups = list_email_groups(conn)
    assert len(groups) == 2  # baseline "Default" + the new one
    new_group = next(g for g in groups if g["name"] == "Weekly Roundup")
    assert new_group["subject_template"] == "Weekly \u00b7 {date}"
    assert new_group["recipient_email"] == "owner@example.com"
    assert new_group["send_interval_hours"] == 168
    assert get_monitor_minimum_discount(conn, new_group["id"]) == 30
    assert resp.headers["location"] == (
        f"/admin/email-groups/{new_group['id']}/edit?created=1"
    )


def test_create_calendar_email_group_persists_local_schedule(authed_client, db_path):
    resp = authed_client.post("/admin/email-groups/new", data={
        "name": "Weekday Brief",
        "subject_template": "Brief · {date}",
        "recipient_email": "owner@example.com",
        "send_interval_hours": "24",
        "schedule_mode": "calendar",
        "schedule_timezone": "Pacific/Auckland",
        "schedule_time": "08:30",
        "schedule_weekdays": ["0", "2", "4"],
        "csrf_token": "csrf1",
    })

    assert resp.status_code == 303
    conn = connect(db_path)
    group = next(
        item for item in list_email_groups(conn) if item["name"] == "Weekday Brief"
    )
    assert group["schedule_mode"] == "calendar"
    assert group["schedule_timezone"] == "Pacific/Auckland"
    assert group["schedule_time"] == "08:30"
    assert group["schedule_weekdays"] == "0,2,4"


def test_calendar_email_group_rejects_invalid_timezone(authed_client):
    resp = authed_client.post("/admin/email-groups/new", data={
        "name": "Broken",
        "subject_template": "Brief · {date}",
        "recipient_email": "owner@example.com",
        "send_interval_hours": "24",
        "schedule_mode": "calendar",
        "schedule_timezone": "Mars/Olympus",
        "schedule_time": "08:30",
        "schedule_weekdays": ["0"],
        "csrf_token": "csrf1",
    })

    assert resp.status_code == 400
    assert "Choose a valid timezone." in resp.text


def test_create_email_group_assigns_selected_channels(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    conn.close()

    resp = authed_client.post("/admin/email-groups/new", data={
        "name": "Weekly Roundup",
        "subject_template": "Weekly \u00b7 {date}",
        "recipient_email": "",
        "send_interval_hours": "24",
        "channel_ids": [str(channel_id)],
        "csrf_token": "csrf1",
    })
    assert resp.status_code == 303

    conn = connect(db_path)
    new_group_id = int(resp.headers["location"].split("/")[3])
    members = list_member_channels(conn, new_group_id)
    assert [c["id"] for c in members] == [channel_id]


def test_create_email_group_moves_channel_out_of_its_previous_group(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    old_group_id = create_email_group(conn, "Old Group", "Old \u00b7 {date}")
    assign_channel(conn, old_group_id, channel_id)
    conn.close()

    resp = authed_client.post("/admin/email-groups/new", data={
        "name": "New Group",
        "subject_template": "New \u00b7 {date}",
        "recipient_email": "",
        "send_interval_hours": "24",
        "channel_ids": [str(channel_id)],
        "csrf_token": "csrf1",
    })
    assert resp.status_code == 303

    conn = connect(db_path)
    assert list_member_channels(conn, old_group_id) == []
    current_group = get_channel_group(conn, channel_id)
    assert current_group["name"] == "New Group"


def test_create_email_group_rejects_wrong_csrf(authed_client, db_path):
    resp = authed_client.post("/admin/email-groups/new", data={
        "name": "Weekly Roundup",
        "subject_template": "Weekly \u00b7 {date}",
        "recipient_email": "",
        "send_interval_hours": "24",
        "csrf_token": "wrong",
    })
    assert resp.status_code == 403

    conn = connect(db_path)
    assert len(list_email_groups(conn)) == 1  # only the baseline "Default" group


def test_create_email_group_rejects_invalid_recipient_email(authed_client, db_path):
    resp = authed_client.post("/admin/email-groups/new", data={
        "name": "Weekly Roundup",
        "subject_template": "Weekly \u00b7 {date}",
        "recipient_email": "one@example.com,two@example.com",
        "send_interval_hours": "24",
        "csrf_token": "csrf1",
    })
    assert resp.status_code == 400
    assert "Only one email address is supported" in resp.text
    assert 'value="Weekly Roundup"' in resp.text

    conn = connect(db_path)
    assert len(list_email_groups(conn)) == 1  # rejected -- no group was created


def test_edit_email_group_form_requires_session(db_path):
    conn = connect(db_path)
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    conn.close()

    client = TestClient(create_app(db_path, session_secret="test-secret-at-least-32-characters-long"),
                         follow_redirects=False)
    resp = client.get(f"/admin/email-groups/{group_id}/edit")
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/login?next=")


def test_edit_email_group_form_404_for_missing_group(authed_client):
    resp = authed_client.get("/admin/email-groups/999/edit")
    assert resp.status_code == 404


def test_edit_email_group_form_shows_current_values(authed_client, db_path):
    conn = connect(db_path)
    group_id = create_email_group(
        conn, "Weekly Roundup", "Weekly \u00b7 {date}", "owner@example.com", 168)
    conn.close()

    resp = authed_client.get(f"/admin/email-groups/{group_id}/edit")
    assert 'value="Weekly Roundup"' in resp.text
    assert '>Weekly \u00b7 {date}</textarea>' in resp.text
    assert '>owner@example.com</textarea>' in resp.text
    assert 'value="168"' in resp.text
    assert 'data-schedule-builder' in resp.text
    assert '/static/beehive.js?v=' in resp.text


def test_edit_email_group_form_shows_member_channel_checked(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    assign_channel(conn, group_id, channel_id)
    conn.close()

    resp = authed_client.get(f"/admin/email-groups/{group_id}/edit")
    assert f'value="{channel_id}" checked' in resp.text


def test_update_email_group_saves_changes_and_redirects(authed_client, db_path):
    conn = connect(db_path)
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    store = create_channel(conn, "Store", "", kind="monitor")
    conn.close()

    resp = authed_client.post(f"/admin/email-groups/{group_id}/edit", data={
        "name": "Weekly Roundup",
        "subject_template": "New subject \u00b7 {date}",
        "recipient_email": "owner@example.com",
        "send_interval_hours": "48",
        "minimum_discount_percent": "40",
        "channel_ids": [str(store)],
        "csrf_token": "csrf1",
    })
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/admin/email-groups/{group_id}/edit?saved=1"

    conn = connect(db_path)
    group = get_email_group(conn, group_id)
    assert group["name"] == "Weekly Roundup"
    assert group["subject_template"] == "New subject \u00b7 {date}"
    assert group["recipient_email"] == "owner@example.com"
    assert group["send_interval_hours"] == 48
    assert get_monitor_minimum_discount(conn, group_id) == 40
    page = fromstring(authed_client.get(f"/admin/email-groups/{group_id}/edit").text)
    field, = page.xpath('//input[@name="minimum_discount_percent"]')
    assert field.get("value") == "40"
    assert field.get("disabled") is None
    assert page.xpath("//*[@data-monitor-policy]/@hidden") == []


def _deals_group(conn, minimum):
    group_id = create_email_group(conn, "Deals")
    store = create_channel(conn, "Store", "", kind="monitor")
    assign_channel(conn, group_id, store)
    set_monitor_minimum_discount(conn, group_id, minimum)
    return group_id, store


@pytest.mark.parametrize("editing", [False, True])
def test_text_only_group_has_no_discount_policy(authed_client, db_path, editing):
    """News-only groups have nothing a product discount could apply to, so the field stays
    hidden and disabled, and a hand-crafted post with a threshold is refused before saving."""
    conn = connect(db_path)
    group_id = create_email_group(conn, "Daily news")
    news = create_channel(conn, "News", "", kind="editorial")
    assign_channel(conn, group_id, news)
    conn.close()
    url = f"/admin/email-groups/{group_id}/edit" if editing else "/admin/email-groups/new"

    page = fromstring(authed_client.get(url).text)
    policy, = page.xpath("//*[@data-monitor-policy]")
    assert policy.get("hidden") is not None
    assert policy.xpath(".//input")[0].get("disabled") is not None

    response = authed_client.post(url, data={
        "name": "Changed", "subject_template": "News", "send_interval_hours": "24",
        "minimum_discount_percent": "30", "channel_ids": [str(news)], "csrf_token": "csrf1",
    })
    assert response.status_code == 400
    assert "only applies to Monitor channels" in response.text
    conn = connect(db_path)
    assert get_monitor_minimum_discount(conn, group_id) is None
    assert all(group["name"] != "Changed" for group in list_email_groups(conn))
    conn.close()

    saved = authed_client.post(url, data={
        "name": "Saved", "subject_template": "News", "send_interval_hours": "24",
        "channel_ids": [str(news)], "csrf_token": "csrf1",
    })
    assert saved.status_code == 303


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("value", ["-1", "101", "30.5", "invalid"])
def test_group_form_rejects_invalid_discount(authed_client, db_path, editing, value):
    conn = connect(db_path)
    group_id, store = _deals_group(conn, 30)
    url = f"/admin/email-groups/{group_id}/edit" if editing else "/admin/email-groups/new"
    response = authed_client.post(url, data={
        "name": "Changed", "subject_template": "Deals", "send_interval_hours": "24",
        "minimum_discount_percent": value, "channel_ids": [str(store)], "csrf_token": "csrf1",
    })
    assert response.status_code == 422
    assert get_monitor_minimum_discount(conn, group_id) == 30
    assert all(group["name"] != "Changed" for group in list_email_groups(conn))
    conn.close()


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("invalid", [
    {"recipient_email": "invalid"},
    {"schedule_mode": "calendar", "schedule_timezone": "Mars/Olympus"},
])
def test_group_form_preserves_discount_after_other_errors(
    authed_client, db_path, editing, invalid,
):
    conn = connect(db_path)
    group_id, store = _deals_group(conn, 40)
    url = f"/admin/email-groups/{group_id}/edit" if editing else "/admin/email-groups/new"
    response = authed_client.post(url, data={
        "name": "Deals", "subject_template": "Deals", "send_interval_hours": "24",
        "minimum_discount_percent": "30", "channel_ids": [str(store)], "csrf_token": "csrf1",
        **invalid,
    })
    assert response.status_code == 400
    page = fromstring(response.text)
    assert page.xpath('string(//input[@name="minimum_discount_percent"]/@value)') == "30"
    assert get_monitor_minimum_discount(conn, group_id) == 40
    conn.close()


def test_update_email_group_rejects_wrong_csrf(authed_client, db_path):
    conn = connect(db_path)
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    conn.close()

    resp = authed_client.post(f"/admin/email-groups/{group_id}/edit", data={
        "name": "Changed", "subject_template": "Changed \u00b7 {date}",
        "recipient_email": "", "send_interval_hours": "24", "csrf_token": "wrong",
    })
    assert resp.status_code == 403

    conn = connect(db_path)
    assert get_email_group(conn, group_id)["name"] == "Weekly"


def test_update_email_group_404_for_missing_group(authed_client):
    resp = authed_client.post("/admin/email-groups/999/edit", data={
        "name": "X", "subject_template": "X", "recipient_email": "",
        "send_interval_hours": "24", "csrf_token": "csrf1",
    })
    assert resp.status_code == 404


def test_update_email_group_rejects_invalid_recipient_email(authed_client, db_path):
    conn = connect(db_path)
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    conn.close()

    resp = authed_client.post(f"/admin/email-groups/{group_id}/edit", data={
        "name": "Weekly", "subject_template": "Weekly \u00b7 {date}",
        "recipient_email": "not-an-email", "send_interval_hours": "24",
        "csrf_token": "csrf1",
    })
    assert resp.status_code == 400
    assert "Email address must contain one" in resp.text

    conn = connect(db_path)
    assert get_email_group(conn, group_id)["recipient_email"] is None


def test_update_email_group_checking_new_channel_assigns_it(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    conn.close()

    resp = authed_client.post(f"/admin/email-groups/{group_id}/edit", data={
        "name": "Weekly", "subject_template": "Weekly \u00b7 {date}",
        "recipient_email": "", "send_interval_hours": "24",
        "channel_ids": [str(channel_id)], "csrf_token": "csrf1",
    })
    assert resp.status_code == 303

    conn = connect(db_path)
    assert [c["id"] for c in list_member_channels(conn, group_id)] == [channel_id]


def test_update_email_group_unchecking_channel_removes_it(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    assign_channel(conn, group_id, channel_id)
    conn.close()

    resp = authed_client.post(f"/admin/email-groups/{group_id}/edit", data={
        "name": "Weekly", "subject_template": "Weekly \u00b7 {date}",
        "recipient_email": "", "send_interval_hours": "24",
        "csrf_token": "csrf1",  # channel_ids omitted entirely -- none checked
    })
    assert resp.status_code == 303

    conn = connect(db_path)
    assert list_member_channels(conn, group_id) == []


def test_update_email_group_moves_channel_from_another_group(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    other_group_id = create_email_group(conn, "Other Group", "Other \u00b7 {date}")
    assign_channel(conn, other_group_id, channel_id)
    target_group_id = create_email_group(conn, "Target Group", "Target \u00b7 {date}")
    conn.close()

    resp = authed_client.post(f"/admin/email-groups/{target_group_id}/edit", data={
        "name": "Target Group", "subject_template": "Target \u00b7 {date}",
        "recipient_email": "", "send_interval_hours": "24",
        "channel_ids": [str(channel_id)], "csrf_token": "csrf1",
    })
    assert resp.status_code == 303

    conn = connect(db_path)
    assert list_member_channels(conn, other_group_id) == []
    assert [c["id"] for c in list_member_channels(conn, target_group_id)] == [channel_id]


def test_delete_email_group_removes_it_and_redirects(authed_client, db_path):
    conn = connect(db_path)
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    conn.close()

    resp = authed_client.post(
        f"/admin/email-groups/{group_id}/delete",
        data={"csrf_token": "csrf1", "confirmation": "Weekly"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/?tab=system&action=")

    conn = connect(db_path)
    assert get_email_group(conn, group_id) is None


def test_delete_email_group_does_not_delete_member_channels(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    assign_channel(conn, group_id, channel_id)
    conn.close()

    resp = authed_client.post(
        f"/admin/email-groups/{group_id}/delete",
        data={"csrf_token": "csrf1", "confirmation": "Weekly"},
    )
    assert resp.status_code == 303

    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM channels WHERE id = ?",
                         (channel_id,)).fetchone()[0] == 1
    assert get_channel_group(conn, channel_id) is None


def test_delete_email_group_rejects_wrong_csrf(authed_client, db_path):
    conn = connect(db_path)
    group_id = create_email_group(conn, "Weekly", "Weekly \u00b7 {date}")
    conn.close()

    resp = authed_client.post(
        f"/admin/email-groups/{group_id}/delete",
        data={"csrf_token": "wrong", "confirmation": "Weekly"},
    )
    assert resp.status_code == 403

    conn = connect(db_path)
    assert get_email_group(conn, group_id) is not None


def test_delete_email_group_404_for_missing_group(authed_client):
    resp = authed_client.post(
        "/admin/email-groups/999/delete",
        data={"csrf_token": "csrf1", "confirmation": "Missing"},
    )
    assert resp.status_code == 404


def test_edit_channel_page_shows_no_group_message_when_unassigned(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    conn.close()

    resp = authed_client.get(f"/admin/channels/{channel_id}/edit")
    assert "Not in any email group yet" in resp.text


def test_edit_channel_page_shows_current_group_and_links_to_it(authed_client, db_path):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news")
    group_id = create_email_group(conn, "Weekly Roundup", "Weekly \u00b7 {date}")
    assign_channel(conn, group_id, channel_id)
    conn.close()

    resp = authed_client.get(f"/admin/channels/{channel_id}/edit")
    assert "Weekly Roundup" in resp.text
    assert f"/admin/email-groups/{group_id}/edit" in resp.text


def test_group_frequency_label_distinguishes_24_from_other_multiples(authed_client, db_path):
    """A group's send_interval_hours is a free-form number, unlike the channel fetch-interval
    dropdown -- 48 must read as "Every 48 hours", not be folded into "Once a day" the way
    _fetch_interval_label folds any hours >= 24."""
    conn = connect(db_path)
    create_email_group(conn, "Every 48h", "Every48 \u00b7 {date}", send_interval_hours=48)
    create_email_group(conn, "Daily Group", "Daily \u00b7 {date}", send_interval_hours=24)
    conn.close()

    resp = authed_client.get("/admin/?tab=groups")
    assert "Every 48 hours" in resp.text
    assert "Once a day" in resp.text


@pytest.mark.parametrize("kind", ["editorial", "monitor"])
def test_preview_and_test_send_do_not_consume_pending_events(
    authed_client,
    db_path,
    monkeypatch,
    kind,
):
    conn = connect(db_path)
    channel_id = create_channel(conn, "NZ Finance", "economic news", kind=kind)
    source_id = create_source(
        conn,
        channel_id,
        "shopify_collection" if kind == "monitor" else "reddit_subreddit",
        {"collection_url": "https://shop.example/collections/sale"} if kind == "monitor"
        else {"subreddit": "PersonalFinanceNZ"},
    )
    item_id = insert_new_returning_id(
        conn,
        source_id,
        RawItem(
            external_id="post-1",
            title="Rates held",
            url="https://example.com/rates",
            raw_metadata={"price": 70, "compare_at_price": 100},
        ),
    )
    update_ai_ranking_by_id(
        conn,
        item_id,
        score=90,
        summary="The central bank held rates.",
        rationale="Relevant",
    )
    # Relative to the real clock: the preview route ranks with datetime.now(), and an event past
    # its max age would be left out of the preview.
    observed_at = datetime.now(timezone.utc) - timedelta(hours=1)
    event_id = record_or_coalesce_event(
        conn,
        item_id,
        "discovered",
        {},
        observed_at.isoformat(),
    )
    mark_item_events_ready(conn, item_id, (observed_at + timedelta(minutes=1)).isoformat())
    record_fetch_success(conn, source_id, observed_at.isoformat())
    excluded_event = None
    if kind == "monitor":
        excluded_item = insert_new_returning_id(
            conn, source_id,
            RawItem(external_id="too-small", title="Small discount", url="https://example.com/small",
                    raw_metadata={"price": 80, "compare_at_price": 100}),
        )
        update_ai_ranking_by_id(conn, excluded_item, 99, "Excluded small discount", "r")
        excluded_event = record_or_coalesce_event(
            conn, excluded_item, "discovered", {}, observed_at.isoformat(),
        )
        mark_item_events_ready(conn, excluded_item, observed_at.isoformat())
    group_id = create_email_group(
        conn,
        "Daily",
        "Digest · {date}",
        recipient_email="owner@example.com",
    )
    assign_channel(conn, group_id, channel_id)
    if kind == "monitor":
        set_monitor_minimum_discount(conn, group_id, 30)
    conn.close()

    preview = authed_client.get(f"/admin/email-groups/{group_id}/preview")
    assert preview.status_code == 200
    assert "The central bank held rates." in preview.text
    assert "Excluded small discount" not in preview.text
    if kind == "monitor":
        assert "Below the discount cutoff or unknown" in preview.text
    assert "Website links are off." in preview.text
    assert 'href="/admin/?tab=groups#site-address"' in preview.text
    assert 'sandbox="allow-popups allow-popups-to-escape-sandbox"' in preview.text
    email = fromstring(fromstring(preview.text).xpath("string(//iframe/@srcdoc)"))
    block, = email.xpath('//td[@class="entry-block"]')
    assert block.xpath('string(p[@class="summary"])') == "The central bank held rates."
    assert block.xpath('string(p[@class="references"]/a)') == "example.com"
    assert email.xpath('string(//meta[@name="color-scheme"]/@content)') == "dark"
    assert not email.xpath("//h1 | //h2")

    notifier = MagicMock()
    monkeypatch.setattr(
        "beehive.web.admin.email_groups.build_notifier",
        lambda *_args, **_kwargs: notifier,
    )
    sent = authed_client.post(
        f"/admin/email-groups/{group_id}/test-send",
        data={"csrf_token": "csrf1"},
    )

    assert sent.status_code == 303
    assert sent.headers["location"] == (
        f"/admin/email-groups/{group_id}/edit?test_sent=1"
    )
    notifier.send.assert_called_once()
    assert "The central bank held rates." in notifier.send.call_args.args[1]
    assert "Excluded small discount" not in notifier.send.call_args.args[1]
    conn = connect(db_path)
    assert conn.execute(
        "SELECT delivered_at FROM item_events WHERE id = ?",
        (event_id,),
    ).fetchone()["delivered_at"] is None
    assert get_email_group(conn, group_id)["last_sent_at"] is None
    if excluded_event is not None:
        assert conn.execute(
            "SELECT delivered_at, suppressed_at FROM item_events WHERE id = ?",
            (excluded_event,),
        ).fetchone()[:] == (None, None)
