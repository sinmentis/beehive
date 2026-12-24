"""What a Civic Run that could not finish leaves for the next one.

Source items are claimed for ever, so work that a dead, late or broken Run drops is news nobody
will ever publish. These tests run the real worker over several days and check that such a Run
neither blocks the following slot nor loses what it had started, and that nothing is carried for
ever either."""
from datetime import timedelta

import pytest

from beehive.civic import worker as worker_module
from beehive.civic.documents import CivicDocument, CivicFetchResult, CivicSourceHealth
from beehive.civic.scheduling import CivicScheduleDisposition
from beehive.civic.worker import CivicRunExecutionStatus, CivicWorker
from beehive.db.civic_batches import get_civic_batch
from beehive.db.civic_candidates import get_candidate, list_run_candidates
from beehive.db.civic_notifications import list_sendable_notifications
from beehive.db.civic_runs import (
    claim_civic_run,
    enqueue_civic_run,
    get_civic_run,
    recover_expired_civic_runs,
)
from beehive.db.connection import connect, init_schema
from beehive.domain.civic import CivicCandidateStatus, CivicEvidenceTier, CivicRunStatus
from tests.civic.civic_worker_support import (
    SOURCE_ENTRY,
    T0,
    MutableClock,
    create_partymap_watch,
    passing_green_gateway,
    with_official_feed_metadata,
)

DAY = timedelta(days=1)
STORIES = (
    "housing homes rentals affordability",
    "rail freight tracks locomotives",
    "fisheries oceans quotas vessels",
    "schools teachers classrooms learning",
    "health hospitals nurses clinics",
    "energy solar wind electricity",
    "justice courts policing sentences",
    "forestry trees exports milling",
)


class Killed(BaseException):
    """The process is gone: nothing after this point runs, not even error handling."""


class TimedGateway:
    """Spends `seconds` per call, and dies on call number `die_on`."""

    def __init__(self, clock, *, seconds=0, die_on=None):
        self.clock, self.seconds, self.die_on = clock, seconds, die_on
        self.delegate = passing_green_gateway()
        self.count = 0

    async def complete(self, request):
        self.count += 1
        if self.count == self.die_on:
            raise Killed
        self.clock.now += timedelta(seconds=self.seconds)
        return await self.delegate.complete(request)


@pytest.fixture
def conn(tmp_path):
    connection = connect(str(tmp_path / "civic.db"))
    init_schema(connection)
    create_partymap_watch(connection, term="Green Party")
    yield connection
    connection.close()


def _worker(conn, clock, gateway=None, *, stories=STORIES, **kwargs):
    documents = tuple(
        with_official_feed_metadata(CivicDocument(
            source_key=SOURCE_ENTRY.source_key, external_key=story.split()[0],
            canonical_url=f"https://www.beehive.govt.nz/release/{story.split()[0]}",
            title=f"Green Party {story}", tier=CivicEvidenceTier.OFFICIAL,
            publisher=SOURCE_ENTRY.publisher, first_seen_at=T0, published_at=T0,
            excerpt=f"Green Party {story} policy recorded on 2026-08-01."))
        for story in stories)

    async def fetch(entry, now):
        return CivicFetchResult(
            source_key=entry.source_key, documents=documents,
            health=CivicSourceHealth.OK if documents else CivicSourceHealth.EMPTY,
            fetched_at=now)

    return CivicWorker(
        conn, gateway or passing_green_gateway(), source_entries=(SOURCE_ENTRY,),
        source_executor=fetch, now_fn=clock, **kwargs)


def _candidates(conn):
    return [
        get_candidate(conn, row["id"])
        for row in conn.execute("SELECT id FROM civic_candidates ORDER BY id")]


def _published(conn):
    return {
        row["title"] for row in conn.execute(
            "SELECT title FROM civic_candidates WHERE sealed_into_batch_at IS NOT NULL")}


async def test_a_killed_run_costs_neither_the_next_slot_nor_its_unfinished_news(conn):
    clock = MutableClock()
    with pytest.raises(Killed):
        await _worker(conn, clock, TimedGateway(clock, die_on=4)).run_due_cycle()
    # Maintenance hands the Run back while its budget lasts, but nothing executes it that day.
    clock.now += timedelta(minutes=6)
    assert recover_expired_civic_runs(conn, clock()).requeued_count == 1

    clock.now = T0 + DAY
    cycle = await _worker(conn, clock).run_due_cycle()

    assert [item.disposition for item in cycle.schedules] == [CivicScheduleDisposition.ENQUEUED]
    assert [run.status for run in cycle.runs] == [CivicRunExecutionStatus.COMPLETED]
    old = conn.execute("SELECT * FROM civic_runs ORDER BY id").fetchone()
    assert (old["status"], old["error_code"]) == ("failed", "deadline_exceeded")
    assert not [c for c in _candidates(conn) if c.status is CivicCandidateStatus.REJECTED]
    assert get_civic_batch(conn, cycle.runs[0].batch_id).candidate_count == 6

    clock.now += DAY
    await _worker(conn, clock, stories=()).run_due_cycle()
    assert _published(conn) == {f"Green Party {story}" for story in STORIES}


