"""Template-level design and branding regression guards."""
from pathlib import Path
import re

from beehive.web import app as web_app

_TEMPLATES_DIR = Path(__file__).parent.parent.parent / "src" / "beehive" / "web" / "templates"
_STATIC_DIR = Path(__file__).parent.parent.parent / "src" / "beehive" / "web" / "static"

_READING_PAGES = (
    "dashboard.html",
    "channel_editorial.html",
    "channel_monitor.html",
    "channel_tracker.html",
    "archive.html",
    "search.html",
    "deep_read_brief.html",
)


def _css_rule(css: str, selector: str) -> str:
    """The declarations of the rule whose selector list is exactly `selector`."""
    match = re.search(r"(?:^|[}\n])" + re.escape(selector) + r"\{([^}]*)\}", css)
    assert match is not None, selector
    return match.group(1)


def _css_block(css: str, prelude: str) -> str:
    """The body of the block opened by `prelude`, such as an @container query."""
    start = css.index(prelude + "{") + len(prelude) + 1
    depth = 1
    for index in range(start, len(css)):
        if css[index] == "{":
            depth += 1
        elif css[index] == "}":
            depth -= 1
            if depth == 0:
                return css[start:index]
    raise AssertionError(f"{prelude} is never closed")


def test_no_template_references_the_old_product_name():
    for template_path in _TEMPLATES_DIR.glob("*.html"):
        content = template_path.read_text()
        assert "News Center" not in content, f"{template_path.name} still says 'News Center'"


def test_no_template_uses_the_old_logo_emoji():
    # Checks for "📰 News Center" (the old logo's exact signature), not the bare 📰 emoji:
    # admin_add_source.html legitimately uses a standalone 📰 as an unrelated "Google News"
    # source-type icon in its type-selector UI, which must NOT be flagged by this guard.
    for template_path in _TEMPLATES_DIR.glob("*.html"):
        content = template_path.read_text()
        assert "📰 News Center" not in content, (
            f"{template_path.name} still uses the old 📰 News Center logo"
        )


def test_base_template_uses_shared_design_system_and_brand_mark():
    # Every page's document is the datasheet: its one stylesheet, the favicon and the script are
    # fingerprinted, and the brand is the hexagon mark with the shell's label beside it.
    content = (_TEMPLATES_DIR / "datasheet_base.html").read_text()
    reading = (_TEMPLATES_DIR / "reading_base.html").read_text()
    assert "t('common.product_name')" in content
    assert 'href="/static/admin.css?v={{ asset_version }}"' in content
    assert 'href="/static/favicon.svg?v={{ asset_version }}"' in content
    assert 'href="/static/apple-touch-icon.png?v={{ asset_version }}"' in content
    assert 'src="/static/beehive.js?v={{ asset_version }}"' in content
    assert 'class="skip-link"' in content
    assert '<a class="adm-brand" href="{{ shell_nav.home_href }}"' in content
    assert '<svg viewBox="0 0 24 24" aria-hidden="true">' in content
    assert "<span>{{ shell_nav.label }}</span>" in content
    assert '<nav aria-label="{{ shell_nav.toc_aria }}">' in content
    assert "{% block contract %}" in content and "{% block shell %}" in content
    assert "beehive.css" not in content
    assert "🐝" not in content
    # The reading shell is that document with the reading pages' class and rail footer.
    assert '{% extends "datasheet_base.html" %}' in reading
    assert "{% block body_class %}page-reading{% endblock %}" in reading
    assert "{% block rail_foot %}" in reading
    assert not (_TEMPLATES_DIR / "base.html").exists()


def test_shared_stylesheet_defines_the_reading_site_basics():
    # The reading pages are set in the datasheet, so admin.css carries their basics and the old
    # reading stylesheet is gone.
    assert not (_STATIC_DIR / "beehive.css").exists()
    content = (_STATIC_DIR / "admin.css").read_text()
    assert "--link:#7DB6FF" in content
    assert "--ink-3:#808891" in content
    assert "font-variant-numeric:tabular-nums" in content
    assert ".adm :focus-visible{outline:2px solid var(--link)" in content
    assert ":lang(zh)" in content
    # Narrow screens drop the rail above a single column.
    narrow_shell = re.search(
        r"\.adm-shell\{([^}]*)\}", _css_block(content, "@container adm (max-width:880px)")
    )
    assert narrow_shell is not None
    assert "grid-template-columns:1fr" in narrow_shell.group(1).split(";")
    # Every custom property the sheet reads is defined in it.
    used = set(re.findall(r"var\((--[\w-]+)", content))
    defined = set(re.findall(r"(--[\w-]+):", content))
    assert used <= defined, sorted(used - defined)


