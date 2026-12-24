# src/beehive/web/research_view.py
"""View-model + presentation Module for the owner-only Research workspace (web/research.py's
route bodies stay thin and call only into here for anything that turns repository/domain rows
into template-safe data). This module owns every safety-sensitive rendering decision so it lives
in exactly one place:

1. Templates must NEVER receive a raw stored JSON blob, an Evidence Item's `full_text`, a worker
   `claim_token`, or Conversation Memory content -- every function below returns typed,
   already-validated dataclasses/dicts built from repository rows, and a malformed stored value
   (a corrupt `plan_json`, an unknown enum) degrades to a localized "unavailable" shape exactly
   like web/deep_read_view.py's own DeepReadCacheError convention, never a raw exception or the
   raw stored text. The one deliberate exception is a FAILED Research Run's own `error_detail`:
   `build_run_status_view` exposes it as its own labelled technical/diagnostic field (never
   folded into `error_message`'s localized copy), because it is already sanitized at the one
   place it is ever written -- orchestrator.py's synthesis-failure capture and collector/
   research_worker.py's `_classify_error` both store only the causing exception's own type name
   and message, capped (`research.limits.MAX_ERROR_DETAIL_LENGTH`), never the Research Question,
   evidence, or a raw prompt.
2. Every external citation/source link is built through link_safety.safe_external_href -- an
   invalid scheme degrades to a non-link ("#") rather than ever being rendered as-is.
3. Conversation Message content is the one place stored text embeds citation markers
   (`beehive.research.conversation._render_reply_content`'s "[N]" convention) -- `build_message_
   view` is the only place that text is parsed, and a bracket number that is not one of the
   message's own persisted citations is rendered back as inert plain text, never linked and
   never treated as an error worth surfacing.
4. Research Synthesis claims never embed citation markers in `text` (each claim's citations are
   already a separate, resolved list -- see `beehive.research.synthesis.SynthesisFinding`), so
   `build_synthesis_view` only ever needs to attach citation links after the claim text, never
   parse it."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from beehive.db.evidence_clusters import list_evidence_clusters
from beehive.db.evidence_curation import list_evidence_curation
from beehive.db.evidence_items import get_evidence_items
from beehive.db.evidence_state import (get_latest_evidence_state_revision,
                                        is_current_evidence)
from beehive.db.research_chat_requests import (ChatRequest, ChatRequestStatus,
                                                get_active_chat_request, list_chat_requests)
from beehive.db.research_messages import list_message_citations, list_messages
from beehive.db.research_plan_revisions import list_plan_revisions
from beehive.db.research_snapshots import list_snapshot_item_ids, list_snapshots
from beehive.db.research_sources import list_research_sources
from beehive.db.research_syntheses import list_syntheses
from beehive.domain.research import (ConversationMessage, ConversationRole, EvidenceItem,
                                      EvidenceQuality, EvidenceSnapshotStatus, ResearchRun,
                                      ResearchRunPhase, ResearchRunStatus, ResearchSession,
                                      ResearchSessionStatus, ResearchSource)
from beehive.localization import Localizer
from beehive.research.synthesis import ResearchSynthesisDocument, build_document
from beehive.source_labels import source_label
from beehive.web.formatting import host_local_time_label, relative_time
from beehive.web.link_safety import safe_external_href

# Evidence snippet display bound: independent of research.limits' prompt-projection bounds --
# this only ever trims what the Owner is shown in the Evidence tab, never what is stored or fed
# to a prompt.
MAX_SNIPPET_DISPLAY_CHARS = 320

# Research Question / search keyword display/report bounds shared with web/research.py's create-
# session form validation, kept here since both the form and its rendered summary need the same
# ceiling.
MAX_QUESTION_LENGTH = 500
MAX_KEYWORD_LENGTH = 200
MAX_SUBREDDIT_LENGTH = 100

_CITATION_MARKER_RE = re.compile(r"\[(\d+)\]")


# ============================================================================
# Small localized labels
# ============================================================================

def quality_label(quality: EvidenceQuality, t: Localizer) -> str:
    return t.text(f"web.research.quality.{quality.value}")


def session_status_label(status: ResearchSessionStatus, t: Localizer) -> str:
    return t.text(f"web.research.session_status.{status.value}")


def run_status_label(status: ResearchRunStatus, t: Localizer) -> str:
    return t.text(f"web.research.run_status.{status.value}")


def run_phase_label(phase: ResearchRunPhase | None, t: Localizer) -> str:
    if phase is None:
        return t.text("web.research.phase.none")
    return t.text(f"web.research.phase.{phase.value}")


def _truncate(text: str, max_chars: int) -> str:
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return stripped
    return stripped[:max_chars].rstrip() + "…"


def _connector_label(connector_type: str, config: dict, t: Localizer) -> str:
    """The shared Source label, except a news search, which research names as a search."""
    if connector_type == "google_news_query":
        return t.text("web.research.connector.google_news_query", query=config.get("query", ""))
    return source_label(connector_type, config, t)


def _publisher_label(source: ResearchSource | None, item: EvidenceItem, t: Localizer) -> str:
    """The Evidence Item's own originating publisher -- distinct from which connector collected
    it. Google News' raw_metadata carries the actual outlet name when present; every other
    connector type falls back to its own connector label (a subreddit community, an official
    institution's name, or Hacker News' own feed/query label)."""
    if source is not None and source.connector_type == "google_news_query":
        source_name = item.raw_metadata.get("source_name") if item.raw_metadata else None
        if isinstance(source_name, str) and source_name.strip():
            return source_name.strip()
    if source is not None:
        return _connector_label(source.connector_type, source.config, t)
    return t.text("web.research.evidence.publisher_unknown")


# ============================================================================
# Research Session list
# ============================================================================

@dataclass(frozen=True)
class SessionRowView:
    id: int
    question: str
    status_label: str
    is_archived: bool
    last_activity_label: str
    detail_url: str
    is_unread: bool = False
    run_count: int = 0
    failed_run_count: int = 0
    last_run_id: int | None = None
    last_run_status: str | None = None
    last_run_status_label: str | None = None
    evidence_count: int = 0
    synthesis_version: int | None = None


@dataclass(frozen=True)
class SessionStats:
    run_count: int = 0
    failed_run_count: int = 0
    last_run_id: int | None = None
    last_run_status: str | None = None
    evidence_count: int = 0
    synthesis_version: int | None = None


# Evidence is counted in the latest sealed snapshot, the same set the Evidence page lists.
_SESSION_STATS_SQL = """
SELECT s.id AS session_id,
  (SELECT COUNT(*) FROM research_runs r WHERE r.session_id = s.id) AS run_count,
  (SELECT COUNT(*) FROM research_runs r WHERE r.session_id = s.id AND r.status = 'failed')
    AS failed_run_count,
  (SELECT r.id FROM research_runs r WHERE r.session_id = s.id ORDER BY r.id DESC LIMIT 1)
    AS last_run_id,
  (SELECT r.status FROM research_runs r WHERE r.session_id = s.id ORDER BY r.id DESC LIMIT 1)
    AS last_run_status,
  (SELECT COUNT(*) FROM research_snapshot_items i WHERE i.snapshot_id = (
     SELECT sn.id FROM research_snapshots sn WHERE sn.session_id = s.id AND sn.status = 'sealed'
     ORDER BY sn.sequence_number DESC LIMIT 1)) AS evidence_count,
  (SELECT MAX(y.version) FROM research_syntheses y WHERE y.session_id = s.id)
    AS synthesis_version
