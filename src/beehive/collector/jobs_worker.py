"""The jobs worker (ADR-0012): one always-on process that runs every background job except
research, which keeps its own worker (ADR-0009). It replaced the fetch, digest, reminder and
deep-read timers, the "Fetch now" and deep-read marker files, and their oneshot containers.

=== Lanes ===
Seven lanes, each running at most one job at a time on its own thread (collector/threads.py), each
job with its own SQLite connection:
  * manual_fetch: "Fetch now" requests (db/fetch_requests.py), oldest first. The worker holds a
    lease on the request and renews it while the fetch runs.
  * scheduled_fetch: a sweep through every Channel at start-up and on every quarter hour, one
    Channel per job, each running run_channel_cycle without force, so every Source's own schedule
    decides whether it is due. A tick that arrives mid-sweep is kept: the next sweep starts as
    soon as this one ends.
  * deep_read: the oldest pending deep read (db/deep_reads.py), claimed here and processed on the
    thread; its lease is renewed like a fetch request's.
  * ranking: durable rule previews and explicit existing-item reprocessing, with batch progress
    and guarded writes. Applies yield between batches. Never shares a Channel with either fetch lane.
  * digest: research completion emails and due Email group digests, every 15 minutes.
  * reminders: due Tracker reminders, every 5 minutes.
  * retention: removes undo copies, rule-job snapshots and sessions past their time, once a day.
Interval lanes run at start-up too, which catches up after downtime: what is due is database
state, not the clock. Fetching and rule jobs never work on the same Channel at once.

=== One process at a time ===
The worker only runs its lanes while it holds the jobs lock (collector/jobs_lock.py), which it
keeps until its process ends; a second worker waits, and one-shot job commands refuse to run.
With one process, and the two fetch lanes never sharing a Channel, no Channel is ever fetched
twice at the same time, which is what keeps collection writes consistent: they carry no claim
token of their own. The worker renews its own leases before it recovers expired ones, so it never
takes work back from itself after a stall.

=== Failures and limits ===
A job's own failure is logged and its lane moves on. A job that runs past its lane's hard limit
(the timeouts the old oneshot containers had) cannot be stopped from outside its thread, so the
worker hands back its claims and exits with EXIT_STUCK, and systemd restarts it. The stuck job's
own claim counts as a failed try: a "Fetch now" request is dropped after three, and a deep read is
marked failed so the Owner can retry it, so one hopeless job cannot restart the worker forever.
A stuck scheduled fetch is recorded as a failure of the Source it was working on, which then waits
out its backoff. The first sweep of a new worker starts after the Channel the last worker was
fetching when it ended, however it ended, so a Channel that takes the worker down every time still
lets all the others be fetched.
Expired leases from a worker that died are recovered at start-up and every minute.

A poll that meets a database error (another process holding the write lock for longer than the
busy timeout, say) is logged and tried again on the next poll. After database_failure_limit
failed polls in a row the fault counts as permanent: the worker shuts down as below and exits with
an error, so systemd restarts it and the failure is visible.

=== Shutdown ===
request_stop() stops new work. run() then waits up to shutdown_grace_seconds and hands back any
claim still held (a "Fetch now" request, a deep read, the reminders being sent), so the next
worker takes it at once instead of waiting out its lease. The entry point exits the process right
after, without waiting for a job thread that is still unwinding.

=== Status ===
The worker saves its status (collector/jobs_status.py) whenever a lane changes and at least every
status_interval_seconds, and the admin's System chapter shows it.
"""
from __future__ import annotations