def test_home_is_the_channel_desk_in_the_reading_shell():
    template = (_TEMPLATES_DIR / "dashboard.html").read_text()
    reading = (_TEMPLATES_DIR / "reading_base.html").read_text()
    css = (_STATIC_DIR / "admin.css").read_text()

    assert '{% extends "reading_base.html" %}' in template
    assert '{% extends "datasheet_base.html" %}' in reading
    # The direction contract ships in the page, as the first thing in the body.
    assert "{% block contract %}\n<!-- Reading direction contract (impeccable seed ba4c87a4)" in reading
    assert 'class="desk-sec"' in template
    assert 'class="tbl tbl-feed"' in template
    assert "data-kb-search" in template
    assert "rd.kbd_hint(" in template
    macros = (_TEMPLATES_DIR / "_reading_macros.html").read_text()
    assert 'id="kb-status"' in macros and 'aria-live="polite"' in macros
    for rule in (".toc .toc-n{", ".rd{", ".score{", ".desk-state{", ".tbl .c-sum{", ".tbl-feed tr{"):
        assert rule in css, rule
    # Nothing on the desk is cut short: long text wraps, and a lot's auction context is not
    # clamped the way the workspace clamps it.
    assert "text-overflow:ellipsis" not in css.split("/* Reading:", 1)[1]
    assert ".page-reading .lot-where{display:block;overflow:visible}" in css


def test_secondary_navigation_is_scoped_to_each_product_area():
    # Every reading page is set in the reading shell, whose rail lists Featured, each Channel and
    # the Archive: there is no tab shelf any more. Error pages are a single sheet with no rail.
    for template_name in _READING_PAGES:
        page = (_TEMPLATES_DIR / template_name).read_text()
        assert '{% extends "reading_base.html" %}' in page, template_name
    for template_name in ("error.html", "not_found.html"):
        page = (_TEMPLATES_DIR / template_name).read_text()
        assert '{% extends "datasheet_base.html" %}' in page, template_name
        assert "{% block shell %}" in page, template_name
        assert 'class="adm-login err-page"' in page, template_name
    for template_path in _TEMPLATES_DIR.glob("*.html"):
        content = template_path.read_text()
        assert not re.search(r'extends\s+"base\.html"', content), template_path.name
        assert "secondary_navigation" not in content, template_path.name
        assert "_channel_shelf.html" not in content, template_path.name
    assert not (_TEMPLATES_DIR / "base.html").exists()
    assert not (_TEMPLATES_DIR / "_channel_shelf.html").exists()
    assert not (_STATIC_DIR / "beehive.css").exists()

    # Admin has its own shell: a contents rail instead of the reading site's header and tabs.
    # The rail and running head live in the shared datasheet document, which the admin, the
    # Owner's workspace (research, watch list) and the reading pages each extend with their own
    # contract and footer.
    admin = (_TEMPLATES_DIR / "admin_settings.html").read_text()
    assert '{% extends "admin_base.html" %}' in admin
    datasheet = (_TEMPLATES_DIR / "datasheet_base.html").read_text()
    assert 'class="toc"' in datasheet
    assert "{% block shell %}" in datasheet
    assert "admin.css" in datasheet and "beehive.css" not in datasheet
    for shell in ("admin_base.html", "workspace_base.html", "reading_base.html"):
        assert '{% extends "datasheet_base.html" %}' in (_TEMPLATES_DIR / shell).read_text()

    for template_name in (
        "watchlist.html",
        "research_list.html",
        "research_detail.html",
        "research_new.html",
        "research_run_preview.html",
        "research_source_form.html",
    ):
        workspace_page = (_TEMPLATES_DIR / template_name).read_text()
        assert '{% extends "workspace_base.html" %}' in workspace_page, template_name

    for template_name in (
        "admin_login.html",
        "admin_new_channel.html",
        "admin_edit_channel.html",
        "admin_add_source.html",
        "admin_source_test.html",
        "admin_new_email_group.html",
        "admin_edit_email_group.html",
        "admin_email_group_preview.html",
    ):
        admin_flow = (_TEMPLATES_DIR / template_name).read_text()
        assert '{% extends "admin_base.html" %}' in admin_flow