FROM research_sessions s
"""


def load_session_stats(conn, session_id: int | None = None) -> dict[int, SessionStats]:
    """Run, evidence and conclusion counts per Research Session, in one query."""
    sql, params = _SESSION_STATS_SQL, ()
    if session_id is not None:
        sql, params = _SESSION_STATS_SQL + " WHERE s.id = ?", (session_id,)
    return {
        row["session_id"]: SessionStats(
            run_count=row["run_count"],
            failed_run_count=row["failed_run_count"],
            last_run_id=row["last_run_id"],
            last_run_status=row["last_run_status"],
            evidence_count=row["evidence_count"],
            synthesis_version=row["synthesis_version"],
        )
        for row in conn.execute(sql, params).fetchall()
    }


def build_session_row(
    session: ResearchSession,
    t: Localizer,
    *,
    is_unread: bool = False,
    stats: SessionStats | None = None,
) -> SessionRowView:
    stats = stats or SessionStats()
    return SessionRowView(
        id=session.id,
        question=_truncate(session.question, MAX_QUESTION_LENGTH),
        status_label=session_status_label(session.status, t),
        is_archived=session.status is ResearchSessionStatus.ARCHIVED,
        last_activity_label=relative_time(session.last_activity_at.isoformat(), t),
        detail_url=f"/research/{session.id}",
        is_unread=is_unread,
        run_count=stats.run_count,
        failed_run_count=stats.failed_run_count,
        last_run_id=stats.last_run_id,
        last_run_status=stats.last_run_status,
        last_run_status_label=(
            t.text(f"web.research.run_status.{stats.last_run_status}")
            if stats.last_run_status else None
        ),
        evidence_count=stats.evidence_count,
        synthesis_version=stats.synthesis_version,
    )


# ============================================================================
# Run status widget (polled by GET /research/{id}/status)
# ============================================================================

_NON_TERMINAL_RUN_STATUSES = frozenset({ResearchRunStatus.PENDING, ResearchRunStatus.PROCESSING})


@dataclass(frozen=True)
class RunStatusView:
    has_run: bool
    is_pending: bool
    status_label: str
    phase_label: str | None
    requested_at_label: str
    can_cancel: bool
    error_message: str | None
    error_detail: str | None
    run_id: int | None = None


_RUN_ERROR_KEYS = frozenset({
    "synthesis_failed", "deadline_exceeded", "no_evidence_collected",
    "sealed_snapshot_missing_revision", "all_sources_failed",
})


def run_error_reason(error_code: str | None, t: Localizer) -> str:
    """Never reads a run's error_detail (a raw internal string) -- only the safe, closed set of
    error_code values maps to localized copy; anything else (including a missing/unrecognized
    code, such as the worker's exception type names) degrades to one generic message."""
    if error_code in _RUN_ERROR_KEYS:
        return t.text(f"web.research.run_error.{error_code}")
    return t.text("web.research.run_error.generic")


def _run_error_message(run: ResearchRun, t: Localizer) -> str | None:
    if run.status is not ResearchRunStatus.FAILED:
        return None
    return run_error_reason(run.error_code, t)


def _run_error_detail(run: ResearchRun) -> str | None:
    """The one deliberate reader of `run.error_detail` in this module -- see the module
    docstring's rule 1 for why this is safe: it is already capped to the causing exception's own
    type name and message, never the Research Question, evidence, or a raw prompt. Returned only
    for a FAILED run (matches `domain.research.ResearchRun.__post_init__`'s own invariant that
    error_code/error_detail are only ever set alongside FAILED), and only when a value was
    actually captured -- older rows (or a failure path that never captures one, e.g. a lost
    claim) still show only `error_message`'s generic copy with no technical detail beneath it."""
    if run.status is not ResearchRunStatus.FAILED:
        return None
    return run.error_detail


def build_run_status_view(run: ResearchRun | None, t: Localizer) -> RunStatusView:
    if run is None:
        return RunStatusView(
            has_run=False, is_pending=False, status_label="", phase_label=None,
            requested_at_label="", can_cancel=False, error_message=None, error_detail=None)
    is_pending = run.status in _NON_TERMINAL_RUN_STATUSES
    return RunStatusView(
        run_id=run.id,
        has_run=True,
        is_pending=is_pending,
        status_label=run_status_label(run.status, t),
        phase_label=run_phase_label(run.phase, t) if run.status is ResearchRunStatus.PROCESSING
        else None,
        requested_at_label=relative_time(run.requested_at.isoformat(), t),
        can_cancel=is_pending and not run.cancel_requested,
        error_message=_run_error_message(run, t),
        error_detail=_run_error_detail(run),
    )


# ============================================================================
# Plan tab: strict parsing of stored plan_json, degrading safely on any malformed row
# ============================================================================

@dataclass(frozen=True)
class PlanSourceView:
    label: str
    rationale: str


@dataclass(frozen=True)
class PlanRevisionView:
    version: int
    summary: str
    sources: tuple[PlanSourceView, ...]
    is_available: bool
    created_at_label: str
    run_id: int = 0


def _parse_plan_sources(raw_sources: object, t: Localizer) -> tuple[PlanSourceView, ...] | None:
    if not isinstance(raw_sources, list):
        return None
    views = []
    for raw_source in raw_sources:
        if not isinstance(raw_source, dict):
            return None
        connector_type = raw_source.get("connector_type")
        config = raw_source.get("config")
        rationale = raw_source.get("rationale")
        if (not isinstance(connector_type, str) or not isinstance(config, dict)
                or not isinstance(rationale, str)):
            return None
        views.append(PlanSourceView(
            label=_connector_label(connector_type, config, t),
            rationale=_truncate(rationale, 300)))
    return tuple(views)


def build_plan_revision_view(run_id: int, plan_json: str, is_validated: bool, version: int,
                              created_at: datetime, t: Localizer) -> PlanRevisionView:
    """Strictly parses one stored plan_json row (written by
    beehive.research.orchestrator._plan_to_json: {"plan_summary": str, "sources": [{
    "connector_type", "config", "rationale"}, ...]}). Any malformed shape -- not validated,
    corrupt JSON, wrong field types -- degrades to a localized "unavailable" PlanRevisionView
    (is_available=False) rather than raising or ever exposing the raw JSON to a template."""
    unavailable = PlanRevisionView(
        version=version, summary=t.text("web.research.plan.unavailable"), sources=(),
        is_available=False, created_at_label=host_local_time_label(created_at.isoformat()),
        run_id=run_id)
    if not is_validated:
        return unavailable
    try:
        data = json.loads(plan_json)
    except (TypeError, ValueError):
        return unavailable
    if not isinstance(data, dict):
        return unavailable
    summary = data.get("plan_summary")
    if not isinstance(summary, str) or not summary.strip():
        return unavailable
    sources = _parse_plan_sources(data.get("sources"), t)
    if sources is None:
        return unavailable
    return PlanRevisionView(
        version=version, summary=_truncate(summary, 600), sources=sources, is_available=True,
        created_at_label=host_local_time_label(created_at.isoformat()), run_id=run_id)


def build_plan_views(conn, run_id: int, t: Localizer) -> tuple[PlanRevisionView, ...]:
    revisions = list_plan_revisions(conn, run_id)
    return tuple(
        build_plan_revision_view(
            run_id, r.plan_json, r.is_validated, r.version, r.created_at, t)
        for r in revisions)


def build_session_plan_views(
    conn,
    session_id: int,
    t: Localizer,
) -> tuple[PlanRevisionView, ...]:
    rows = conn.execute(
        "SELECT id FROM research_runs WHERE session_id = ? ORDER BY id DESC",
        (session_id,),
    ).fetchall()
    return tuple(
        view
        for row in rows
        for view in reversed(build_plan_views(conn, row["id"], t))
    )


# ============================================================================
# Evidence tab: clusters + standalone items, quality/publisher/state, exclude/restore actions
# ============================================================================

@dataclass(frozen=True)
class EvidenceItemView:
    id: int
    citation_number: int
    title: str
    snippet: str
    publisher: str
    quality_label: str
    href: str
    is_excluded: bool
    exclude_url: str
    restore_url: str


@dataclass(frozen=True)
class EvidenceClusterView:
    key: str
    is_duplicate_group: bool
    items: tuple[EvidenceItemView, ...]


def _sources_by_id(conn, session_id: int) -> dict[int, ResearchSource]:
    return {
        source.id: source
        for source in list_research_sources(conn, session_id, include_inactive=True)
    }


def _latest_sealed_snapshot_id(conn, session_id: int) -> int | None:
    for snapshot in reversed(list_snapshots(conn, session_id)):
        if snapshot.status is EvidenceSnapshotStatus.SEALED:
            return snapshot.id
    return None


def _build_evidence_item_view(
        item: EvidenceItem, source: ResearchSource | None, is_excluded: bool, session_id: int,
        t: Localizer) -> EvidenceItemView:
    return EvidenceItemView(
        id=item.id,
        citation_number=item.citation_number,
        title=item.title,
        snippet=_truncate(item.snippet, MAX_SNIPPET_DISPLAY_CHARS),
        publisher=_publisher_label(source, item, t),
        quality_label=quality_label(item.quality, t),
        href=safe_external_href(item.url),
        is_excluded=is_excluded,
        exclude_url=f"/research/{session_id}/evidence/{item.id}/exclude",
        restore_url=f"/research/{session_id}/evidence/{item.id}/restore",
    )


@dataclass(frozen=True)
class EvidenceTabView:
    clusters: tuple[EvidenceClusterView, ...]
    has_any_evidence: bool
    all_excluded: bool
    total_items: int = 0
    page: int = 1
    total_pages: int = 1
    has_prev: bool = False
    has_next: bool = False


_EVIDENCE_PAGE_SIZE = 10


def build_evidence_tab_view(conn, session_id: int, t: Localizer, page: int = 1) -> EvidenceTabView:
    snapshot_id = _latest_sealed_snapshot_id(conn, session_id)
    if snapshot_id is None:
        return EvidenceTabView(clusters=(), has_any_evidence=False, all_excluded=False)

    item_ids = list_snapshot_item_ids(conn, snapshot_id)
    if not item_ids:
        return EvidenceTabView(clusters=(), has_any_evidence=False, all_excluded=False)

    items_by_id = get_evidence_items(conn, item_ids)
    curation = list_evidence_curation(conn, item_ids)
    sources_by_id = _sources_by_id(conn, session_id)

    def _is_excluded(item_id: int) -> bool:
        entry = curation.get(item_id)
        return entry is not None and entry.is_excluded

    ordered_ids = sorted(item_ids, key=lambda i: items_by_id[i].citation_number
                          if i in items_by_id else 0)
    clusters_raw = list_evidence_clusters(conn, snapshot_id)
    cluster_of: dict[int, int] = {}
    for cluster in clusters_raw:
        for member_id in cluster.evidence_item_ids:
            cluster_of[member_id] = cluster.id

    seen: set[int] = set()
    cluster_views: list[EvidenceClusterView] = []
    for cluster in clusters_raw:
        member_ids = [i for i in cluster.evidence_item_ids if i in items_by_id]
        if not member_ids or all(i in seen for i in member_ids):
            continue
        seen.update(member_ids)
        member_ids_sorted = sorted(member_ids, key=lambda i: items_by_id[i].citation_number)
        views = tuple(
            _build_evidence_item_view(
                items_by_id[i], sources_by_id.get(items_by_id[i].research_source_id),
                _is_excluded(i), session_id, t)
            for i in member_ids_sorted)
        cluster_views.append(EvidenceClusterView(
            key=f"cluster-{cluster.id}", is_duplicate_group=True, items=views))

    for item_id in ordered_ids:
        if item_id in seen or item_id not in items_by_id:
            continue
        seen.add(item_id)
        view = _build_evidence_item_view(
            items_by_id[item_id], sources_by_id.get(items_by_id[item_id].research_source_id),
            _is_excluded(item_id), session_id, t)
        cluster_views.append(EvidenceClusterView(
            key=f"item-{item_id}", is_duplicate_group=False, items=(view,)))

    # Re-sort the final list by each group's lowest citation_number so clustered and standalone
    # entries interleave in one stable, citation-number-ascending reading order.
    cluster_views.sort(key=lambda c: min(v.citation_number for v in c.items))

    revision = get_latest_evidence_state_revision(conn, session_id)
    active_ids = set(revision.evidence_item_ids) if revision is not None else set()
    all_excluded = len(item_ids) > 0 and not active_ids

    # Evidence sets can grow into the thousands over repeated refreshes, so only one page of
    # clusters is ever sent to the template; total_items still counts every item across all
    # pages so the header's result-stat count stays accurate regardless of the current page.
    total_items = sum(len(c.items) for c in cluster_views)
    total_pages = max(1, math.ceil(len(cluster_views) / _EVIDENCE_PAGE_SIZE))
    safe_page = min(max(page, 1), total_pages)
    start = (safe_page - 1) * _EVIDENCE_PAGE_SIZE
    page_clusters = cluster_views[start:start + _EVIDENCE_PAGE_SIZE]

    return EvidenceTabView(
        clusters=tuple(page_clusters), has_any_evidence=True, all_excluded=all_excluded,
        total_items=total_items, page=safe_page, total_pages=total_pages,
        has_prev=safe_page > 1, has_next=safe_page < total_pages)


def evidence_all_excluded(conn, session_id: int) -> bool:
    """True when the latest sealed snapshot has items but the Owner excluded every one of them.
    The same rule as build_evidence_tab_view, without loading a single Evidence Item."""
    snapshot_id = _latest_sealed_snapshot_id(conn, session_id)
    if snapshot_id is None or not list_snapshot_item_ids(conn, snapshot_id):
        return False
    revision = get_latest_evidence_state_revision(conn, session_id)
    return revision is None or not revision.evidence_item_ids


def build_cited_evidence(
        conn, session_id: int, item_ids: list[int], t: Localizer) -> tuple[EvidenceItemView, ...]:
    """The Evidence Items a conclusion or reply cites, for the side column's citation cards.
    Excluded state comes from the same curation table the Evidence page reads."""
    wanted = sorted(set(item_ids))
    if not wanted:
        return ()
    items_by_id = get_evidence_items(conn, wanted)
    curation = list_evidence_curation(conn, list(items_by_id))
    sources_by_id = _sources_by_id(conn, session_id)
    views = [
        _build_evidence_item_view(
            item, sources_by_id.get(item.research_source_id),
            item_id in curation and curation[item_id].is_excluded, session_id, t)
        for item_id, item in items_by_id.items()
        if item.session_id == session_id
    ]
    return tuple(sorted(views, key=lambda view: view.citation_number))


# ============================================================================
# Synthesis tab: wraps beehive.research.synthesis.ResearchSynthesisDocument for rendering
# ============================================================================

@dataclass(frozen=True)
class CitationLinkView:
    citation_number: int
    title: str
    href: str
    quality_label: str
    evidence_item_id: int = 0


@dataclass(frozen=True)
class SynthesisFindingView:
    text: str
    citations: tuple[CitationLinkView, ...]


@dataclass(frozen=True)
class SynthesisTabView:
    has_synthesis: bool
    version: int | None
    sufficiency_label: str | None
    bottom_line: tuple[SynthesisFindingView, ...]
    key_findings: tuple[SynthesisFindingView, ...]
    source_agreements: tuple[SynthesisFindingView, ...]
    source_conflicts: tuple[SynthesisFindingView, ...]
    unknowns: tuple[SynthesisFindingView, ...]
    evidence_coverage: tuple[SynthesisFindingView, ...]
    model_knowledge: tuple[str, ...]
    created_at_label: str | None
    created_at: str | None = None


def _finding_view(finding, t: Localizer) -> SynthesisFindingView:
    return SynthesisFindingView(
        text=finding.text,
        citations=tuple(
            CitationLinkView(
                citation_number=c.citation_number, title=c.title,
                href=safe_external_href(c.url), quality_label=quality_label(c.quality, t),
                evidence_item_id=c.evidence_item_id)
            for c in finding.citations),
    )


def build_synthesis_tab_view(document: ResearchSynthesisDocument | None,
                              t: Localizer) -> SynthesisTabView:
    if document is None:
        return SynthesisTabView(
            has_synthesis=False, version=None, sufficiency_label=None, bottom_line=(),
            key_findings=(), source_agreements=(), source_conflicts=(), unknowns=(),
            evidence_coverage=(), model_knowledge=(), created_at_label=None)
    return SynthesisTabView(
        has_synthesis=True,
        version=document.version,
        sufficiency_label=t.text(f"web.research.sufficiency.{document.sufficiency_state.value}"),
        bottom_line=tuple(_finding_view(f, t) for f in document.bottom_line),
        key_findings=tuple(_finding_view(f, t) for f in document.key_findings),
        source_agreements=tuple(_finding_view(f, t) for f in document.source_agreements),
        source_conflicts=tuple(_finding_view(f, t) for f in document.source_conflicts),
        unknowns=tuple(_finding_view(f, t) for f in document.unknowns),
        evidence_coverage=tuple(_finding_view(f, t) for f in document.evidence_coverage),
        model_knowledge=tuple(note.text for note in document.model_knowledge),
        created_at_label=host_local_time_label(document.created_at.isoformat()),
        created_at=document.created_at.isoformat(),
    )


def _failed_source_labels(
        source_failures_json: str | None, sources_by_id: dict[int, ResearchSource],
        t: Localizer) -> tuple[str, ...]:
    """The sources a run recorded an error for, each named once. The stored error text is not
    shown."""
    labels = []
    for failure in json.loads(source_failures_json or "[]"):
        source = sources_by_id.get(failure["research_source_id"])
        labels.append(_connector_label(
            failure["connector_type"], source.config if source is not None else {}, t))
    return tuple(dict.fromkeys(labels))


def build_synthesis_failed_sources(
        conn, document: ResearchSynthesisDocument | None, t: Localizer) -> tuple[str, ...]:
    """The sources that had errors in the run that collected the conclusion's evidence."""
    if document is None:
        return ()
    row = conn.execute(
        "SELECT r.session_id, r.source_failures_json FROM research_evidence_state_revisions er "
        "JOIN research_snapshots sn ON sn.id = er.snapshot_id "
        "JOIN research_runs r ON r.id = sn.run_id WHERE er.id = ?",
        (document.evidence_state_revision_id,),
    ).fetchone()
    if row is None:
        return ()
    return _failed_source_labels(
        row["source_failures_json"], _sources_by_id(conn, row["session_id"]), t)


def load_synthesis_document(conn, session_id: int) -> ResearchSynthesisDocument | None:
    syntheses = list_syntheses(conn, session_id)
    if not syntheses:
        return None
    return build_document(conn, syntheses[-1])


# ============================================================================
# Conversation: message list with safe inline citation segments
# ============================================================================

@dataclass(frozen=True)
class CitationSegment:
    kind: str  # "text" | "citation"
    text: str = ""
    citation_number: int = 0
    href: str = "#"
    title: str = ""
    quality_label: str = ""
    evidence_item_id: int = 0


@dataclass(frozen=True)
class MessageView:
    id: int
    role: str  # "owner" | "assistant"
    status: str  # "pending" | "ready" | "failed"
    segments: tuple[CitationSegment, ...]
    created_at_label: str
    created_at: str = ""


def _build_citation_segments(
        content: str, citation_numbers_to_item: dict[int, EvidenceItem],
        t: Localizer) -> tuple[CitationSegment, ...]:
    """Splits `content` on the "[N]" markers beehive.research.conversation._render_reply_content
    writes, turning each marker into a link ONLY when N is one of this exact message's own
    persisted citation_numbers (from research_message_citations); any other bracketed number --
    invented, a stray typed "[3]" in an owner's own free-text question, or a marker whose
    Evidence Item could not be resolved -- is left as inert plain text, never linked and never
    escalated to an error state."""
    segments: list[CitationSegment] = []
    last_end = 0
    for match in _CITATION_MARKER_RE.finditer(content):
        number = int(match.group(1))
        item = citation_numbers_to_item.get(number)
        if item is None:
            continue
        if match.start() > last_end:
            segments.append(CitationSegment(kind="text", text=content[last_end:match.start()]))
        segments.append(CitationSegment(
            kind="citation", citation_number=number, href=safe_external_href(item.url),
            title=item.title, quality_label=quality_label(item.quality, t),
            evidence_item_id=item.id or 0))
        last_end = match.end()
    if last_end < len(content):
        segments.append(CitationSegment(kind="text", text=content[last_end:]))
    if not segments:
        segments.append(CitationSegment(kind="text", text=content))
    return tuple(segments)


def build_message_view(conn, message: ConversationMessage, t: Localizer) -> MessageView:
    if message.role is ConversationRole.OWNER or message.status.value != "ready":
        segments = (CitationSegment(kind="text", text=message.content),)
    else:
        citations = list_message_citations(conn, message.id)
        item_ids = [c.evidence_item_id for c in citations]
        items_by_id = get_evidence_items(conn, item_ids)
        by_number = {
            c.citation_number: items_by_id[c.evidence_item_id]
            for c in citations if c.evidence_item_id in items_by_id
        }
        segments = _build_citation_segments(message.content, by_number, t)
    return MessageView(
        id=message.id,
        role=message.role.value,
        status=message.status.value,
        segments=segments,
        created_at_label=host_local_time_label(message.created_at.isoformat()),
        created_at=message.created_at.isoformat(),
    )


@dataclass(frozen=True)
class ConversationTabView:
    messages: tuple[MessageView, ...]
    has_pending_request: bool
    can_submit: bool
    disabled_reason: str | None
    failure_message: str | None


def build_conversation_view(
        conn, session: ResearchSession, synthesis_document: ResearchSynthesisDocument | None,
        evidence_all_excluded: bool, t: Localizer) -> ConversationTabView:
    messages = tuple(build_message_view(conn, m, t) for m in list_messages(conn, session.id))
    active_request: ChatRequest | None = get_active_chat_request(conn, session.id)
    has_pending = active_request is not None and active_request.status in (
        ChatRequestStatus.PENDING, ChatRequestStatus.PROCESSING)
    requests = list_chat_requests(conn, session.id)
    latest_request = requests[-1] if requests else None
    failure_message = (
        t.text("web.research.conversation.reply_failed")
        if latest_request is not None and latest_request.status is ChatRequestStatus.FAILED
        else None
    )

    synthesis_is_current = synthesis_document is not None and is_current_evidence(
        conn, session.id, synthesis_document.evidence_state_revision_id)

    disabled_reason = None
    can_submit = session.status is ResearchSessionStatus.ACTIVE
    if not can_submit:
        disabled_reason = t.text("web.research.conversation.disabled_archived")
    elif has_pending:
        can_submit = False
        disabled_reason = t.text("web.research.conversation.disabled_pending")
    elif synthesis_document is None:
        can_submit = False
        disabled_reason = t.text("web.research.conversation.disabled_no_synthesis")
    elif not synthesis_is_current:
        can_submit = False
        disabled_reason = t.text("web.research.conversation.disabled_synthesis_stale")
    elif evidence_all_excluded:
        can_submit = False
        disabled_reason = t.text("web.research.conversation.disabled_no_evidence")

    return ConversationTabView(
        messages=messages, has_pending_request=has_pending, can_submit=can_submit,
        disabled_reason=disabled_reason, failure_message=failure_message)


def has_pending_chat_request(conn, session_id: int) -> bool:
    active_request = get_active_chat_request(conn, session_id)
    return active_request is not None and active_request.status in (
        ChatRequestStatus.PENDING, ChatRequestStatus.PROCESSING)


def cited_evidence_ids(synthesis: SynthesisTabView, conversation: ConversationTabView) -> list[int]:
    """Every Evidence Item the conclusion or a reply links to, in reading order."""
    findings = (*synthesis.bottom_line, *synthesis.key_findings, *synthesis.source_agreements,
                *synthesis.source_conflicts, *synthesis.unknowns, *synthesis.evidence_coverage)
    ids = [c.evidence_item_id for finding in findings for c in finding.citations]
    ids += [segment.evidence_item_id for message in conversation.messages
            for segment in message.segments if segment.kind == "citation"]
    return [item_id for item_id in ids if item_id]


# ============================================================================
# Safe error-message mapping (never renders a raw ValueError/exception message)
# ============================================================================

_SESSION_ACTION_ERROR_KEY = "web.research.error.action_failed"


def safe_session_error_message(t: Localizer, _exc: Exception) -> str:
    """Every session-lifecycle mutation (archive/unarchive/refresh/cancel/delete/exclude/
    restore/message-submit) that can raise ValueError from a repository/domain call funnels its
    exception through this single function -- the exception's own message (which may legitimately
    reference internal ids) is intentionally discarded, never interpolated into the response."""
    return t.text(_SESSION_ACTION_ERROR_KEY)


@dataclass(frozen=True)
class SessionSummaryView:
    source_count: int
    evidence_count: int
    run_count: int
    failed_run_count: int
    last_run_id: int | None
    last_run_status: str | None
    last_run_status_label: str | None
    last_run_when_label: str | None
    last_run_duration_label: str | None
    synthesis_version: int | None
    synthesis_sufficiency_label: str | None
    synthesis_model: str | None


def _duration_label(started_at: str | None, completed_at: str | None, t: Localizer) -> str:
    if not started_at or not completed_at:
        return t.text("web.research.history.duration_pending")
    seconds = max(0, int(
        (datetime.fromisoformat(completed_at) - datetime.fromisoformat(started_at)).total_seconds()))
    return t.text("web.research.history.duration", minutes=seconds // 60, seconds=seconds % 60)


def build_session_summary(
        conn, session_id: int, source_count: int, t: Localizer) -> SessionSummaryView:
    stats = load_session_stats(conn, session_id).get(session_id, SessionStats())
    last_run = conn.execute(
        "SELECT requested_at, started_at, completed_at FROM research_runs WHERE id = ?",
        (stats.last_run_id,),
    ).fetchone() if stats.last_run_id is not None else None
    synthesis = conn.execute(
        "SELECT version, sufficiency_state, model FROM research_syntheses WHERE session_id = ? "
        "ORDER BY version DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    return SessionSummaryView(
        source_count=source_count,
        evidence_count=stats.evidence_count,
        run_count=stats.run_count,
        failed_run_count=stats.failed_run_count,
        last_run_id=stats.last_run_id,
        last_run_status=stats.last_run_status,
        last_run_status_label=(
            t.text(f"web.research.run_status.{stats.last_run_status}")
            if stats.last_run_status else None
        ),
        last_run_when_label=(
            relative_time(last_run["requested_at"], t) if last_run is not None else None
        ),
        last_run_duration_label=(
            _duration_label(last_run["started_at"], last_run["completed_at"], t)
            if last_run is not None and last_run["completed_at"] else None
        ),
        synthesis_version=synthesis["version"] if synthesis is not None else None,
        synthesis_sufficiency_label=(
            t.text(f"web.research.sufficiency.{synthesis['sufficiency_state']}")
            if synthesis is not None else None
        ),
        synthesis_model=synthesis["model"] if synthesis is not None else None,
    )


@dataclass(frozen=True)
class SourceRowView:
    id: int
    label: str
    origin_label: str


def build_source_rows(sources: list[ResearchSource], t: Localizer) -> tuple[SourceRowView, ...]:
    return tuple(
        SourceRowView(
            id=s.id or 0,
            label=_connector_label(s.connector_type, s.config, t),
            origin_label=t.text(f"web.research.source_origin.{s.origin.value}"),
        )
        for s in sources
    )


@dataclass(frozen=True)
class ResearchRunHistoryRowView:
    id: int
    kind_label: str
    status_label: str
    requested_label: str
    duration_label: str
    deep_fetch_count: int
    attempt_count: int
    plan_count: int
    status: str = ""
    kind: str = "full"
    requested_at: str = ""
    error_reason: str | None = None
    error_detail: str | None = None
    snapshot_sequence: int | None = None
    snapshot_item_count: int | None = None
    synthesis_version: int | None = None
    synthesis_sufficiency_label: str | None = None
    failed_sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResearchSnapshotHistoryRowView:
    id: int
    sequence: int
    run_id: int
    status_label: str
    item_count: int
    created_label: str


@dataclass(frozen=True)
class ResearchSynthesisHistoryRowView:
    id: int
    version: int
    run_id: int
    sufficiency_label: str
    model: str
    created_label: str


@dataclass(frozen=True)
class ResearchHistoryView:
    runs: tuple[ResearchRunHistoryRowView, ...]
    snapshots: tuple[ResearchSnapshotHistoryRowView, ...]
    syntheses: tuple[ResearchSynthesisHistoryRowView, ...]


def _utc(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def build_research_history_view(
    conn,
    session_id: int,
    t: Localizer,
) -> ResearchHistoryView:
    run_rows = conn.execute(
        "SELECT r.id, r.run_kind, r.status, r.requested_at, r.started_at, "
        "r.completed_at, r.attempt_count, r.deep_fetch_count, r.error_code, r.error_detail, "
        "r.source_failures_json, "
        "(SELECT COUNT(*) FROM research_plan_revisions p WHERE p.run_id = r.id) "
        "AS plan_count "
        "FROM research_runs r WHERE r.session_id = ? ORDER BY r.id DESC",
        (session_id,),
    ).fetchall()
    # A conclusion does not store the run that wrote it, and a synthesis-only retry reuses an
    # older snapshot, so the snapshot cannot say either. A session's runs never overlap, so the
    # writer is the last run that had started when the conclusion was created. Rows older than
    # any started run fall back to their snapshot's run.
    run_starts = sorted(
        (_utc(row["started_at"]), row["id"]) for row in run_rows if row["started_at"])

    def writer_run(created_at: str, snapshot_run_id: int) -> int:
        created = _utc(created_at)
        writer = snapshot_run_id
        for started_at, run_id in run_starts:
            if started_at > created:
                break
            writer = run_id
        return writer

    snapshot_rows = conn.execute(
        "SELECT s.id, s.sequence_number AS sequence, s.run_id, s.status, s.created_at, "
        "(SELECT COUNT(*) FROM research_snapshot_items i WHERE i.snapshot_id = s.id) "
        "AS item_count FROM research_snapshots s WHERE s.session_id = ? "
        "ORDER BY s.sequence_number DESC",
        (session_id,),
    ).fetchall()
    snapshots = tuple(
        ResearchSnapshotHistoryRowView(
            id=row["id"],
            sequence=row["sequence"],
            run_id=row["run_id"],
            status_label=t.text(f"web.research.snapshot_status.{row['status']}"),
            item_count=row["item_count"],
            created_label=host_local_time_label(row["created_at"]),
        )
        for row in snapshot_rows
    )
    synthesis_rows = conn.execute(
        "SELECT sy.id, sy.version, sn.run_id, sy.sufficiency_state, sy.model, "
        "sy.created_at FROM research_syntheses sy "
        "JOIN research_evidence_state_revisions er "
        "ON er.id = sy.evidence_state_revision_id "
        "JOIN research_snapshots sn ON sn.id = er.snapshot_id "
        "WHERE sy.session_id = ? ORDER BY sy.version DESC",
        (session_id,),
    ).fetchall()
    syntheses = tuple(
        ResearchSynthesisHistoryRowView(
            id=row["id"],
            version=row["version"],
            sufficiency_label=t.text(
                f"web.research.sufficiency.{row['sufficiency_state']}"
            ),
            model=row["model"],
            created_label=host_local_time_label(row["created_at"]),
            run_id=writer_run(row["created_at"], row["run_id"]),
        )
        for row in synthesis_rows
    )
    # Both lists are newest first, so the first match per run is its latest sealed snapshot and
    # its latest conclusion.
    sealed_snapshot_by_run = {}
    for row, snapshot in zip(snapshot_rows, snapshots, strict=True):
        if row["status"] == EvidenceSnapshotStatus.SEALED.value:
            sealed_snapshot_by_run.setdefault(snapshot.run_id, snapshot)
    synthesis_by_run = {}
    for synthesis in syntheses:
        synthesis_by_run.setdefault(synthesis.run_id, synthesis)

    sources_by_id = _sources_by_id(conn, session_id)
    runs: list[ResearchRunHistoryRowView] = []
    for row in run_rows:
        snapshot = sealed_snapshot_by_run.get(row["id"])
        synthesis = synthesis_by_run.get(row["id"])
        failed = row["status"] == ResearchRunStatus.FAILED.value
        runs.append(
            ResearchRunHistoryRowView(
                id=row["id"],
                kind_label=t.text(f"web.research.run_kind.{row['run_kind']}"),
                status_label=t.text(f"web.research.run_status.{row['status']}"),
                requested_label=host_local_time_label(row["requested_at"]),
                duration_label=_duration_label(row["started_at"], row["completed_at"], t),
                deep_fetch_count=row["deep_fetch_count"],
                attempt_count=row["attempt_count"],
                plan_count=row["plan_count"],
                status=row["status"],
                kind=row["run_kind"],
                requested_at=row["requested_at"],
                error_reason=run_error_reason(row["error_code"], t) if failed else None,
                error_detail=(row["error_detail"] or None) if failed else None,
                snapshot_sequence=snapshot.sequence if snapshot is not None else None,
                snapshot_item_count=snapshot.item_count if snapshot is not None else None,
                synthesis_version=synthesis.version if synthesis is not None else None,
                synthesis_sufficiency_label=(
                    synthesis.sufficiency_label if synthesis is not None else None
                ),
                failed_sources=_failed_source_labels(
                    row["source_failures_json"], sources_by_id, t),
            )
        )
    return ResearchHistoryView(
        runs=tuple(runs),
        snapshots=snapshots,
        syntheses=syntheses,
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
