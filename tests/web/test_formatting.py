from datetime import datetime, timedelta, timezone

from beehive.localization import localizer_for
from beehive.web.formatting import format_count, freshness_exact_time, freshness_label, host_local_time_label, relative_time, short_time_label

EN = localizer_for("en")
ZH = localizer_for("zh-CN")


def test_relative_time_under_a_minute_says_just_now():
    now = datetime.now(timezone.utc).isoformat()
    assert relative_time(now, EN) == "Just now"


def test_relative_time_under_an_hour_shows_minutes():
    ts = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat()
    assert relative_time(ts, EN) == "25 minutes ago"


def test_relative_time_under_a_day_shows_hours():
    ts = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    assert relative_time(ts, EN) == "5 hours ago"


def test_relative_time_at_and_past_a_day_shows_days():
    ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    assert relative_time(ts, EN) == "1 day ago"
    ts = (datetime.now(timezone.utc) - timedelta(days=3, hours=2)).isoformat()
    assert relative_time(ts, EN) == "3 days ago"


def test_relative_time_handles_naive_iso_strings_as_utc():
    naive_now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    assert relative_time(naive_now, EN) == "Just now"


def test_relative_time_uses_the_selected_locale():
    ts = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat()
    assert relative_time(ts, ZH) == "25 分钟前"


def test_host_local_time_label_formats_in_pacific_auckland():
    # 2026-07-09T00:00:00 UTC is 2026-07-09T12:00 in Pacific/Auckland (NZST, UTC+12 in July)
    assert (
        host_local_time_label("2026-07-09T00:00:00+00:00")
        == "2026-07-09 12:00 NZST"
    )


def test_freshness_label_says_never_fetched_when_no_sources_have_fetched():
    assert freshness_label([{"last_fetch_at": None}], EN) == "Not fetched yet"


def test_freshness_label_uses_the_most_recent_fetch_across_sources():
    now_iso = datetime.now(timezone.utc).isoformat()
    old_iso = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    label = freshness_label([{"last_fetch_at": old_iso}, {"last_fetch_at": now_iso}], EN)
    assert label == "Fetched Just now"


def test_freshness_label_uses_the_selected_locale():
    now_iso = datetime.now(timezone.utc).isoformat()
    label = freshness_label([{"last_fetch_at": now_iso}], ZH)
    assert label == "刚刚抓取"


def test_freshness_exact_time_is_empty_when_never_fetched():
    assert freshness_exact_time([{"last_fetch_at": None}]) == ""


def test_freshness_exact_time_matches_the_most_recent_fetch_across_sources():
    old_iso = "2026-07-09T02:00:00+00:00"
    newest_iso = "2026-07-09T03:30:00+00:00"
    label = freshness_exact_time([{"last_fetch_at": old_iso}, {"last_fetch_at": newest_iso}])
    assert label == host_local_time_label(newest_iso)


def test_format_count_uses_the_locale_thousands_separator():
    assert format_count(4286, "en") == "4,286"
    assert format_count(4286, "zh-CN") == "4,286"
    assert format_count(4286, "de") == "4.286"
    assert format_count(1234567, "fr") == "1\u202f234\u202f567"
    assert format_count(12, "de") == "12"
    assert format_count(None, "en") == ""


def test_short_time_label_names_nearby_days_and_dates_the_rest_in_auckland_time():
    # 2026-09-29 13:00 NZDT; Auckland is UTC+13 in late September.
    now = datetime(2026, 9, 29, 0, 0, tzinfo=timezone.utc)
    assert short_time_label("2026-09-29T01:21:00+00:00", now, ZH) == ZH.text(
        "web.admin.time.today", time="14:21")
    assert short_time_label("2026-09-29T21:00:00+00:00", now, EN) == EN.text(
        "web.admin.time.tomorrow", time="10:00")
    assert short_time_label("2026-09-28T02:00:00+00:00", now, EN) == EN.text(
        "web.admin.time.yesterday", time="15:00")
    assert short_time_label("2026-10-01T21:02:00", now, EN) == "2026-10-02 10:02"