def test_reading_site_typography_is_readable_at_default_zoom():
    css = (_STATIC_DIR / "admin.css").read_text()
    reading = (_TEMPLATES_DIR / "reading_base.html").read_text()
    # Reading pages are set in the datasheet's type: 15px Archivo on a 1.55 line, the rail's
    # section links a step smaller, prose at a reading measure and a brief's answer a step larger.
    assert "{% block body_class %}page-reading{% endblock %}" in reading
    assert "font:400 .9375rem/1.55 var(--sans)" in _css_rule(css, ".adm")
    assert "font-size:.8125rem" in _css_rule(css, ".toc .sub a")
    assert "max-width:72ch" in _css_rule(css, ".read")
    assert "font-size:1.0625rem;line-height:1.75" in _css_rule(css, ".brief-body .answer")


def test_editorial_channel_keeps_compact_readability_contract():
    css = (_STATIC_DIR / "admin.css").read_text()
    template = (_TEMPLATES_DIR / "channel_editorial.html").read_text()
    macros = (_TEMPLATES_DIR / "_reading_macros.html").read_text()

    # The page is the datasheet's head over numbered sections of shared story rows.
    assert '{% extends "reading_base.html" %}' in template
    assert '{% import "_reading_macros.html" as rd with context %}' in template
    assert '<p class="adm-meta" id="chan-meta">' in template
    assert "{{ rd.criteria(page, criteria_toggle_url) }}" in template
    assert '<p class="adm-meta chan-sources">' in macros
    # Both sections sit in the region a read toggle re-renders, side by side on a wide sheet.
    assert (
        template.index('<div id="chan-stories" data-refocus-slot>')
        < template.index('<div class="cols lanes">')
        < template.index('<section class="chan-sec" id="top"')
        < template.index('<section class="chan-sec" id="more"')
    )
    assert '<span class="no">{{ sec.top }}</span>' in template
    assert '<span class="no">{{ sec.more }}</span>' in template
    assert template.count('<table class="tbl tbl-feed tbl-lanes">') == 2
    assert template.count("rd.story_row(story, 'chan-stories', oob, page.channel_name") == 2
    assert "channel.kind" not in template

    expected_sizes = {
        ".chan-sources": ".8125rem",
        ".desk-state": ".8125rem",
        ".tbl small.why": ".8125rem",
        ".cmt": ".78rem",
    }
    for selector, font_size in expected_sizes.items():
        assert f"font-size:{font_size}" in _css_rule(css, selector), selector
    # Nothing is cut short: a summary wraps instead of ending in an ellipsis.
    assert "overflow-wrap:anywhere" in _css_rule(css, ".tbl .c-sum")
    # The sheet fills a wide screen and the page's sections flow into columns of 60rem or more.
    assert "max-width" not in _css_rule(css, ".adm-page")
    assert (
        "grid-template-columns:repeat(auto-fit,minmax(min(100%,60rem),1fr))"
        in _css_rule(css, ".cols")
    )


