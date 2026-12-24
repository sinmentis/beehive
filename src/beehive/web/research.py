# src/beehive/web/research.py
"""Owner-only Research workspace routes (ADR-0008: Research Sessions are owner-only -- there is
no public/optional Research read, unlike public.py's Dashboard/Archive/Channel pages). Every
route below -- including every GET -- depends on require_admin_session, and every POST verifies
CSRF before any database write, exactly like admin.py's own convention.

This module stays thin: every view-model, safe-string, and citation-rendering decision lives in
web/research_view.py; every write this module performs goes through an existing repository/
domain entry point (db/research_sessions.py's atomic create-with-sources, db/research_runs.py's
enqueue/cancel, beehive.research.synthesis's exclude/restore, beehive.research.conversation's
submit_owner_message) -- this module never runs a raw AI/network call itself, only ever enqueues
durable work for the separate research worker (ADR-0009) to pick up."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from beehive.connectors import (  # noqa: F401 (import side effect: registers the connectors)
    google_news,
    hackernews,
    official_feeds,
    reddit,
)
from beehive.db.evidence_state import get_latest_evidence_state_revision
from beehive.db.research_runs import (list_research_runs, enqueue_research_run,
                                       request_cancel_research_run)
from beehive.db.research_sessions import (archive_research_session,
                                           create_research_session_with_sources,
                                           get_research_session, hard_delete_research_session,
                                           list_research_sessions,
                                           mark_research_session_viewed,
                                           touch_research_session_activity,
                                           unarchive_research_session,
                                           unread_completed_research_session_ids)
from beehive.db.research_sources import (
    deactivate_research_source,
    get_research_source,
    list_research_sources,
    upsert_owner_research_source,
    update_research_source,
)
from beehive.domain.research import (
    ResearchRunStatus,
    ResearchSessionStatus,
    ResearchSourceOrigin,
)
from beehive.localization import Localizer
from beehive.research.connector_policy import ConnectorPolicyError, normalize_and_validate_sources
from beehive.research.conversation import ConversationError, submit_owner_message
from beehive.research.limits import (
    MAX_CANDIDATES_PER_SOURCE,
    MAX_DEEP_FETCHES_PER_RUN,
    MAX_REVISION_ROUNDS,
    MAX_RUN_DURATION,
)
from beehive.research.synthesis import SynthesisError, exclude_evidence_item, restore_evidence_item
from beehive.web import research_view
from beehive.web.deps import (
    RowId,
    get_db,
    get_localizer,
    require_admin_session,
    verify_csrf,
)
from beehive.web.workspace import render_workspace

router = APIRouter(prefix="/research")

# The session's pages, in contents-rail order: conclusion and follow-ups, evidence, sources and
# plan, run history. Each is its own page; only the first one polls or holds the conversation.
_TABS = ("synthesis", "evidence", "plan", "history")

# Connectors an Owner may pick directly from the create-session form. Reddit is deliberately not
# in this list -- it is offered separately as its own "seed" text field (see module docstring
# item 4 in the task brief) because it needs a specific subreddit value a generic search keyword
# would not correctly fill.
_QUERY_CONNECTORS = ("google_news_query", "hackernews_query")
_FIXED_CONNECTORS = ("hackernews_stories", "rbnz_news", "nz_government_news",
                     "federal_reserve_news")
_SELECTABLE_CONNECTORS = (*_QUERY_CONNECTORS, *_FIXED_CONNECTORS)
_SOURCE_FORM_CONNECTORS = (*_SELECTABLE_CONNECTORS, "reddit_subreddit")

_ACTION_ERROR_KEYS = {
    "refresh": "web.research.error.refresh_failed",
    "cancel": "web.research.error.cancel_failed",
    "archive": "web.research.error.archive_failed",
    "unarchive": "web.research.error.unarchive_failed",
    "delete": "web.research.error.delete_failed",
    "evidence": "web.research.error.evidence_failed",
    "message": "web.research.error.message_failed",
    "source": "web.research.error.source_failed",
    "synthesis": "web.research.error.synthesis_retry_failed",
}


def _connector_option_label(connector_type: str, t: Localizer) -> str:
    return t.text(f"web.research.new.connector.{connector_type}")


def _require_session(conn: sqlite3.Connection, session_id: int):
    research_session = get_research_session(conn, session_id)
    if research_session is None:
        raise HTTPException(status_code=404, detail="Research Session not found")
    return research_session


def _latest_run(conn: sqlite3.Connection, session_id: int):
    runs = list_research_runs(conn, session_id)
    return runs[-1] if runs else None


def _sources_are_mutable(conn: sqlite3.Connection, session_id: int) -> bool:
    research_session = _require_session(conn, session_id)
    run = _latest_run(conn, session_id)
    return (
        research_session.status is ResearchSessionStatus.ACTIVE
        and (
            run is None
            or run.status not in {ResearchRunStatus.PENDING, ResearchRunStatus.PROCESSING}
        )
    )


def _source_form_config(connector_type: str, value: str) -> dict:
    value = value.strip()
    if connector_type in {"google_news_query", "hackernews_query"}:
        if not value:
            raise ConnectorPolicyError("A query is required")
        config = {"query": value}
        if connector_type == "hackernews_query":
            config["sort"] = "relevance"
        return config
    if connector_type == "reddit_subreddit":
        if not value:
            raise ConnectorPolicyError("A subreddit is required")
        return {"subreddit": value}
    if connector_type == "hackernews_stories":
        return {"feed": value if value in {"top", "new", "best"} else "top"}
    return {}


def _source_form_value(connector_type: str, config: dict) -> str:
    if connector_type in {"google_news_query", "hackernews_query"}:
        return str(config.get("query", ""))
    if connector_type == "reddit_subreddit":
        return str(config.get("subreddit", ""))
    if connector_type == "hackernews_stories":
        return str(config.get("feed", "top"))
    return ""


def _keyword_from_question(question: str) -> str:
    """The search text when the Owner gave no keyword. A question may be longer than a search
    text, so a long one is cut, after a whole word where there is one."""
    limit = research_view.MAX_KEYWORD_LENGTH
    if len(question) <= limit:
        return question
    whole_words = question[:limit + 1].rsplit(maxsplit=1)[0]
    # Text without spaces, such as Chinese, is cut at the limit itself.
    return whole_words if limit // 2 < len(whole_words) <= limit else question[:limit]


def _prepare_new_session(
    question: str,
    keyword: str,
    connectors: list[str],
    reddit_subreddit: str,
    t: Localizer,
) -> tuple[str, str, str, list[str], list[tuple[str, dict]], str | None]:
    question_clean = question.strip()
    keyword_clean = keyword.strip() or _keyword_from_question(question_clean)
    reddit_clean = reddit_subreddit.strip()
    selected = [connector for connector in connectors if connector in _SELECTABLE_CONNECTORS]
    error = None
    if not question_clean:
        error = t.text("web.research.new.error_question_required")
    elif len(question_clean) > research_view.MAX_QUESTION_LENGTH:
        error = t.text("web.research.new.error_question_too_long")
    elif reddit_clean and len(reddit_clean) > research_view.MAX_SUBREDDIT_LENGTH:
        error = t.text("web.research.new.error_reddit_invalid")

    proposed: list[tuple[str, dict]] = []
    if error is None:
        for connector_type in selected:
            if connector_type == "google_news_query":
                proposed.append((connector_type, {"query": keyword_clean}))
            elif connector_type == "hackernews_query":
                proposed.append((connector_type, {"query": keyword_clean, "sort": "relevance"}))
            elif connector_type == "hackernews_stories":
                proposed.append((connector_type, {"feed": "top"}))
            else:
                proposed.append((connector_type, {}))
        if reddit_clean:
            proposed.append(("reddit_subreddit", {"subreddit": reddit_clean}))
        if not proposed:
            error = t.text("web.research.new.error_no_source")

    normalized: list[tuple[str, dict]] = []
    if error is None:
        try:
            normalized = normalize_and_validate_sources(proposed)
        except ConnectorPolicyError:
            error = t.text("web.research.new.error_source_invalid")
    return (
        question_clean,
        keyword_clean,
        reddit_clean,
        selected,
        normalized,
        error,
    )


# ============================================================================
# List
# ============================================================================

@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def research_list(
    request: Request,
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    active = list_research_sessions(conn, ResearchSessionStatus.ACTIVE)
    archived = list_research_sessions(conn, ResearchSessionStatus.ARCHIVED)
    unread_ids = unread_completed_research_session_ids(conn)
    stats = research_view.load_session_stats(conn)

    def rows(sessions):
        return [
            research_view.build_session_row(
                s, t, is_unread=s.id in unread_ids, stats=stats.get(s.id))
            for s in sessions
        ]

    active_rows, archived_rows = rows(active), rows(archived)
    every_row = active_rows + archived_rows
    return render_workspace(request, t, "research_list.html", {
        "active_rows": active_rows,
        "archived_rows": archived_rows,
        "run_total": sum(row.run_count for row in every_row),
        "failed_run_total": sum(row.failed_run_count for row in every_row),
    })


# ============================================================================
# Create
# ============================================================================

def _render_new_form(request: Request, session: dict, t: Localizer, *, question: str = "",
                      keyword: str = "", reddit_subreddit: str = "",
                      selected_connectors: list[str] | None = None, error: str | None = None,
                      status_code: int = 200) -> HTMLResponse:
    selected = set(selected_connectors or [])
    connector_options = [
        {
            "connector_type": connector_type,
            "label": _connector_option_label(connector_type, t),
            "needs_keyword": connector_type in _QUERY_CONNECTORS,
            "checked": connector_type in selected,
        }
        for connector_type in _SELECTABLE_CONNECTORS
    ]
    return render_workspace(request, t, "research_new.html", {
        "csrf_token": session["csrf_token"],
        "question": question,
        "keyword": keyword,
        "reddit_subreddit": reddit_subreddit,
        "connector_options": connector_options,
        "error": error,
        "max_question_length": research_view.MAX_QUESTION_LENGTH,
        "max_keyword_length": research_view.MAX_KEYWORD_LENGTH,
        "max_subreddit_length": research_view.MAX_SUBREDDIT_LENGTH,
    }, status_code=status_code)


@router.get("/new", response_class=HTMLResponse)
def new_session_form(
    request: Request,
    session: dict = Depends(require_admin_session),
    t: Localizer = Depends(get_localizer),
):
    return _render_new_form(request, session, t)


@router.post("/new/preview", response_class=HTMLResponse)
def new_session_preview(
    request: Request,
    question: str = Form(...),
    keyword: str = Form(""),
    connectors: list[str] = Form([]),
    reddit_subreddit: str = Form(""),
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    t: Localizer = Depends(get_localizer),
):
    verify_csrf(session, csrf_token)
    (
        question_clean,
        keyword_clean,
        reddit_clean,
        selected,
        normalized,
        error,
    ) = _prepare_new_session(question, keyword, connectors, reddit_subreddit, t)
    if error is not None:
        return _render_new_form(
            request,
            session,
            t,
            question=question,
            keyword=keyword,
            reddit_subreddit=reddit_subreddit,
            selected_connectors=selected,
            error=error,
            status_code=400,
        )
    return render_workspace(
        request,
        t,
        "research_run_preview.html",
        {
            "csrf_token": session["csrf_token"],
            "mode": "new",
            "question": question_clean,
            "keyword": keyword_clean,
            "reddit_subreddit": reddit_clean,
            "selected_connectors": selected,
            "source_count": len(normalized),
            "max_minutes": int(MAX_RUN_DURATION.total_seconds() // 60),
            "max_rounds": MAX_REVISION_ROUNDS,
            "max_deep_fetches": MAX_DEEP_FETCHES_PER_RUN,
            "max_candidates_per_source": MAX_CANDIDATES_PER_SOURCE,
        },
    )


@router.post("/new")
def new_session_submit(
    request: Request,
    question: str = Form(...),
    keyword: str = Form(""),
    connectors: list[str] = Form([]),
    reddit_subreddit: str = Form(""),
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    verify_csrf(session, csrf_token)
    (
        question_clean,
        _keyword_clean,
        _reddit_clean,
        selected,
        normalized,
        error,
    ) = _prepare_new_session(question, keyword, connectors, reddit_subreddit, t)

    if error is not None:
        return _render_new_form(
            request, session, t, question=question, keyword=keyword,
            reddit_subreddit=reddit_subreddit, selected_connectors=selected, error=error,
            status_code=400)

    session_id, _run_id = create_research_session_with_sources(
        conn, question_clean, normalized, research_view.utcnow())
    return RedirectResponse(f"/research/{session_id}?draft_saved=true", status_code=303)


def _render_source_form(
    request: Request,
    session: dict,
    t: Localizer,
    session_id: RowId,
    *,
    question: str,
    source=None,
    connector_type: str = "google_news_query",
    value: str = "",
    error: str | None = None,
    status_code: int = 200,
):
    return render_workspace(
        request,
        t,
        "research_source_form.html",
        {
            "session_id": session_id,
            "question": question,
            "csrf_token": session["csrf_token"],
            "source": source,
            "connector_type": connector_type,
            "value": value,
            "connector_options": tuple(
                (name, _connector_option_label(name, t))
                for name in _SOURCE_FORM_CONNECTORS
            ),
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/{session_id}/sources/new", response_class=HTMLResponse)
def new_research_source(
    session_id: RowId,
    request: Request,
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    if not _sources_are_mutable(conn, session_id):
        return RedirectResponse(f"/research/{session_id}?action_error=source", status_code=303)
    return _render_source_form(
        request, session, t, session_id, question=_require_session(conn, session_id).question)


@router.post("/{session_id}/sources/new")
def create_research_source_submit(
    session_id: RowId,
    request: Request,
    connector_type: str = Form(...),
    value: str = Form(""),
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    verify_csrf(session, csrf_token)
    if not _sources_are_mutable(conn, session_id):
        return RedirectResponse(f"/research/{session_id}?action_error=source", status_code=303)
    if connector_type not in _SOURCE_FORM_CONNECTORS:
        connector_type = "google_news_query"
    try:
        proposed = _source_form_config(connector_type, value)
        normalized = normalize_and_validate_sources([(connector_type, proposed)])
        normalized_type, config = normalized[0]
        upsert_owner_research_source(
            conn,
            session_id,
            normalized_type,
            config,
            research_view.utcnow(),
        )
    except (ConnectorPolicyError, ValueError, sqlite3.IntegrityError):
        return _render_source_form(
            request,
            session,
            t,
            session_id,
            question=_require_session(conn, session_id).question,
            connector_type=connector_type,
            value=value,
            error=t.text("web.research.source_form.invalid"),
            status_code=400,
        )
    return RedirectResponse(f"/research/{session_id}?tab=plan&draft_saved=true", status_code=303)


@router.get("/{session_id}/sources/{source_id}/edit", response_class=HTMLResponse)
def edit_research_source(
    session_id: RowId,
    source_id: RowId,
    request: Request,
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    source = get_research_source(conn, source_id)
    owner_sources = list_research_sources(
        conn,
        session_id,
        origin=ResearchSourceOrigin.OWNER,
    )
    active_source_ids = {item.id for item in owner_sources}
    if (
        source is None
        or source.session_id != session_id
        or source.origin is not ResearchSourceOrigin.OWNER
        or source.id not in active_source_ids
    ):
        raise HTTPException(status_code=404, detail="Research Source not found")
    if not _sources_are_mutable(conn, session_id):
        return RedirectResponse(f"/research/{session_id}?action_error=source", status_code=303)
    return _render_source_form(
        request,
        session,
        t,
        session_id,
        question=_require_session(conn, session_id).question,
        source=source,
        connector_type=source.connector_type,
        value=_source_form_value(source.connector_type, source.config),
    )


@router.post("/{session_id}/sources/{source_id}/edit")
def edit_research_source_submit(
    session_id: RowId,
    source_id: RowId,
    request: Request,
    value: str = Form(""),
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    verify_csrf(session, csrf_token)
    source = get_research_source(conn, source_id)
    owner_sources = list_research_sources(
        conn,
        session_id,
        origin=ResearchSourceOrigin.OWNER,
    )
    active_source_ids = {item.id for item in owner_sources}
    if (
        source is None
        or source.session_id != session_id
        or source.origin is not ResearchSourceOrigin.OWNER
        or source.id not in active_source_ids
    ):
        raise HTTPException(status_code=404, detail="Research Source not found")
    if not _sources_are_mutable(conn, session_id):
        return RedirectResponse(f"/research/{session_id}?action_error=source", status_code=303)
    try:
        proposed = _source_form_config(source.connector_type, value)
        _, config = normalize_and_validate_sources(
            [(source.connector_type, proposed)]
        )[0]
        update_research_source(conn, source_id, config, research_view.utcnow())
    except (ConnectorPolicyError, ValueError, sqlite3.IntegrityError):
        return _render_source_form(
            request,
            session,
            t,
            session_id,
            question=_require_session(conn, session_id).question,
            source=source,
            connector_type=source.connector_type,
            value=value,
            error=t.text("web.research.source_form.invalid"),
            status_code=400,
        )
    return RedirectResponse(f"/research/{session_id}?tab=plan&draft_saved=true", status_code=303)


@router.post("/{session_id}/sources/{source_id}/delete")
def delete_research_source_submit(
    session_id: RowId,
    source_id: RowId,
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    source = get_research_source(conn, source_id)
    owner_sources = list_research_sources(
        conn,
        session_id,
        origin=ResearchSourceOrigin.OWNER,
    )
    active_source_ids = {item.id for item in owner_sources}
    if (
        source is None
        or source.session_id != session_id
        or source.origin is not ResearchSourceOrigin.OWNER
        or source.id not in active_source_ids
    ):
        raise HTTPException(status_code=404, detail="Research Source not found")
    if not _sources_are_mutable(conn, session_id):
        return RedirectResponse(f"/research/{session_id}?action_error=source", status_code=303)
    if len(owner_sources) <= 1:
        return RedirectResponse(f"/research/{session_id}?action_error=source", status_code=303)
    deactivate_research_source(conn, source_id)
    return RedirectResponse(f"/research/{session_id}?tab=plan", status_code=303)


# ============================================================================
# Detail
# ============================================================================

@router.get("/{session_id}", response_class=HTMLResponse)
def research_detail(
    session_id: RowId,
    request: Request,
    tab: str = "synthesis",
    page: int = 1,
    action_error: str | None = None,
    draft_saved: bool = False,
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    research_session = _require_session(conn, session_id)
    mark_research_session_viewed(conn, session_id, research_view.utcnow())
    active_tab = tab if tab in _TABS else "synthesis"
    run = _latest_run(conn, session_id)
    sources = list_research_sources(
        conn,
        session_id,
        origin=ResearchSourceOrigin.OWNER,
    )
    run_status_view = research_view.build_run_status_view(run, t)

    is_archived = research_session.status is ResearchSessionStatus.ARCHIVED
    has_active_run = run_status_view.is_pending
    can_edit_sources = not is_archived and not has_active_run
    latest_revision = get_latest_evidence_state_revision(conn, session_id)

    context = {
        "draft_saved": draft_saved and action_error is None,
        "session_id": session_id,
        "csrf_token": session["csrf_token"],
        "research_session": research_session,
        "question": research_session.question,
        "is_archived": is_archived,
        "active_tab": active_tab,
        "sources": research_view.build_source_rows(sources, t),
        "summary": research_view.build_session_summary(conn, session_id, len(sources), t),
        "run_status": run_status_view,
        "status_url": f"/research/{session_id}/status",
        "messages_status_url": f"/research/{session_id}/messages/status",
        "can_refresh": not is_archived and not has_active_run,
        "can_archive": (
            not is_archived
            and not has_active_run
            and not research_view.has_pending_chat_request(conn, session_id)
        ),
        "can_unarchive": is_archived,
        "can_mutate_evidence": not is_archived,
        "can_edit_sources": can_edit_sources,
        "can_retry_synthesis": (
            can_edit_sources
            and latest_revision is not None
            and bool(latest_revision.evidence_item_ids)
        ),
        "action_error_message": (
            t.text(_ACTION_ERROR_KEYS[action_error])
            if action_error in _ACTION_ERROR_KEYS else None
        ),
    }
    if active_tab == "synthesis":
        synthesis_document = research_view.load_synthesis_document(conn, session_id)
        synthesis_view = research_view.build_synthesis_tab_view(synthesis_document, t)
        conversation_view = research_view.build_conversation_view(
            conn, research_session, synthesis_document,
            research_view.evidence_all_excluded(conn, session_id), t)
        context.update({
            "synthesis": synthesis_view,
            "failed_sources": research_view.build_synthesis_failed_sources(
                conn, synthesis_document, t),
            "conversation": conversation_view,
            "cited_evidence": research_view.build_cited_evidence(
                conn, session_id,
                research_view.cited_evidence_ids(synthesis_view, conversation_view), t),
        })
    elif active_tab == "evidence":
        context["evidence"] = research_view.build_evidence_tab_view(
            conn, session_id, t, page=page)
    elif active_tab == "plan":
        context["plan_revisions"] = research_view.build_session_plan_views(conn, session_id, t)
    else:
        context["history"] = research_view.build_research_history_view(conn, session_id, t)
    return render_workspace(request, t, "research_detail.html", context)


@router.get("/{session_id}/status", response_class=HTMLResponse)
def research_status(
    session_id: RowId,
    request: Request,
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    research_session = _require_session(conn, session_id)
    run = _latest_run(conn, session_id)
    run_status_view = research_view.build_run_status_view(run, t)
    templates = request.app.state.templates
    response = templates.TemplateResponse(request, "_research_status.html", {
        "status_fragment_only": True,
        "run_status": run_status_view,
        "status_url": f"/research/{session_id}/status",
        "session_id": session_id,
        "csrf_token": session["csrf_token"],
        "is_archived": research_session.status is ResearchSessionStatus.ARCHIVED,
        "can_refresh": (
            research_session.status is ResearchSessionStatus.ACTIVE
            and not run_status_view.is_pending
        ),
    })
    if run_status_view.has_run and not run_status_view.is_pending:
        response.headers["HX-Refresh"] = "true"
    return response


@router.get("/{session_id}/messages/status", response_class=HTMLResponse)
def research_messages_status(
    session_id: RowId,
    request: Request,
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    research_session = _require_session(conn, session_id)
    synthesis_document = research_view.load_synthesis_document(conn, session_id)
    conversation_view = research_view.build_conversation_view(
        conn, research_session, synthesis_document,
        research_view.evidence_all_excluded(conn, session_id), t)
    templates = request.app.state.templates
    response = templates.TemplateResponse(request, "_research_conversation.html", {
        "conversation_fragment_only": True,
        "conversation": conversation_view,
        "session_id": session_id,
        "csrf_token": session["csrf_token"],
        "messages_status_url": f"/research/{session_id}/messages/status",
    })
    # Only a pending reply polls, so a settled answer here means the reply just landed. Reload so
    # the citations it added get their cards in the side column.
    if not conversation_view.has_pending_request:
        response.headers["HX-Refresh"] = "true"
    return response


# ============================================================================
# Run lifecycle: refresh / cancel
# ============================================================================

@router.get("/{session_id}/refresh-preview", response_class=HTMLResponse)
def research_refresh_preview(
    session_id: RowId,
    request: Request,
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    if not _sources_are_mutable(conn, session_id):
        return RedirectResponse(
            f"/research/{session_id}?action_error=refresh",
            status_code=303,
        )
    research_session = _require_session(conn, session_id)
    return render_workspace(
        request,
        t,
        "research_run_preview.html",
        {
            "csrf_token": session["csrf_token"],
            "mode": "refresh",
            "session_id": session_id,
            "question": research_session.question,
            "source_count": len(list_research_sources(
                conn,
                session_id,
                origin=ResearchSourceOrigin.OWNER,
            )),
            "max_minutes": int(MAX_RUN_DURATION.total_seconds() // 60),
            "max_rounds": MAX_REVISION_ROUNDS,
            "max_deep_fetches": MAX_DEEP_FETCHES_PER_RUN,
            "max_candidates_per_source": MAX_CANDIDATES_PER_SOURCE,
        },
    )


@router.post("/{session_id}/refresh")
def research_refresh(
    session_id: RowId,
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    research_session = _require_session(conn, session_id)
    run = _latest_run(conn, session_id)
    if (research_session.status is not ResearchSessionStatus.ACTIVE
            or (run is not None and run.status in (
                ResearchRunStatus.PENDING, ResearchRunStatus.PROCESSING))):
        return RedirectResponse(
            f"/research/{session_id}?action_error=refresh", status_code=303)
    try:
        enqueue_research_run(conn, session_id, research_view.utcnow())
    except ValueError:
        return RedirectResponse(
            f"/research/{session_id}?action_error=refresh", status_code=303)
    touch_research_session_activity(conn, session_id, research_view.utcnow())
    return RedirectResponse(f"/research/{session_id}", status_code=303)


@router.post("/{session_id}/retry-synthesis")
def research_retry_synthesis(
    session_id: RowId,
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    if not _sources_are_mutable(conn, session_id):
        return RedirectResponse(
            f"/research/{session_id}?action_error=synthesis",
            status_code=303,
        )
    revision = get_latest_evidence_state_revision(conn, session_id)
    if revision is None or not revision.evidence_item_ids:
        return RedirectResponse(
            f"/research/{session_id}?action_error=synthesis",
            status_code=303,
        )
    try:
        enqueue_research_run(
            conn,
            session_id,
            research_view.utcnow(),
            run_kind="synthesis",
        )
    except ValueError:
        return RedirectResponse(
            f"/research/{session_id}?action_error=synthesis",
            status_code=303,
        )
    touch_research_session_activity(conn, session_id, research_view.utcnow())
    return RedirectResponse(f"/research/{session_id}", status_code=303)


@router.post("/{session_id}/cancel")
def research_cancel(
    session_id: RowId,
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    _require_session(conn, session_id)
    run = _latest_run(conn, session_id)
    if run is None or run.status not in (
            ResearchRunStatus.PENDING, ResearchRunStatus.PROCESSING):
        return RedirectResponse(
            f"/research/{session_id}?action_error=cancel", status_code=303)
    if not request_cancel_research_run(conn, run.id):
        return RedirectResponse(
            f"/research/{session_id}?action_error=cancel", status_code=303)
    return RedirectResponse(f"/research/{session_id}", status_code=303)


# ============================================================================
# Evidence exclude / restore
# ============================================================================

def _evidence_return_url(session_id: int, return_to: str, page: int, *,
                         failed: bool = False) -> str:
    """Back to the conclusion (its citation card) or to the same Evidence page. Only these two
    fixed destinations exist, so the posted values can never steer the redirect elsewhere."""
    if return_to == "synthesis":
        url = f"/research/{session_id}"
        return f"{url}?action_error=evidence" if failed else url
    url = f"/research/{session_id}?tab=evidence"
    if page > 1:
        url += f"&page={page}"
    return f"{url}&action_error=evidence" if failed else url


@router.post("/{session_id}/evidence/{item_id}/exclude")
def research_evidence_exclude(
    session_id: RowId,
    item_id: RowId,
    csrf_token: str = Form(...),
    return_to: str = Form("evidence"),
    page: int = Form(1),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    research_session = _require_session(conn, session_id)
    if research_session.status is not ResearchSessionStatus.ACTIVE:
        return RedirectResponse(
            _evidence_return_url(session_id, return_to, page, failed=True), status_code=303)
    try:
        exclude_evidence_item(conn, session_id, item_id, research_view.utcnow())
    except (SynthesisError, ValueError):
        return RedirectResponse(
            _evidence_return_url(session_id, return_to, page, failed=True), status_code=303)
    return RedirectResponse(_evidence_return_url(session_id, return_to, page), status_code=303)


@router.post("/{session_id}/evidence/{item_id}/restore")
def research_evidence_restore(
    session_id: RowId,
    item_id: RowId,
    csrf_token: str = Form(...),
    return_to: str = Form("evidence"),
    page: int = Form(1),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    research_session = _require_session(conn, session_id)
    if research_session.status is not ResearchSessionStatus.ACTIVE:
        return RedirectResponse(
            _evidence_return_url(session_id, return_to, page, failed=True), status_code=303)
    try:
        restore_evidence_item(conn, session_id, item_id, research_view.utcnow())
    except (SynthesisError, ValueError):
        return RedirectResponse(
            _evidence_return_url(session_id, return_to, page, failed=True), status_code=303)
    return RedirectResponse(_evidence_return_url(session_id, return_to, page), status_code=303)


# ============================================================================
# Conversation
# ============================================================================

@router.post("/{session_id}/messages")
def research_messages_submit(
    session_id: RowId,
    content: str = Form(...),
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    _require_session(conn, session_id)
    try:
        submit_owner_message(conn, session_id, content, research_view.utcnow())
    except ConversationError:
        return RedirectResponse(
            f"/research/{session_id}?action_error=message", status_code=303)
    touch_research_session_activity(conn, session_id, research_view.utcnow())
    return RedirectResponse(f"/research/{session_id}?draft_saved=true", status_code=303)


# ============================================================================
# Archive / unarchive / delete
# ============================================================================

@router.post("/{session_id}/archive")
def research_archive(
    session_id: RowId,
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    _require_session(conn, session_id)
    try:
        archive_research_session(conn, session_id, research_view.utcnow())
    except ValueError:
        return RedirectResponse(
            f"/research/{session_id}?action_error=archive", status_code=303)
    return RedirectResponse(f"/research/{session_id}", status_code=303)


@router.post("/{session_id}/unarchive")
def research_unarchive(
    session_id: RowId,
    csrf_token: str = Form(...),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
):
    verify_csrf(session, csrf_token)
    _require_session(conn, session_id)
    try:
        unarchive_research_session(conn, session_id, research_view.utcnow())
    except ValueError:
        return RedirectResponse(
            f"/research/{session_id}?action_error=unarchive", status_code=303)
    return RedirectResponse(f"/research/{session_id}", status_code=303)


@router.post("/{session_id}/delete")
def research_delete(
    session_id: RowId,
    csrf_token: str = Form(...),
    confirmation: str = Form(""),
    session: dict = Depends(require_admin_session),
    conn: sqlite3.Connection = Depends(get_db),
    t: Localizer = Depends(get_localizer),
):
    verify_csrf(session, csrf_token)
    _require_session(conn, session_id)
    # A hard delete cannot be undone, so it needs the typed word, like the admin's deletes.
    if confirmation.strip().casefold() != t.text("web.workspace.session.delete_word").casefold():
        return RedirectResponse(
            f"/research/{session_id}?action_error=delete", status_code=303)
    if not hard_delete_research_session(conn, session_id):
        return RedirectResponse(
            f"/research/{session_id}?action_error=delete", status_code=303)
    return RedirectResponse("/research", status_code=303)
