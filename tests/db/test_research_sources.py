from datetime import datetime, timezone

import pytest

from beehive.db.connection import connect, init_schema
from beehive.db.evidence_items import get_evidence_items, upsert_evidence_item
from beehive.db.research_sessions import create_research_session
from beehive.db.research_sources import (
    create_research_source,
    deactivate_research_source,
    get_research_source,
    list_research_sources,
    upsert_owner_research_source,
    update_research_source,
)
from beehive.domain.research import EvidenceQuality, ResearchSourceOrigin

T0 = datetime(2026, 7, 15, 0, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "test.db"))
    init_schema(c)
    return c


@pytest.fixture
def session_id(conn):
    return create_research_session(conn, "Q", T0).id


def test_create_research_source_persists_config_and_origin(conn, session_id):
    source = create_research_source(
        conn, session_id, "web_search", {"query": "x"}, ResearchSourceOrigin.PLAN, T0)
    assert source.session_id == session_id
    assert source.connector_type == "web_search"
    assert source.config == {"query": "x"}
    assert source.origin == ResearchSourceOrigin.PLAN


def test_get_research_source_returns_none_for_missing_id(conn):
    assert get_research_source(conn, 999) is None


def test_list_research_sources_scoped_to_session_ordered_by_id(conn, session_id):
    other_session = create_research_session(conn, "Other", T0).id
    first = create_research_source(
        conn, session_id, "web_search", {}, ResearchSourceOrigin.OWNER, T0)
    second = create_research_source(
        conn, session_id, "rss", {}, ResearchSourceOrigin.PLAN, T0)
    create_research_source(conn, other_session, "rss", {}, ResearchSourceOrigin.PLAN, T0)

    sources = list_research_sources(conn, session_id)
    assert [s.id for s in sources] == [first.id, second.id]
    assert [
        source.id
        for source in list_research_sources(
            conn,
            session_id,
            origin=ResearchSourceOrigin.OWNER,
        )
    ] == [first.id]


def test_upsert_owner_source_promotes_existing_plan_source(conn, session_id):
    plan_source = create_research_source(
        conn,
        session_id,
        "web_search",
        {"query": "rates"},
        ResearchSourceOrigin.PLAN,
        T0,
    )
    deactivate_research_source(conn, plan_source.id)

    owner_source = upsert_owner_research_source(
        conn,
        session_id,
        "web_search",
        {"query": "rates"},
        T0,
    )

    assert owner_source.id == plan_source.id
    assert owner_source.origin is ResearchSourceOrigin.OWNER
    assert [source.id for source in list_research_sources(
        conn,
        session_id,
        origin=ResearchSourceOrigin.OWNER,
    )] == [plan_source.id]
    assert conn.execute(
        "SELECT COUNT(*) FROM research_sources WHERE session_id = ?",
        (session_id,),
    ).fetchone()[0] == 1


def test_source_update_rejects_duplicate_config(conn, session_id):
    first = create_research_source(
        conn,
        session_id,
        "web_search",
        {"query": "first"},
        ResearchSourceOrigin.OWNER,
        T0,
    )
    create_research_source(
        conn,
        session_id,
        "web_search",
        {"query": "second"},
        ResearchSourceOrigin.PLAN,
        T0,
    )

    with pytest.raises(ValueError, match="already exists"):
        update_research_source(conn, first.id, {"query": "second"})

    assert get_research_source(conn, first.id).config == {"query": "first"}


def test_deactivated_source_leaves_history_but_exits_future_runs(conn, session_id):
    source = create_research_source(
        conn,
        session_id,
        "web_search",
        {"query": "old"},
        ResearchSourceOrigin.OWNER,
        T0,
    )

    assert deactivate_research_source(conn, source.id)
    assert list_research_sources(conn, session_id) == []
    assert [item.id for item in list_research_sources(
        conn, session_id, include_inactive=True
    )] == [source.id]
    with pytest.raises(ValueError, match="not found"):
        update_research_source(conn, source.id, {"query": "new"})


def test_source_deleted_when_session_hard_deleted(conn, session_id):
    from beehive.db.research_sessions import hard_delete_research_session

    source = create_research_source(
        conn, session_id, "web_search", {}, ResearchSourceOrigin.OWNER, T0)
    hard_delete_research_session(conn, session_id)
    assert get_research_source(conn, source.id) is None


def test_editing_a_source_with_evidence_keeps_the_old_one_as_history(conn, session_id):
    source = create_research_source(
        conn, session_id, "web_search", {"query": "old"}, ResearchSourceOrigin.OWNER, T0)
    item = upsert_evidence_item(
        conn, session_id, source.id, "e1", "Post", "https://x/1", EvidenceQuality.REPORTING, T0)

    edited = update_research_source(conn, source.id, {"query": "new"}, T0)

    assert edited.id != source.id
    assert (edited.config, edited.origin) == ({"query": "new"}, ResearchSourceOrigin.OWNER)
    assert [s.id for s in list_research_sources(conn, session_id)] == [edited.id]
    assert get_evidence_items(conn, [item.id])[item.id].research_source_id == source.id
    assert get_research_source(conn, source.id).config == {"query": "old"}
    assert update_research_source(conn, edited.id, {"query": "new"}, T0).id == edited.id


def test_editing_a_source_without_evidence_changes_it_in_place(conn, session_id):
    source = create_research_source(
        conn, session_id, "web_search", {"query": "old"}, ResearchSourceOrigin.OWNER, T0)

    assert update_research_source(conn, source.id, {"query": "new"}, T0).id == source.id
    assert len(list_research_sources(conn, session_id, include_inactive=True)) == 1


def test_editing_a_source_to_a_removed_ones_config_brings_that_one_back(conn, session_id):
    first, second = [
        create_research_source(
            conn, session_id, "web_search", {"query": query}, ResearchSourceOrigin.OWNER, T0)
        for query in ("first", "second")]
    deactivate_research_source(conn, second.id)

    assert update_research_source(conn, first.id, {"query": "second"}, T0).id == second.id
    assert [s.id for s in list_research_sources(conn, session_id)] == [second.id]