def test_monitor_and_tracker_have_dedicated_typed_templates():
    monitor = (_TEMPLATES_DIR / "channel_monitor.html").read_text()
    tracker = (_TEMPLATES_DIR / "channel_tracker.html").read_text()
    macros = (_TEMPLATES_DIR / "_reading_macros.html").read_text()
    watch_control = (_TEMPLATES_DIR / "_tracker_watch_control.html").read_text()
    feedback_control = (_TEMPLATES_DIR / "_listing_feedback_control.html").read_text()

    # Each kind renders its own rows: listings with prices, lots with deadlines. The rows are
    # shared macros, so search shows a Channel's hits in the same rows as its page.
    assert "{% macro listing_row(listing, channel_name='') %}" in macros
    assert 'id="listing-{{ listing.id }}" tabindex="-1"' in macros
    assert "{% macro lot_row(lot, channel_name='') %}" in macros
    assert 'id="lot-{{ lot.id }}" tabindex="-1"' in macros
    # The same listing or lot as a gallery plate; a listing plate leaves its controls to the list.
    assert "{% macro listing_plate(listing, channel_name='') %}" in macros
    assert "{% macro lot_plate(lot, channel_name='') %}" in macros
    assert macros.count('{% include "_tracker_watch_control.html" %}') == 2
    assert macros.count('{% include "_listing_feedback_control.html" %}') == 3
    assert "rd.listing_table(page.items, page.channel_name)" in monitor
    assert "rd.listing_plates(page.items, page.channel_name)" in monitor
    assert "rd.lot_table(lots, page.channel_name)" in tracker
    assert "rd.lot_plates(lots, page.channel_name)" in tracker
    for content in (monitor, tracker):
        assert "rd.view_controls()" in content
        assert "data-kb-search" in content
    for content in (monitor, tracker):
        assert '{% import "_reading_macros.html" as rd with context %}' in content
    for content in (monitor, tracker, macros, watch_control, feedback_control):
        assert "raw_metadata" not in content
        assert "channel.kind" not in content
    for gone in ("_monitor_item.html", "_tracker_item.html"):
        assert not (_TEMPLATES_DIR / gone).exists(), gone


def test_channel_scripts_use_the_static_asset_fingerprint():
    for template_name in ("channel_editorial.html", "channel_monitor.html", "channel_tracker.html"):
        content = (_TEMPLATES_DIR / template_name).read_text()
        assert 'src="/static/htmx.min.js?v={{ asset_version }}"' in content, template_name
    # The channel pages load the interaction helper and the stylesheet through the shell.
    datasheet = (_TEMPLATES_DIR / "datasheet_base.html").read_text()
    assert 'src="/static/beehive.js?v={{ asset_version }}"' in datasheet
    assert 'href="/static/admin.css?v={{ asset_version }}"' in datasheet


def test_dashboard_script_implements_displayed_keyboard_shortcuts():
    content = (_STATIC_DIR / "beehive.js").read_text()
    assert 'key === "/" || key === "f"' in content
    assert 'key === "j" || key === "k"' in content
    # Enter opens a story only while its row itself has focus, so it still presses buttons.
    assert '(key === "enter" && row && event.target === row)' in content
    # After a read toggle re-renders a row, j and k move on from the row that holds focus.
    assert 'document.activeElement?.closest?.(".kb-row")' in content
    # Rows under a closed history disclosure are out of reach of j, k and the Owner's keys.
    assert '!row.closest("details:not([open])")' in content
    assert 'const kbRows = () => [...document.querySelectorAll(".kb-row")].filter(isShown);' in content
    # The Owner's keys press the selected row's own controls.
    for line in (
        'm: "button.rd",',
        '"+": ".vote button[value=\'1\']",',
        '"-": ".vote button[value=\'-1\']",',
        'w: "button.tg-watch",',
    ):
        assert line in content, line
    assert "selectionStatus.textContent" in content
    assert "scrollIntoView" in content
    assert "/__(CHANNEL|SCORE|SUMMARY)__/g" in content
    assert '.replace("__CHANNEL__", channel)' not in content


def test_a_paged_section_comes_into_view_only_when_it_starts_below_the_middle():
    content = (_STATIC_DIR / "beehive.js").read_text()
    # Pager links carry no fragment, which would scroll even a section already in view (a wide
    # sheet's lanes). The script remembers the pager's section for the next page and brings it
    # into view only when it starts in the lower half of the window, on a fresh visit.
    assert 'event.target.closest(".pager a[href]")' in content
    assert 'const section = link?.closest("section[id]");' in content
    assert "section.getBoundingClientRect().top > window.innerHeight / 2" in content
    assert 'arrival !== "back_forward"' in content and 'arrival !== "reload"' in content


def test_static_asset_version_changes_when_asset_bytes_change(tmp_path, monkeypatch):
    asset = tmp_path / "asset.css"
    asset.write_text("first")
    monkeypatch.setattr(web_app, "_STATIC_DIR", tmp_path)
    first = web_app._static_asset_version()

    asset.write_text("second")

    assert web_app._static_asset_version() != first