async def test_maintenance_fails_a_requeued_run_whose_budget_is_gone(conn):
    clock = MutableClock()
    with pytest.raises(Killed):
        await _worker(conn, clock, TimedGateway(clock, die_on=1)).run_due_cycle()
    clock.now += timedelta(minutes=6)
    recover_expired_civic_runs(conn, clock())
    clock.now += timedelta(hours=1)

    assert recover_expired_civic_runs(conn, clock()).deadline_exceeded_count == 1
    notices = [n.kind for n in list_sendable_notifications(conn, clock())]
    assert notices == ["civic_run_failed"]
    assert {c.status for c in _candidates(conn)} == {CivicCandidateStatus.DEFERRED_AI}


async def test_a_resumable_older_run_is_finished_before_todays_slot_runs(conn):
    clock = MutableClock(T0 + DAY - timedelta(minutes=10))
    watch_id = conn.execute("SELECT id FROM civic_watches").fetchone()["id"]
    version = conn.execute("SELECT id FROM civic_vocabulary_versions").fetchone()["id"]
    old = enqueue_civic_run(
        conn, watch_id, clock(), clock(), vocabulary_version_id=version)
    claim_civic_run(conn, old.id, clock(), 60, 3000)

    clock.now = T0 + DAY
    cycle = await _worker(conn, clock).run_due_cycle()

    assert [run.status for run in cycle.runs] == [CivicRunExecutionStatus.COMPLETED] * 2
    assert cycle.runs[0].run_id == old.id
    assert not cycle.blocked_schedules
    assert get_civic_run(conn, cycle.runs[1].run_id).slot_at == T0 + DAY


async def test_a_slow_run_stops_in_time_and_publishes_what_it_verified(conn):
    clock = MutableClock()
    gateway = TimedGateway(clock, seconds=90)
    execution = (await _worker(
        conn, clock, gateway, deadline_seconds=20 * 60).run_due_cycle()).runs[0]

    assert execution.status is CivicRunExecutionStatus.COMPLETED
    # Three minutes per Candidate, and none starts in the last nine of the twenty.
    assert get_civic_batch(conn, execution.batch_id).candidate_count == 4
    assert [c.status for c in _candidates(conn)] == (
        [CivicCandidateStatus.VERIFIED] * 4 + [CivicCandidateStatus.DEFERRED_AI] * 4)

    clock.now = T0 + DAY
    await _worker(conn, clock).run_due_cycle()
    assert _published(conn) == {f"Green Party {story}" for story in STORIES}


async def test_a_run_that_hits_its_deadline_loses_no_candidate(conn):
    clock = MutableClock()
    # One call that outlives the reserve and the deadline together.
    execution = (await _worker(
        conn, clock, TimedGateway(clock, seconds=1300), deadline_seconds=20 * 60,
    ).run_due_cycle()).runs[0]
    run = get_civic_run(conn, execution.run_id)
    assert (run.status, run.error_code) == (CivicRunStatus.FAILED, "deadline_exceeded")
    assert {c.status for c in _candidates(conn)} == {CivicCandidateStatus.DEFERRED_AI}

    clock.now = T0 + DAY
    await _worker(conn, clock).run_due_cycle()
    clock.now += DAY
    await _worker(conn, clock).run_due_cycle()
    assert _published(conn) == {f"Green Party {story}" for story in STORIES}


async def test_a_candidate_that_breaks_the_run_gets_one_retry_and_the_others_survive(
    conn, monkeypatch,
):
    real = worker_module.construct_candidate_claim

    def broken(connection, candidate):
        if "housing" in candidate.title:
            raise ValueError("unusable candidate")
        return real(connection, candidate)

    monkeypatch.setattr(worker_module, "construct_candidate_claim", broken)
    clock = MutableClock()
    statuses = []
    for day in range(3):
        clock.now = T0 + day * DAY
        execution = (await _worker(conn, clock, stories=STORIES[:3]).run_due_cycle()).runs[0]
        statuses.append(execution.status)

    assert statuses == [
        CivicRunExecutionStatus.FAILED, CivicRunExecutionStatus.FAILED,
        CivicRunExecutionStatus.COMPLETED]
    culprit, = [c for c in _candidates(conn) if "housing" in c.title]
    assert culprit.rejection_code == "ai_transient_failed_lifetime_exhausted"
    assert _published(conn) == {f"Green Party {story}" for story in STORIES[1:3]}


async def test_an_ai_outage_is_reported_although_the_run_completes(conn):
    from beehive.civic.ai_gateway import CivicModelError

    class Unavailable:
        async def complete(self, request):
            raise CivicModelError("model_provider_error", "429")

    execution = (await _worker(
        conn, lambda: T0, Unavailable(), stories=STORIES[:2]).run_due_cycle()).runs[0]
    assert execution.status is CivicRunExecutionStatus.COMPLETED
    assert {c.status for c in list_run_candidates(conn, execution.run_id)} == {
        CivicCandidateStatus.DEFERRED_AI}
    notice, = list_sendable_notifications(conn, T0)
    assert notice.kind == "civic_ai_unavailable"
    assert "2 candidates" in notice.body