import asyncio
import functools
import os
import sqlite3
import traceback
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from beehive.collector.deep_read_worker import LEASE_SECONDS as DEEP_READ_LEASE_SECONDS
from beehive.collector.deep_read_worker import claim_next_deep_read
from beehive.collector.jobs import (
    run_deep_read_job,
    run_digest_job,
    run_fetch_job,
    run_ranking_job,
    run_reminder_job,
    run_retention_job,
)
from beehive.collector.jobs_lock import JobsLock
from beehive.collector.jobs_status import LaneStatus, load_status, save_status
from beehive.collector.threads import run_in_thread
from beehive.connectors.http import ConnectorHttpErrorKind
from beehive.db.channels import get_channel, list_channels
from beehive.db.connection import connect
from beehive.db.deep_reads import (
    DeepRead,
    fail_deep_read,
    heartbeat_deep_read,
    recover_expired_deep_reads,
    requeue_deep_read,
)
from beehive.db.fetch_requests import (
    FetchClaim,
    claim_next_fetch_request,
    finish_fetch_request,
    heartbeat_fetch_request,
    recover_expired_fetch_requests,
    requeue_fetch_request,
)
from beehive.db.ranking_requests import (
    RankingClaim,
    claim_next_ranking_request,
    heartbeat_ranking_request,
    recover_expired_ranking_requests,
    requeue_ranking_request,
)
from beehive.db.sources import list_by_channel as list_sources
from beehive.db.sources import record_fetch_error
from beehive.db.tracker_watches import release_tracker_reminder_claim
from beehive.scheduling import ChannelFetchSchedule, source_is_due

EXIT_STUCK = 75

ConnectionFactory = Callable[[], sqlite3.Connection]
ThreadRunner = Callable[..., Awaitable[object]]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class JobsWorkerConfig:
    db_path: str
    poll_interval_seconds: float = 5.0
    sweep_minutes: int = 15
    digest_minutes: int = 15
    reminder_minutes: int = 5
    retention_minutes: int = 24 * 60
    recover_interval_seconds: float = 60.0
    lease_heartbeat_seconds: float = 60.0
    fetch_lease_seconds: float = 180.0
    status_interval_seconds: float = 30.0
    shutdown_grace_seconds: float = 30.0
    fetch_limit_seconds: float = 3600.0
    deep_read_limit_seconds: float = 1800.0
    digest_limit_seconds: float = 1800.0
    reminder_limit_seconds: float = 900.0
    ranking_lease_seconds: float = 180.0
    ranking_limit_seconds: float = 3600.0
    retention_limit_seconds: float = 1800.0
    # A poll that fails on a held write lock takes about 10 s, so this is about five minutes.
    database_failure_limit: int = 30

    def __post_init__(self) -> None:
        if not self.db_path:
            raise ValueError("db_path must be non-empty")
        if self.lease_heartbeat_seconds >= self.fetch_lease_seconds:
            raise ValueError("lease_heartbeat_seconds must be shorter than fetch_lease_seconds")
        if self.lease_heartbeat_seconds >= self.ranking_lease_seconds:
            raise ValueError("lease_heartbeat_seconds must be shorter than ranking_lease_seconds")


class _Lane:
    def __init__(self, name: str, limit_seconds: float) -> None:
        self.name = name
        self.limit_seconds = limit_seconds
        self.task: asyncio.Task | None = None
        self.started_at: datetime | None = None
        self.renewed_at: datetime | None = None
        self.doing: str | None = None
        self.channel_id: int | None = None
        self.claim: FetchClaim | DeepRead | RankingClaim | None = None
        # Set from the job's thread once the reminders it is sending are claimed.
        self.reminder_token: str | None = None
        self.last_finished_at: datetime | None = None
        self.last_error: str | None = None

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    def reset(self) -> None:
        self.task = None
        self.started_at = self.renewed_at = None
        self.doing = None
        self.channel_id = None
        self.claim = None
        self.reminder_token = None

    def status(self) -> LaneStatus:
        return LaneStatus(
            name=self.name,
            busy_since=self.started_at if self.busy else None,
            doing=self.doing if self.busy else None,
            last_finished_at=self.last_finished_at,
            last_error=self.last_error,
        )