def test_english_editorial_labels_declare_their_language():
    for template_path in _TEMPLATES_DIR.glob("*.html"):
        content = template_path.read_text()
        labels = re.findall(
            r'<p class="(?:eyebrow|section-kicker)"([^>]*)>(.*?)</p>',
            content,
        )
        for attributes, body in labels:
            if "{{ t(" not in body:
                assert 'lang="en"' in attributes, (
                    f"{template_path.name} has English micro-copy without lang=en"
                )


def test_htmx_helpers_restore_focus_and_announce_feedback():
    content = (_STATIC_DIR / "beehive.js").read_text()
    assert "htmx:beforeRequest" in content
    assert "htmx:afterSwap" in content
    assert ".focus()" in content
    assert "feedback-status" in content
    assert "announce(feedbackMessage)" in content
    # Stopping a watch re-renders the list, so the focus target is remembered by id.
    assert "fallbackFocusSelector" in content


def test_htmx_focus_and_feedback_follow_the_button_that_submitted_a_form():
    content = (_STATIC_DIR / "beehive.js").read_text()
    before_request = content[
        content.index('"htmx:beforeRequest"') : content.index('"htmx:afterSwap"')
    ]
    # A form posted by htmx is the request's element, but the focus key and the announcement sit
    # on the button that submitted it, when that button is the form's own.
    assert "event.detail.requestConfig?.triggeringEvent?.submitter" in before_request
    assert "event.detail.elt.contains(submitter)" in before_request
    assert 'focusKey = element.dataset.focusKey || "";' in before_request
    assert 'feedbackMessage = element.dataset.feedbackMessage || "";' in before_request


def test_keyboard_search_finds_the_search_field_on_each_key_press():
    content = (_STATIC_DIR / "beehive.js").read_text()
    keydown = content[content.index('document.addEventListener("keydown"') :]
    # An htmx swap can replace the search field, so it is looked up when a key is pressed rather
    # than kept from page load.
    assert 'const findSearch = () => document.querySelector("[data-kb-search]");' in content
    assert 'const search = document.querySelector("[data-kb-search]")' not in content
    assert keydown.index("const search = findSearch();") < keydown.index("search.focus();")


def test_wide_reading_lists_split_into_lanes_that_scroll_on_their_own():
    css = (_STATIC_DIR / "admin.css").read_text()
    macros = (_TEMPLATES_DIR / "_reading_macros.html").read_text()
    # A long list renders as one table with two row groups, one for each lane.
    assert "{% macro lane_rows(rows) -%}" in macros
    assert macros.count("<tbody data-lane>") == 2
    # Each reading table's box is the container, so the table's own width, not the screen's,
    # decides when its row groups become lanes.
    assert "container:ledger/inline-size" in _css_rule(css, ".page-reading .tbl-wrap")
    query = re.search(r"@container ledger \(min-width:([\d.]+)rem\)", css)
    assert query is not None
    ledger = _css_block(css, query.group(0))
    gutter = re.findall(r"padding-(?:right|left):([\d.]+)rem", ledger.split("/* A story:")[0])
    assert len(gutter) == 2
    # The rows turn into lanes exactly when two 56rem lanes and the gutter between them fit.
    assert float(query.group(1)) == 2 * 56 + sum(float(width) for width in gutter)
    assert ".page-reading .tbl-lanes{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))" in ledger
    assert ".page-reading .tbl-lanes thead{display:none}" in ledger
    # Each lane scrolls on its own and never hands its scroll on to the page. It is positioned,
    # so screen-reader text inside it clips with it rather than stretching the table or page.
    lane = _css_rule(ledger, " .page-reading .tbl-lanes>tbody")
    for declaration in (
        "--lane-h:calc(100dvh - 6rem)",
        "position:relative",
        "max-height:var(--lane-h)",
        "overflow-y:auto",
        "overscroll-behavior-y:contain",
    ):
        assert declaration in lane, declaration
    # Sections side by side scroll on their own too, each heading pinned at the lane's top.
    sections = _css_block(css, "@container cols (min-width:123rem)")
    section_lane = _css_rule(sections, " .cols.lanes:has(>:nth-child(2))>*")
    for declaration in ("--lane-h:calc(100dvh - 2rem)", "position:relative", "max-height:var(--lane-h)"):
        assert declaration in section_lane, declaration
    assert "position:sticky;top:0" in sections
    # A table inside a section lane never splits into lanes of its own.
    assert ".cols.lanes:has(>:nth-child(2)) .tbl-wrap{container-type:normal}" in sections
    # The script fits each lane to the window and keeps its scroll through an htmx swap.
    script = (_STATIC_DIR / "beehive.js").read_text()
    assert 'lane.style.setProperty("--lane-h"' in script
    assert "laneScroll" in script