def _slot(now: datetime, minutes: int) -> int:
    return int(now.timestamp() // (minutes * 60))


class JobsWorker:
    def __init__(
        self,
        config: JobsWorkerConfig,
        *,
        connection_factory: ConnectionFactory | None = None,
        clock: Callable[[], datetime] = _utc_now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        thread_runner: ThreadRunner = run_in_thread,
        fetch_runner: Callable[..., None] = run_fetch_job,
        deep_read_runner: Callable[..., object] = run_deep_read_job,
        ranking_runner: Callable[..., object] = run_ranking_job,
        digest_runner: Callable[[str], None] = run_digest_job,
        reminder_runner: Callable[..., None] = run_reminder_job,
        retention_runner: Callable[[str], None] = run_retention_job,
        exit_process: Callable[[int], None] = os._exit,
        # Flushed, because the stuck-job exit is os._exit, which drops buffered stdout.
        log: Callable[[str], None] = functools.partial(print, flush=True),
        lock: JobsLock | None = None,
    ) -> None:
        self._config = config
        self._connection_factory = connection_factory or functools.partial(
            connect, config.db_path)
        self._clock = clock
        self._sleep = sleep
        self._thread_runner = thread_runner
        self._fetch_runner = fetch_runner
        self._deep_read_runner = deep_read_runner
        self._ranking_runner = ranking_runner
        self._digest_runner = digest_runner
        self._reminder_runner = reminder_runner
        self._retention_runner = retention_runner
        self._exit_process = exit_process
        self._log = log
        self._lanes = {
            "manual_fetch": _Lane("manual_fetch", config.fetch_limit_seconds),
            "scheduled_fetch": _Lane("scheduled_fetch", config.fetch_limit_seconds),
            "ranking": _Lane("ranking", config.ranking_limit_seconds),
            "deep_read": _Lane("deep_read", config.deep_read_limit_seconds),
            "digest": _Lane("digest", config.digest_limit_seconds),
            "reminders": _Lane("reminders", config.reminder_limit_seconds),
            "retention": _Lane("retention", config.retention_limit_seconds),
        }
        self._sweep: deque[int] = deque()
        self._sweep_again = False
        self._last_sweep_started_at: datetime | None = None
        self._last_slots: dict[str, int | None] = {
            "scheduled_fetch": None, "digest": None, "reminders": None, "retention": None}
        self._last_recover: datetime | None = None
        self._last_status_write: datetime | None = None
        self._status_dirty = True
        self._stopping = asyncio.Event()
        self._conn: sqlite3.Connection | None = None
        self._lock = lock or JobsLock(config.db_path)
        self._told_waiting = False

    # -- control -----------------------------------------------------------------------------

    def request_stop(self) -> None:
        self._stopping.set()

    def busy_lanes(self) -> tuple[str, ...]:
        return tuple(name for name, lane in self._lanes.items() if lane.busy)

    async def wait_idle(self) -> None:
        """Awaits every running job. For tests; run() never blocks on in-flight work this way."""
        tasks = [lane.task for lane in self._lanes.values() if lane.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def close(self) -> None:
        """Closes the database connection, and frees the jobs lock unless a job thread is still
        running: such a thread keeps it until the process exits and takes the thread with it."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if not self.busy_lanes():
            self._lock.release()

    def _coordinator(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = self._connection_factory()
        return self._conn

    # -- main loop ---------------------------------------------------------------------------

    async def run(self) -> None:
        try:
            try:
                await self._poll_until_stopped()
            except Exception as exc:
                self._log(f"[jobs] the worker cannot go on ({type(exc).__name__}: {exc}); stopping")
                with self._log_failure("shut down cleanly"):
                    await self._shutdown()
                raise
            await self._shutdown()
        finally:
            self.close()

    async def _poll_until_stopped(self) -> None:
        failures = 0
        while not self._stopping.is_set():
            try:
                await self.poll_once()
                failures = 0
            except sqlite3.OperationalError as exc:
                failures += 1
                self._log(f"[jobs] database error, {failures} in a row: {exc}")
                if failures >= self._config.database_failure_limit:
                    raise
                if self._conn is not None:
                    # Nothing of the failed poll may linger in a half-open transaction.
                    self._conn.rollback()
            if self._stopping.is_set():
                break
            await self._sleep(self._config.poll_interval_seconds)

    @contextmanager
    def _log_failure(self, step: str) -> Iterator[None]:
        """For the steps of an exit that must go ahead even when one of them fails."""
        try:
            yield
        except Exception as exc:  # noqa: BLE001 -- see above
            self._log(f"[jobs] could not {step}: {type(exc).__name__}: {exc}")

    async def poll_once(self) -> None:
        """One pass: hold the jobs lock, enforce limits, renew held leases, recover expired
        claims if due, start any idle lane that has work, and save the status. Never waits for a
        job."""
        if not self._hold_lock():
            return
        conn = self._coordinator()
        now = self._clock()
        if self._enforce_limits(conn, now):
            return
        # Renew before recovering, so a worker back from a stall never recovers its own claims.
        self._renew_leases(conn, now)
        if (self._last_recover is None
                or (now - self._last_recover).total_seconds()
                >= self._config.recover_interval_seconds):
            self._recover(conn, now)
        if not self._stopping.is_set():
            self._start_manual_fetch(conn, now)
            self._start_ranking(conn, now)
            self._start_scheduled_fetch(conn, now)
            self._start_deep_read(conn, now)
            self._start_interval_job(
                "digest", self._config.digest_minutes, self._digest_runner, now)
            self._start_reminders(now)
            self._start_interval_job(
                "retention", self._config.retention_minutes, self._retention_runner, now)
        self._save_status(conn, now)

    def _hold_lock(self) -> bool:
        """True while this worker holds the jobs lock; False while another process does."""
        if self._lock.held:
            return True
        if self._lock.try_acquire():
            if self._told_waiting:
                self._log("[jobs] the other process running jobs has stopped; this worker takes over")
                self._told_waiting = False
            return True
        if not self._told_waiting:
            self._log(f"[jobs] another process holds {self._lock.path}; waiting for it to stop")
            self._told_waiting = True
        return False

    # -- lanes -------------------------------------------------------------------------------

    def _start_manual_fetch(self, conn: sqlite3.Connection, now: datetime) -> None:
        lane = self._lanes["manual_fetch"]
        if lane.busy:
            return
        claim = claim_next_fetch_request(
            conn,
            now,
            lease_seconds=self._config.fetch_lease_seconds,
            exclude_channel_ids=self._busy_channels("scheduled_fetch", "ranking"),
        )
        if claim is None:
            return
        self._spawn(
            lane,
            now,
            functools.partial(self._fetch_runner, self._config.db_path, claim.channel_id,
                              force=True),
            doing=f"Channel {claim.channel_id} (Fetch now, try {claim.attempt})",
            channel_id=claim.channel_id,
            claim=claim,
            on_done=lambda: finish_fetch_request(self._coordinator(), claim, self._clock()),
        )

    def _busy_channels(self, *names: str) -> tuple[int, ...]:
        return tuple(
            lane.channel_id for name in names
            if (lane := self._lanes[name]).busy and lane.channel_id is not None
        )

    def _start_ranking(self, conn: sqlite3.Connection, now: datetime) -> None:
        lane = self._lanes["ranking"]
        if lane.busy:
            return
        scheduled = self._lanes["scheduled_fetch"]
        claim = claim_next_ranking_request(
            conn, now, lease_seconds=self._config.ranking_lease_seconds,
            exclude_channel_ids=self._busy_channels("manual_fetch", "scheduled_fetch"),
            # Give this Channel's waiting collection a turn between apply slices, but do not
            # hold ranking idle while the scheduled lane is busy on an unrelated Channel.
            defer_apply_channel_ids=self._sweep if not scheduled.busy else (),
        )
        if claim is None:
            return
        self._spawn(
            lane, now,
            functools.partial(self._ranking_runner, self._config.db_path, claim),
            doing=f"Channel {claim.channel_id} (rule job, try {claim.attempt})",
            channel_id=claim.channel_id, claim=claim,
        )

    def _start_scheduled_fetch(self, conn: sqlite3.Connection, now: datetime) -> None:
        lane = self._lanes["scheduled_fetch"]
        slot = _slot(now, self._config.sweep_minutes)
        if slot != self._last_slots["scheduled_fetch"]:
            self._last_slots["scheduled_fetch"] = slot
            self._sweep_again = True
        if lane.busy:
            return
        if self._sweep_again:
            channel_ids = [channel["id"] for channel in list_channels(conn)]
            if self._last_sweep_started_at is None:
                channel_ids = self._resume_after_last_worker(conn, channel_ids)
            self._sweep_again = False
            # Deferred ranking Channels must not keep the next sweep from admitting other work.
            pending = set(self._sweep)
            self._sweep.extend(
                channel_id for channel_id in channel_ids if channel_id not in pending)
            self._last_sweep_started_at = now
            self._status_dirty = True
        manual = self._lanes["manual_fetch"]
        ranking = self._lanes["ranking"]
        for _ in range(len(self._sweep)):
            channel_id = self._sweep.popleft()
            if manual.busy and manual.channel_id == channel_id:
                continue  # "Fetch now" is fetching it this minute
            if ranking.busy and ranking.channel_id == channel_id:
                self._sweep.append(channel_id)
                continue
            self._spawn(
                lane,
                now,
                functools.partial(self._fetch_runner, self._config.db_path, channel_id,
                                  force=False),
                doing=f"Channel {channel_id}",
                channel_id=channel_id,
            )
            return

    def _resume_after_last_worker(
        self, conn: sqlite3.Connection, channel_ids: list[int]
    ) -> list[int]:
        """The Channels in the order this worker's first sweep takes them: the one the last worker
        was fetching when it ended comes last, in case it is what ended it."""
        status = load_status(conn)
        if status is None or status.sweeping_channel_id not in channel_ids:
            return channel_ids
        start = channel_ids.index(status.sweeping_channel_id) + 1
        return channel_ids[start:] + channel_ids[:start]

    def _start_deep_read(self, conn: sqlite3.Connection, now: datetime) -> None:
        lane = self._lanes["deep_read"]
        if lane.busy:
            return
        claimed = claim_next_deep_read(conn, now)
        if claimed is None:
            return
        self._spawn(
            lane,
            now,
            functools.partial(self._deep_read_runner, self._config.db_path, claimed),
            doing=f"item {claimed.item_id}",
            claim=claimed,
        )

    def _start_reminders(self, now: datetime) -> None:
        lane = self._lanes["reminders"]

        def remember(token: str) -> None:
            lane.reminder_token = token

        self._start_interval_job(
            "reminders",
            self._config.reminder_minutes,
            functools.partial(self._reminder_runner, on_claim=remember),
            now,
        )

    def _start_interval_job(
        self, name: str, minutes: int, runner: Callable[[str], None], now: datetime
    ) -> None:
        lane = self._lanes[name]
        slot = _slot(now, minutes)
        # A busy lane leaves the slot unmarked, so the job runs again as soon as it is free.
        if lane.busy or slot == self._last_slots[name]:
            return
        self._last_slots[name] = slot
        self._spawn(lane, now, functools.partial(runner, self._config.db_path))

    def _spawn(
        self,
        lane: _Lane,
        now: datetime,
        func: Callable[[], object],
        *,
        doing: str | None = None,
        channel_id: int | None = None,
        claim: FetchClaim | DeepRead | RankingClaim | None = None,
        on_done: Callable[[], object] | None = None,
    ) -> None:
        lane.started_at = lane.renewed_at = now
        lane.doing = doing
        lane.channel_id = channel_id
        lane.claim = claim
        lane.task = asyncio.create_task(self._run_job(lane, func, on_done))
        self._status_dirty = True

    async def _run_job(
        self, lane: _Lane, func: Callable[[], object], on_done: Callable[[], object] | None
    ) -> None:
        error = None
        try:
            await self._thread_runner(func, name=f"jobs-{lane.name}")
        except asyncio.CancelledError:
            lane.reset()
            raise
        except Exception as exc:  # noqa: BLE001 -- one job's failure must not stop the lane
            error = f"{type(exc).__name__}: {exc}"
            self._log(f"[jobs] {lane.name} job failed ({lane.doing or 'no target'}): {error}")
            traceback.print_exception(exc)
        if on_done is not None:
            try:
                on_done()
            except Exception as exc:  # noqa: BLE001 -- the next recovery pass cleans up after it
                self._log(f"[jobs] could not close out the {lane.name} job: {exc}")
        lane.last_finished_at = self._clock()
        lane.last_error = error
        lane.reset()
        self._status_dirty = True

    # -- leases, recovery and limits ---------------------------------------------------------

    def _renew_leases(self, conn: sqlite3.Connection, now: datetime) -> None:
        for lane in (
            self._lanes["manual_fetch"], self._lanes["deep_read"], self._lanes["ranking"],
        ):
            if not lane.busy or lane.claim is None or lane.renewed_at is None:
                continue
            if (now - lane.renewed_at).total_seconds() < self._config.lease_heartbeat_seconds:
                continue
            claim = lane.claim
            if isinstance(claim, FetchClaim):
                kept = heartbeat_fetch_request(
                    conn, claim, now, lease_seconds=self._config.fetch_lease_seconds)
            elif isinstance(claim, RankingClaim):
                kept = heartbeat_ranking_request(
                    conn, claim, now, lease_seconds=self._config.ranking_lease_seconds)
            else:
                kept = heartbeat_deep_read(
                    conn, claim.item_id, claim.request_version, claim.claim_token, now,
                    lease_seconds=DEEP_READ_LEASE_SECONDS)
            lane.renewed_at = now
            if not kept:
                # Only the Owner can take it away now (clearing a stuck fetch, or regenerating
                # a deep read); a regenerated deep read's old result is not saved.
                self._log(f"[jobs] {lane.name} no longer holds its claim on {lane.doing}; "
                          "the job runs to its end")

    def _recover(self, conn: sqlite3.Connection, now: datetime) -> None:
        recovered = recover_expired_fetch_requests(conn, now)
        if recovered.requeued:
            self._log(f"[jobs] requeued Fetch now for Channels {list(recovered.requeued)} "
                      "after their worker stopped")
        if recovered.dropped:
            self._log(f"[jobs] gave up on Fetch now for Channels {list(recovered.dropped)} "
                      "after repeated interrupted tries; the next sweep fetches them")
        deep_reads = recover_expired_deep_reads(conn, now)
        if deep_reads:
            self._log(f"[jobs] recovered {deep_reads} deep read(s) after their worker stopped")
        rankings = recover_expired_ranking_requests(conn, now)
        if rankings:
            self._log(f"[jobs] recovered {rankings} interrupted rule job(s)")
        self._last_recover = now

    def _release_claims(
        self, conn: sqlite3.Connection, now: datetime, *, stuck: _Lane | None = None
    ) -> None:
        """Hands back every claim a still-running job holds, so the next worker can take it at
        once. The claim of the `stuck` job, which ran past its limit, counts as a failed try."""
        manual = self._lanes["manual_fetch"]
        if manual.busy and isinstance(manual.claim, FetchClaim):
            requeue_fetch_request(conn, manual.claim, now, failed=manual is stuck)
        ranking = self._lanes["ranking"]
        if ranking.busy and isinstance(ranking.claim, RankingClaim):
            requeue_ranking_request(conn, ranking.claim, now, failed=ranking is stuck)
        deep = self._lanes["deep_read"]
        if deep.busy and isinstance(deep.claim, DeepRead):
            claim = deep.claim
            if deep is stuck:
                fail_deep_read(
                    conn, claim.item_id, claim.request_version, claim.claim_token, "llm",
                    f"Stopped after running past the {deep.limit_seconds / 60:.0f}-minute limit",
                    now)
            else:
                requeue_deep_read(
                    conn, claim.item_id, claim.request_version, claim.claim_token)
        reminders = self._lanes["reminders"]
        if reminders.busy and reminders.reminder_token is not None:
            release_tracker_reminder_claim(conn, reminders.reminder_token)

    def _enforce_limits(self, conn: sqlite3.Connection, now: datetime) -> bool:
        for lane in self._lanes.values():
            if not lane.busy or lane.started_at is None:
                continue
            elapsed = (now - lane.started_at).total_seconds()
            if elapsed <= lane.limit_seconds:
                continue
            self._log(
                f"[jobs] {lane.name} job ({lane.doing or 'no target'}) has run for "
                f"{elapsed / 60:.0f} min, past its {lane.limit_seconds / 60:.0f} min limit; "
                "restarting the worker")
            try:
                with self._log_failure("hand back the running jobs' claims"):
                    self._release_claims(conn, now, stuck=lane)
                with self._log_failure("record the stuck fetch"):
                    self._record_stuck_fetch(conn, lane, now)
                self._save_status(conn, now, force=True)
            finally:
                # The jobs lock goes with the process, so the stuck thread can never overlap
                # the worker systemd starts next.
                self._exit_process(EXIT_STUCK)
            return True
        return False

    def _record_stuck_fetch(self, conn: sqlite3.Connection, lane: _Lane, now: datetime) -> None:
        """Records the failure of the Source a stuck fetch was working on, which the job itself
        can no longer do. Sources are fetched in order and each records its attempt as it ends, so
        that is the first one whose turn had come but that has no attempt since the job started.
        There is none when the job got stuck after fetching, while ranking."""
        if lane.name not in ("manual_fetch", "scheduled_fetch"):
            return
        scheduled = lane.name == "scheduled_fetch"
        channel = get_channel(conn, lane.channel_id)
        if channel is None:
            return
        schedule = ChannelFetchSchedule.from_channel(channel)
        for source in list_sources(conn, channel["id"]):
            attempted_at = source["last_attempt_at"]
            if (
                source["paused_at"]
                or (attempted_at and datetime.fromisoformat(attempted_at) >= lane.started_at)
                or (scheduled and not source_is_due(source, schedule, lane.started_at))
            ):
                continue
            record_fetch_error(
                conn, source["id"],
                f"Stopped after running past the {lane.limit_seconds / 60:.0f}-minute limit",
                now.isoformat(), scheduled=scheduled,
                error_kind=ConnectorHttpErrorKind.TRANSIENT.value)
            self._log(f"[jobs] recorded the stuck fetch as a failure of source {source['id']}")
            return

    async def _shutdown(self) -> None:
        running = [lane.task for lane in self._lanes.values() if lane.busy]
        if running:
            await asyncio.wait(running, timeout=self._config.shutdown_grace_seconds)
        conn = self._coordinator()
        still_running = self.busy_lanes()
        if still_running:
            self._log(f"[jobs] stopping with {', '.join(still_running)} still running; "
                      "handing their claims back")
        now = self._clock()
        if self._lock.held:
            self._release_claims(conn, now)
            self._save_status(conn, now, force=True)

    def _save_status(self, conn: sqlite3.Connection, now: datetime, *, force: bool = False) -> None:
        due = (self._last_status_write is None
               or (now - self._last_status_write).total_seconds()
               >= self._config.status_interval_seconds)
        if not (force or due or self._status_dirty):
            return
        try:
            save_status(
                conn,
                seen_at=now,
                last_sweep_started_at=self._last_sweep_started_at,
                lanes=tuple(lane.status() for lane in self._lanes.values()),
                sweeping_channel_id=self._lanes["scheduled_fetch"].channel_id,
            )
        except sqlite3.Error as exc:
            self._log(f"[jobs] could not save the worker status: {exc}")
            return
        self._last_status_write = now
        self._status_dirty = False