def test_channel_template_translates_its_counts_and_marks_the_reason_focus_target():
    content = (_TEMPLATES_DIR / "channel_editorial.html").read_text()
    macros = (_TEMPLATES_DIR / "_reading_macros.html").read_text()
    # Section headings and their counts are translated, so no bare English label is left to mark
    # with lang="en".
    assert "t('web.channel.priority_heading')" in content
    assert "t('web.channel.folded_count', count=page.highlighted|length)" in content
    assert "t('web.channel.folded_count', count=page.folded_pagination.total)" in content
    assert not re.search(r">\s*Top\s*<", content)
    # A down vote's reason form keeps focus on its save button when the row re-renders.
    assert 'data-focus-key="reason-{{ story.id }}"' in macros


def test_templates_avoid_inline_styles_and_nested_interactive_controls():
    for template_path in _TEMPLATES_DIR.glob("*.html"):
        content = template_path.read_text()
        assert 'style="' not in content, f"{template_path.name} contains inline styles"
        assert not re.search(r"<a\b[^>]*>\s*<button\b", content), (
            f"{template_path.name} nests a button inside a link"
        )


def test_a_focused_control_is_not_scrolled_under_a_sticky_bar():
    css = (_STATIC_DIR / "admin.css").read_text()
    # At least as tall as the bars: about 95px, or 155px where a phone wraps their buttons.
    assert "html:has(.savebar){scroll-padding-bottom:6rem}" in css
    assert "html:has(.savebar){scroll-padding-bottom:10rem}" in css
    assert "html:has(:is(.workspace-tabs,.channel-bulk-tools)){scroll-padding-top:5rem}" in css


def test_long_values_cannot_widen_their_column():
    css = (_STATIC_DIR / "admin.css").read_text()
    # A grid without columns grows to its longest word: a citation, an address, a button's row.
    assert "grid-template-columns:minmax(0,1fr)" in _css_rule(css, ".nb-side")
    assert "grid-template-columns:minmax(0,1fr)" in _css_rule(css, ".param-ctl")
    assert "white-space:normal" in _css_rule(css, ".side-meta .nw")
    assert "overflow-wrap:anywhere" in _css_rule(css, ".delivery-summary")
    # The group list's two links need no room for the three a source row can have.
    settings = (_TEMPLATES_DIR / "admin_settings.html").read_text()
    assert "c-ops-wrap" not in settings


def test_a_vote_form_names_its_buttons_as_a_group_without_changing_its_own_role():
    for name in ("_reading_macros.html", "_listing_feedback_control.html"):
        content = (_TEMPLATES_DIR / name).read_text()
        assert '<span class="vote-set" role="group" aria-label=' in content
        assert not re.search(r"<form[^>]*role=\"group\"", content), name


def test_a_channel_page_heading_follows_the_page_title():
    assert "<h2>{{ t('web.reading.score_explanation') }}</h2>" in (
        _TEMPLATES_DIR / "_reading_macros.html").read_text()


def test_the_brand_link_is_named_by_its_visible_text():
    for name in ("datasheet_base.html", "error.html", "not_found.html"):
        brand = re.search(r'<a class="adm-brand".*?>\s*<svg', (_TEMPLATES_DIR / name).read_text(), re.S)
        assert brand is not None and "aria-label" not in brand.group(0), name


def test_a_refused_new_form_is_not_mistaken_for_a_change_made_elsewhere():
    content = (_STATIC_DIR / "beehive.js").read_text()
    assert "submittedDraft === storageKey" in content
