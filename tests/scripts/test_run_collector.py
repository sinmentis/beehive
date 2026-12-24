import json
import sys
from unittest.mock import AsyncMock, patch

import pytest

from beehive.civic.events import CivicEventLogger
from beehive.domain.channels import ChannelKind


def _close_coroutine(coroutine):
    coroutine.close()


def _close_coroutine_returning(result):
    def close(coroutine):
        coroutine.close()
        return result

    return close


def _rewrite_result(*, failed=0):
    from beehive.collector.summary_rewrite import SummaryRewriteRunResult

    return SummaryRewriteRunResult(
        run_id="rewrite-1",
        dry_run=False,
        considered=1,
        rewritten=0 if failed else 1,
        already_migrated=0,
        no_longer_eligible=0,
        failed=failed,
        last_item_id=1,
    )


def _rollback_result(*, changed_since=0):
    from beehive.collector.summary_rewrite import SummaryRewriteRollbackResult

    return SummaryRewriteRollbackResult(
        run_id="rewrite-1",
        entries_found=1,
        reverted=0 if changed_since else 1,
        changed_since=changed_since,
    )


def test_fetch_mode_invokes_asyncio_run(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys, "argv", ["prog", "--mode", "fetch", "--db-path", str(tmp_path / "t.db")]
    )
    with patch(
        "scripts.run_collector.asyncio.run", side_effect=_close_coroutine
    ) as mock_run:
        from scripts.run_collector import main

        main()
    mock_run.assert_called_once()


def test_digest_mode_invokes_run_digest(monkeypatch, tmp_path):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(sys, "argv", ["prog", "--mode", "digest", "--db-path", db_path])
    with patch("scripts.run_collector.run_digest") as mock_digest:
        from scripts.run_collector import main

        main()
    mock_digest.assert_called_once_with(db_path)


def test_auction_reminders_mode_invokes_worker(monkeypatch, tmp_path):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(
        sys,
        "argv",
        ["prog", "--mode", "auction-reminders", "--db-path", db_path],
    )
    with patch("scripts.run_collector.run_auction_reminders") as mock_reminders:
        from scripts.run_collector import main

        main()
    mock_reminders.assert_called_once_with(db_path)


def test_tracker_reminders_mode_invokes_worker(monkeypatch, tmp_path):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(
        sys,
        "argv",
        ["prog", "--mode", "tracker-reminders", "--db-path", db_path],
    )
    with patch("scripts.run_collector.run_tracker_reminders") as mock_reminders:
        from scripts.run_collector import main

        main()
    mock_reminders.assert_called_once_with(db_path)


def test_deep_read_mode_invokes_asyncio_run(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys,
        "argv",
        ["prog", "--mode", "deep-read", "--db-path", str(tmp_path / "t.db")],
    )
    with patch(
        "scripts.run_collector.asyncio.run", side_effect=_close_coroutine
    ) as mock_run:
        from scripts.run_collector import main

        main()
    mock_run.assert_called_once()


def test_civic_run_mode_invokes_asyncio_run(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys,
        "argv",
        ["prog", "--mode", "civic-run", "--db-path", str(tmp_path / "t.db")],
    )
    with patch(
        "scripts.run_collector.run_civic_cycle", new_callable=AsyncMock
    ) as mock_run:
        from scripts.run_collector import main

        main()
    mock_run.assert_awaited_once()
    assert mock_run.await_args.args == (str(tmp_path / "t.db"),)
    assert isinstance(
        mock_run.await_args.kwargs["event_logger"], CivicEventLogger
    )


async def test_civic_model_failure_happens_before_scheduling(tmp_path, monkeypatch):
    from scripts import run_collector
    from beehive.civic.ai_gateway import CivicModelError
    from beehive.db.connection import connect, init_schema

    db_path = str(tmp_path / "civic.db")
    conn = connect(db_path)
    init_schema(conn)
    conn.close()
    preflight = AsyncMock(side_effect=CivicModelError("model_unavailable", "verifier"))
    monkeypatch.setattr(run_collector, "require_available_civic_models", preflight)
    with patch("beehive.civic.worker.CivicWorker") as worker:
        with pytest.raises(CivicModelError, match="model_unavailable"):
            await run_collector.run_civic_cycle(db_path)
        worker.assert_not_called()
    conn = connect(db_path)
    assert conn.execute("SELECT count(*) FROM civic_runs").fetchone()[0] == 0
    conn.close()


async def _daily_civic_job(tmp_path, monkeypatch, at, *, models=None):
    """One start of the real daily job at `at`, with an empty source and no network."""
    from beehive.civic import worker as worker_module
    from beehive.civic.documents import CivicFetchResult, CivicSourceHealth
    from scripts import run_collector
    from tests.civic.civic_worker_support import SOURCE_ENTRY

    real = worker_module.CivicWorker

    async def fetch(entry, now):
        return CivicFetchResult(
            source_key=entry.source_key, documents=(), health=CivicSourceHealth.EMPTY,
            fetched_at=now)

    def worker(*args, **kwargs):
        kwargs["source_entries"] = (SOURCE_ENTRY,)
        return real(*args, source_executor=fetch, now_fn=lambda: at, **kwargs)

    monkeypatch.setenv("CIVIC_SPOOL_ROOT", str(tmp_path / "spool"))
    monkeypatch.setattr(run_collector, "_utc_now", lambda: at)
    monkeypatch.setattr(run_collector, "require_available_civic_models", models or AsyncMock())
    with patch("beehive.civic.worker.CivicWorker", side_effect=worker):
        await run_collector.run_civic_cycle(str(tmp_path / "civic.db"))


def _civic_watch_db(tmp_path):
    from beehive.db.connection import connect, init_schema
    from tests.civic.civic_worker_support import create_partymap_watch

    conn = connect(str(tmp_path / "civic.db"))
    init_schema(conn)
    create_partymap_watch(conn)
    return conn


async def test_civic_job_fails_and_tells_the_owner_when_an_active_run_blocks_the_slot(
    tmp_path, monkeypatch,
):
    from datetime import timedelta

    from beehive.civic.scheduling import schedule_partymap_civic_run
    from beehive.db.civic_notifications import list_sendable_notifications
    from beehive.db.civic_runs import claim_civic_run, get_civic_run
    from scripts import run_collector
    from tests.civic.civic_worker_support import T0

    conn = _civic_watch_db(tmp_path)
    old = schedule_partymap_civic_run(conn, T0)[0].run
    day = T0 + timedelta(days=1)
    claim_civic_run(conn, old.id, day, 300, 3000)

    with pytest.raises(run_collector._CivicReportedFailure, match="1 slot"):
        await _daily_civic_job(tmp_path, monkeypatch, day)
    assert [n.dedupe_key.rsplit(":", 1)[1] for n in list_sendable_notifications(conn, day)] == [
        "blocked_active_run"]

    # Started again the same day, once the old Run is gone, the job serves today's slot.
    await _daily_civic_job(tmp_path, monkeypatch, day + timedelta(hours=1))
    assert get_civic_run(conn, old.id).status.value == "failed"
    assert [row["status"] for row in conn.execute(
        "SELECT status FROM civic_runs WHERE id != ?", (old.id,))] == ["completed"]
    conn.close()


async def test_civic_catch_up_settles_a_run_left_pending_past_its_deadline(
    tmp_path, monkeypatch,
):
    from datetime import timedelta

    from beehive.civic.scheduling import schedule_partymap_civic_run
    from beehive.db.civic_runs import claim_civic_run, get_civic_run, recover_expired_civic_runs
    from scripts import run_collector
    from tests.civic.civic_worker_support import T0

    conn = _civic_watch_db(tmp_path)
    daily = schedule_partymap_civic_run(conn, T0)[0].run
    claim_civic_run(conn, daily.id, T0, 60, 600)
    recover_expired_civic_runs(conn, T0 + timedelta(minutes=5))
    later = T0 + timedelta(hours=2)
    monkeypatch.setattr(run_collector, "_utc_now", lambda: later)
    monkeypatch.setattr(run_collector, "require_available_civic_models", AsyncMock())
    with patch("beehive.civic.worker.CivicWorker", side_effect=RuntimeError("stop")):
        with pytest.raises(ValueError, match="failed daily Run before the recovery slot"):
            await run_collector.run_civic_cycle(str(tmp_path / "civic.db"), catch_up_at=later)
        assert get_civic_run(conn, daily.id).error_code == "deadline_exceeded"

        later += timedelta(minutes=1)
        with pytest.raises(RuntimeError, match="stop"):
            await run_collector.run_civic_cycle(str(tmp_path / "civic.db"), catch_up_at=later)
    assert conn.execute("SELECT count(*) FROM civic_runs WHERE status = 'pending'").fetchone()[0]
    conn.close()


async def test_civic_job_that_fails_before_a_run_exists_tells_the_owner_once_a_day(
    tmp_path, monkeypatch,
):
    from beehive.civic.ai_gateway import CivicModelError
    from beehive.db.civic_notifications import list_sendable_notifications
    from tests.civic.civic_worker_support import T0

    conn = _civic_watch_db(tmp_path)
    missing = AsyncMock(side_effect=CivicModelError("model_unavailable", "verifier"))
    for _ in range(2):
        with pytest.raises(CivicModelError):
            await _daily_civic_job(tmp_path, monkeypatch, T0, models=missing)
    notice, = list_sendable_notifications(conn, T0)
    assert notice.subject == "Civic daily job failed: model_unavailable"
    conn.close()


async def test_civic_cycle_drafts_with_vetted_model_when_global_choice_is_unvetted(
    tmp_path, monkeypatch,
):
    from scripts import run_collector
    from beehive.db.connection import connect

    db_path = str(tmp_path / "civic.db")
    connect(db_path).close()
    monkeypatch.setattr(run_collector, "load_model", lambda _conn: "gpt-6.1-terra")
    preflight = AsyncMock(side_effect=RuntimeError("stop after preflight"))
    monkeypatch.setattr(run_collector, "require_available_civic_models", preflight)
    with pytest.raises(RuntimeError, match="stop after preflight"):
        await run_collector.run_civic_cycle(db_path)
    preflight.assert_awaited_once_with("claude-haiku-4.5")


def test_civic_catch_up_preserves_failed_run_and_is_idempotent(tmp_path):
    from datetime import timedelta
    from beehive.civic.scheduling import enqueue_partymap_catch_up, schedule_partymap_civic_run
    from beehive.db.civic_runs import fail_pending_civic_run, get_civic_run
    from beehive.db.connection import connect, init_schema
    from tests.civic.civic_worker_support import T0, create_partymap_watch

    conn = connect(str(tmp_path / "civic.db"))
    init_schema(conn)
    create_partymap_watch(conn)
    daily = schedule_partymap_civic_run(conn, T0)[0].run
    assert daily is not None
    failed_at = T0 + timedelta(minutes=1)
    fail_pending_civic_run(conn, daily.id, failed_at, "model_unavailable")
    original = get_civic_run(conn, daily.id)
    recovery_at = T0 + timedelta(hours=1)
    recovery = enqueue_partymap_catch_up(conn, recovery_at, recovery_at)
    assert recovery.id != daily.id
    assert get_civic_run(conn, daily.id) == original
    assert enqueue_partymap_catch_up(conn, recovery_at, recovery_at) == recovery
    assert conn.execute("SELECT count(*) FROM civic_runs").fetchone()[0] == 2
    with pytest.raises(ValueError, match="future"):
        enqueue_partymap_catch_up(conn, recovery_at + timedelta(seconds=1), recovery_at)
    with pytest.raises(ValueError, match="active"):
        enqueue_partymap_catch_up(
            conn, recovery_at + timedelta(seconds=1), recovery_at + timedelta(seconds=1))
    conn.close()


def test_civic_catch_up_cannot_replace_a_successful_daily_run(tmp_path):
    from datetime import timedelta
    from beehive.civic.scheduling import enqueue_partymap_catch_up, schedule_partymap_civic_run
    from beehive.db.connection import connect, init_schema
    from beehive.db.civic_runs import claim_civic_run, complete_civic_run
    from beehive.domain.civic import CivicRunStatus
    from tests.civic.civic_worker_support import T0, create_partymap_watch

    conn = connect(str(tmp_path / "civic.db"))
    init_schema(conn)
    create_partymap_watch(conn)
    daily = schedule_partymap_civic_run(conn, T0)[0].run
    lease = claim_civic_run(conn, daily.id, T0, 60, 120)
    complete_civic_run(conn, daily.id, lease.run.claim_token, CivicRunStatus.COMPLETED, T0)
    with pytest.raises(ValueError, match="failed daily"):
        enqueue_partymap_catch_up(conn, T0 + timedelta(hours=1), T0 + timedelta(hours=1))
    assert conn.execute("SELECT count(*) FROM civic_runs").fetchone()[0] == 1
    conn.close()


@pytest.mark.parametrize(
    ("mode", "function_name"),
    [
        ("civic-outcomes", "run_civic_outcomes"),
        ("civic-recover", "run_civic_recovery"),
        ("civic-maintenance", "run_civic_maintenance"),
    ],
)
def test_civic_maintenance_modes_dispatch(monkeypatch, tmp_path, mode, function_name):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(
        sys, "argv", ["prog", "--mode", mode, "--db-path", db_path])
    with patch(f"scripts.run_collector.{function_name}") as operation:
        from scripts.run_collector import main

        main()
    operation.assert_called_once()
    assert operation.call_args.args == (db_path,)
    assert isinstance(operation.call_args.kwargs["event_logger"], CivicEventLogger)


async def _civic_projection_backlog(tmp_path, count):
    from beehive.civic.spool import CivicSpool
    from beehive.db.connection import connect, init_schema
    from scripts.run_collector import _emit_civic_batches
    from tests.civic.civic_worker_support import (
        MutableClock,
        create_partymap_watch,
        seal_empty_daily_batches,
    )

    conn = connect(str(tmp_path / "civic.db"))
    init_schema(conn)
    create_partymap_watch(conn)
    clock = MutableClock()
    batch_ids = await seal_empty_daily_batches(conn, count, clock)
    spool = CivicSpool(tmp_path / "civic-spool", shadow=True)
    writes, errors = _emit_civic_batches(conn, spool, clock())
    assert errors == ()
    assert [write.batch_id for write in writes] == batch_ids
    assert not any(write.replayed for write in writes)
    return conn, clock, spool, batch_ids


async def test_civic_projection_rotates_bounded_verification_over_every_file(tmp_path):
    from datetime import timedelta

    from beehive.db.civic_batches import get_civic_batch
    from beehive.domain.civic import CivicBatchStatus
    from scripts.run_collector import _emit_civic_batches

    conn, clock, spool, batch_ids = await _civic_projection_backlog(tmp_path, 23)
    tampered = get_civic_batch(conn, batch_ids[-1])
    (spool.inbox / f"{tampered.idempotency_key}.json").write_bytes(b'{"changed":true}')

    verified, failed = set(), []
    for _ in range(3):
        clock.now += timedelta(minutes=5)
        writes, errors = _emit_civic_batches(conn, spool, clock())
        assert len(writes) + len(errors) <= 20
        assert all(write.replayed for write in writes)
        verified |= {write.batch_id for write in writes}
        failed += [error["batch_id"] for error in errors]

    assert failed == [tampered.id]
    assert verified == set(batch_ids) - {tampered.id}
    quarantined = get_civic_batch(conn, tampered.id)
    assert quarantined.status is CivicBatchStatus.QUARANTINED
    assert quarantined.error_code == "spool_integrity_mismatch"


@pytest.mark.parametrize("replacement", ["symlink", "directory", "deleted"])
async def test_civic_projection_rechecks_non_regular_inbox_entries_every_pass(
    tmp_path, replacement
):
    from datetime import timedelta

    from beehive.db.civic_batches import get_civic_batch, get_frozen_publication
    from beehive.domain.civic import CivicBatchStatus
    from scripts.run_collector import _emit_civic_batches

    conn, clock, spool, batch_ids = await _civic_projection_backlog(tmp_path, 23)
    clock.now += timedelta(minutes=5)
    window = spool.plan_projection(conn, clock()).verification_batch_ids
    target = get_civic_batch(
        conn, next(batch_id for batch_id in batch_ids if batch_id not in window))
    path = spool.inbox / f"{target.idempotency_key}.json"
    path.unlink()
    if replacement == "symlink":
        decoy = tmp_path / "decoy.json"
        decoy.write_bytes(get_frozen_publication(conn, target.id))
        path.symlink_to(decoy)
    elif replacement == "directory":
        path.mkdir()

    writes, errors = _emit_civic_batches(conn, spool, clock())

    if replacement == "deleted":
        assert errors == ()
        assert target.id in {write.batch_id for write in writes if not write.replayed}
        assert path.read_bytes() == get_frozen_publication(conn, target.id)
        return
    assert [error["batch_id"] for error in errors] == [target.id]
    batch = get_civic_batch(conn, target.id)
    assert batch.status is CivicBatchStatus.QUARANTINED
    assert batch.error_code == "spool_integrity_mismatch"


def test_civic_cli_failure_is_structured_without_secret_traceback(
    monkeypatch, tmp_path, capsys
):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(
        sys,
        "argv",
        ["prog", "--mode", "civic-recover", "--db-path", db_path],
    )
    def fail(_db_path, *, event_logger):
        event_logger.emit("civic.test.started", status="started")
        raise RuntimeError(
            "Bearer secret-token prompt=private-prompt model_response=private-output"
        )

    with patch("scripts.run_collector.run_civic_recovery", side_effect=fail):
        from scripts.run_collector import main

        with pytest.raises(SystemExit) as excinfo:
            main()

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert [event["event"] for event in events] == [
        "civic.test.started",
        "civic.command.failed",
    ]
    assert events[-1]["error_class"] == "RuntimeError"
    assert len({event["correlation_id"] for event in events}) == 1
    assert "secret-token" not in captured.out
    assert "private-prompt" not in captured.out
    assert "private-output" not in captured.out


def test_summary_rewrite_dry_run_mode_invokes_asyncio_run(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prog",
            "--mode",
            "rewrite-unread-summaries",
            "--db-path",
            str(tmp_path / "t.db"),
            "--run-id",
            "rewrite-1",
            "--high-water-item-id",
            "42",
            "--dry-run",
        ],
    )
    with patch(
        "scripts.run_collector.asyncio.run",
        side_effect=_close_coroutine_returning(_rewrite_result()),
    ) as mock_run:
        from scripts.run_collector import main

        main()
    mock_run.assert_called_once()


@pytest.mark.parametrize(
    "extra_args",
    [
        [],
        ["--run-id", "rewrite-1", "--high-water-item-id", "42"],
        [
            "--run-id",
            "rewrite-1",
            "--high-water-item-id",
            "42",
            "--dry-run",
            "--confirm-rewrite",
        ],
    ],
)
def test_summary_rewrite_mode_requires_explicit_safe_execution_choice(
    monkeypatch,
    tmp_path,
    extra_args,
):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prog",
            "--mode",
            "rewrite-unread-summaries",
            "--db-path",
            str(tmp_path / "t.db"),
            *extra_args,
        ],
    )
    from scripts.run_collector import main

    with pytest.raises(SystemExit):
        main()


def test_summary_rollback_requires_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prog",
            "--mode",
            "rollback-unread-summaries",
            "--db-path",
            str(tmp_path / "t.db"),
            "--run-id",
            "rewrite-1",
        ],
    )
    from scripts.run_collector import main

    with pytest.raises(SystemExit):
        main()


def test_summary_rollback_mode_calls_rollback(monkeypatch, tmp_path):
    db_path = str(tmp_path / "t.db")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prog",
            "--mode",
            "rollback-unread-summaries",
            "--db-path",
            db_path,
            "--run-id",
            "rewrite-1",
            "--confirm-rollback",
        ],
    )
    with patch("scripts.run_collector.run_unread_summary_rollback") as mock_rollback:
        mock_rollback.return_value = _rollback_result()
        from scripts.run_collector import main

        main()

    mock_rollback.assert_called_once_with(db_path, run_id="rewrite-1")


def test_summary_rewrite_mode_exits_nonzero_when_any_item_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prog",
            "--mode",
            "rewrite-unread-summaries",
            "--db-path",
            str(tmp_path / "t.db"),
            "--run-id",
            "rewrite-1",
            "--high-water-item-id",
            "42",
            "--confirm-rewrite",
        ],
    )

    with patch(
        "scripts.run_collector.asyncio.run",
        side_effect=_close_coroutine_returning(_rewrite_result(failed=1)),
    ):
        from scripts.run_collector import main

        with pytest.raises(SystemExit) as exc_info:
            main()

    assert exc_info.value.code == 1


def test_summary_rollback_mode_exits_nonzero_when_entries_remain(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "prog",
            "--mode",
            "rollback-unread-summaries",
            "--db-path",
            str(tmp_path / "t.db"),
            "--run-id",
            "rewrite-1",
            "--confirm-rollback",
        ],
    )
    with patch(
        "scripts.run_collector.run_unread_summary_rollback",
        return_value=_rollback_result(changed_since=1),
    ):
        from scripts.run_collector import main

        with pytest.raises(SystemExit) as exc_info:
            main()

    assert exc_info.value.code == 1


@pytest.mark.asyncio
async def test_run_deep_read_bootstraps_schema(tmp_path):
    from beehive.db.connection import connect
    from scripts.run_collector import run_deep_read

    db_path = str(tmp_path / "brand_new.db")
    with patch(
        "beehive.collector.deep_read_worker.process_deep_read_queue",
        new=AsyncMock(),
    ) as mock_process:
        await run_deep_read(db_path)

    conn = connect(db_path)
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='deep_reads'"
    ).fetchone()
    conn.close()
    mock_process.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_unread_summary_rewrite_loads_language_and_prints_result(
    tmp_path,
    capsys,
):
    from beehive.db.connection import connect, init_schema
    from beehive.ai.model_selection import save_model
    from beehive.localization import save_language
    from scripts.run_collector import run_unread_summary_rewrite

    db_path = str(tmp_path / "rewrite.db")
    conn = connect(db_path)
    init_schema(conn)
    save_language(conn, "de")
    save_model(conn, "claude-sonnet-5")
    conn.close()

    with patch(
        "scripts.run_collector.run_summary_rewrite",
        new=AsyncMock(),
    ) as mock_rewrite:
        from beehive.collector.summary_rewrite import SummaryRewriteRunResult

        mock_rewrite.return_value = SummaryRewriteRunResult(
            run_id="rewrite-1",
            dry_run=True,
            considered=0,
            rewritten=0,
            already_migrated=0,
            no_longer_eligible=0,
            failed=0,
            last_item_id=0,
        )
        result = await run_unread_summary_rewrite(
            db_path,
            high_water_item_id=42,
            run_id="rewrite-1",
            dry_run=True,
        )

    assert mock_rewrite.await_args.args[3].code == "de"
    assert mock_rewrite.await_args.kwargs["model"] == "claude-sonnet-5"
    assert '"run_id": "rewrite-1"' in capsys.readouterr().out
    assert result == mock_rewrite.return_value


@pytest.mark.asyncio
async def test_run_fetch_bootstraps_schema_on_fresh_db(tmp_path, monkeypatch):
    """Regression test: a freshly-deployed beehive-data.volume has no tables until
    something calls init_schema. run_fetch must not crash with "no such table" on a DB
    file that has never been initialized."""
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    from scripts.run_collector import run_fetch

    await run_fetch(str(tmp_path / "brand_new.db"))


def test_run_digest_bootstraps_schema_on_fresh_db(tmp_path, monkeypatch):
    """Same regression, for the digest path: send_email_group_digests must not crash on a DB
    that's never had init_schema called on it (it needs the channels table to exist)."""
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from scripts.run_collector import run_digest

    run_digest(str(tmp_path / "brand_new.db"))


@pytest.mark.asyncio
async def test_run_fetch_loads_and_passes_the_stored_platform_language(
    tmp_path, monkeypatch
):
    """The Localizer is loaded once, right after init_schema, and passed explicitly into
    run_channel_cycle -- never read from a process-global."""
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from beehive.db.channels import create_channel
    from beehive.db.connection import connect, init_schema
    from beehive.ai.model_selection import save_model
    from beehive.localization import save_language
    from scripts.run_collector import run_fetch

    db_path = str(tmp_path / "t.db")
    conn = connect(db_path)
    init_schema(conn)
    save_language(conn, "ja")
    save_model(conn, "gpt-5.6-sol")
    create_channel(conn, "Some Channel", "profile")
    conn.close()

    with patch(
        "beehive.collector.jobs.run_channel_cycle",
        new=AsyncMock(),
    ) as mock_cycle:
        await run_fetch(db_path)

    localizer = mock_cycle.await_args.kwargs["localizer"]
    assert localizer.code == "ja"
    assert localizer.llm_name == "Japanese"
    assert mock_cycle.await_args.kwargs["model"] == "gpt-5.6-sol"


@pytest.mark.asyncio
async def test_run_fetch_defaults_to_english_when_no_language_is_stored(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from beehive.db.channels import create_channel
    from beehive.db.connection import connect, init_schema
    from scripts.run_collector import run_fetch

    db_path = str(tmp_path / "t.db")
    conn = connect(db_path)
    init_schema(conn)
    create_channel(conn, "Some Channel", "profile")
    conn.close()

    with patch(
        "beehive.collector.jobs.run_channel_cycle",
        new=AsyncMock(),
    ) as mock_cycle:
        await run_fetch(db_path)

    localizer = mock_cycle.await_args.kwargs["localizer"]
    assert localizer.code == "en"
    assert localizer.llm_name == "English"
    assert mock_cycle.await_args.kwargs["model"] == "claude-haiku-4.5"


def test_run_digest_loads_and_passes_the_stored_platform_language(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from beehive.db.connection import connect, init_schema
    from beehive.localization import save_language
    from scripts.run_collector import run_digest

    db_path = str(tmp_path / "t.db")
    conn = connect(db_path)
    init_schema(conn)
    save_language(conn, "fr")
    conn.close()

    with patch("beehive.collector.jobs.send_email_group_digests") as mock_send:
        run_digest(db_path)

    localizer = mock_send.call_args.args[-1]
    assert localizer.code == "fr"


def test_run_digest_still_evaluates_groups_when_research_email_fails(
    tmp_path,
    monkeypatch,
):
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from scripts.run_collector import run_digest

    failure = RuntimeError("research delivery failed")
    with (
        patch(
            "beehive.collector.jobs.send_research_completion_notifications",
            side_effect=ExceptionGroup("research failed", [failure]),
        ),
        patch("beehive.collector.jobs.send_email_group_digests") as mock_groups,
    ):
        with pytest.raises(ExceptionGroup, match="scheduled emails failed") as exc_info:
            run_digest(str(tmp_path / "t.db"))

    mock_groups.assert_called_once()
    assert exc_info.value.exceptions == (failure,)


class _ManualTriggerStubConnector:
    type_key = "manual_trigger_stub"
    supported_channel_kinds = frozenset(ChannelKind)

    def validate_config(self, config):
        pass

    def fetch(self, config):
        return []


@pytest.mark.asyncio
async def test_run_fetch_passes_each_channels_effective_recipient(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from beehive.db import app_state
    from beehive.db.channels import create_channel, update_channel
    from beehive.db.connection import connect, init_schema
    from scripts.run_collector import run_fetch

    db_path = str(tmp_path / "routing.db")
    conn = connect(db_path)
    init_schema(conn)
    app_state.set(conn, "default_digest_email", "default@example.com")
    inherited = create_channel(conn, "Inherited", "profile")
    overridden = create_channel(conn, "Overridden", "profile")
    update_channel(
        conn,
        overridden,
        "Overridden",
        "profile",
        fetch_interval_hours=3,
        digest_email="channel@example.com",
    )
    conn.close()

    with patch(
        "beehive.collector.jobs.run_channel_cycle",
        new=AsyncMock(),
    ) as mock_cycle:
        await run_fetch(db_path)

    recipients = {
        call.args[1]["id"]: call.kwargs["recipient"]
        for call in mock_cycle.await_args_list
    }
    assert recipients == {
        inherited: "default@example.com",
        overridden: "channel@example.com",
    }
    assert all(
        call.kwargs.get("force_fetch") is not True
        for call in mock_cycle.await_args_list
    )
    # the Localizer is loaded once and passed explicitly into every Channel's cycle, never
    # read again from a process-global.
    localizers = {call.kwargs["localizer"] for call in mock_cycle.await_args_list}
    assert len(localizers) == 1
    assert next(iter(localizers)).code == "en"


@pytest.mark.asyncio
async def test_run_fetch_skips_channel_with_invalid_override_and_continues(
    tmp_path, monkeypatch, capsys
):
    """A single Channel with a malformed override must not abort the whole fetch run:
    other Channels still get processed and the bad one is logged and skipped."""
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from beehive.db.channels import create_channel
    from beehive.db.connection import connect, init_schema
    from scripts.run_collector import run_fetch

    db_path = str(tmp_path / "routing.db")
    conn = connect(db_path)
    init_schema(conn)
    good = create_channel(conn, "Good Channel", "profile")
    bad = create_channel(conn, "Bad Channel", "profile")
    conn.execute(
        "UPDATE channels SET digest_email = ? WHERE id = ?",
        ("one@example.com,two@example.com", bad),
    )
    conn.commit()
    conn.close()

    with patch(
        "beehive.collector.jobs.run_channel_cycle",
        new=AsyncMock(),
    ) as mock_cycle:
        await run_fetch(db_path)

    processed = {call.args[1]["id"] for call in mock_cycle.await_args_list}
    assert processed == {good}
    assert "Bad Channel" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_run_fetch_isolates_alert_delivery_config_error_and_still_raises(
    tmp_path, monkeypatch, capsys
):
    """An EmailConfigurationError raised by run_channel_cycle (e.g. an LLM-failure alert
    with no recipient configured) must not abort the whole run: later Channels are still
    attempted, and the run still fails afterwards with an ExceptionGroup carrying the error."""
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("DIGEST_EMAIL_TO", "fallback@example.com")
    from beehive.db.channels import create_channel
    from beehive.db.connection import connect, init_schema
    from beehive.email_routing import EmailConfigurationError
    from scripts.run_collector import run_fetch

    db_path = str(tmp_path / "routing.db")
    conn = connect(db_path)
    init_schema(conn)
    create_channel(conn, "First Channel", "profile")
    create_channel(conn, "Second Channel", "profile")
    conn.close()

    config_error = EmailConfigurationError("No email recipient is configured")

    def cycle(conn, channel, notifier, *, recipient=None, localizer=None, model=None,
              force_fetch=False):
        if channel["name"] == "First Channel":
            raise config_error

    with patch(
        "beehive.collector.jobs.run_channel_cycle",
        new=AsyncMock(side_effect=cycle),
    ) as mock_cycle:
        with pytest.raises(ExceptionGroup) as excinfo:
            await run_fetch(db_path)

    processed = {call.args[1]["name"] for call in mock_cycle.await_args_list}
    assert processed == {"First Channel", "Second Channel"}
    assert config_error in excinfo.value.exceptions
    assert "First Channel" in capsys.readouterr().out


def test_collector_registers_both_hackernews_source_types():
    import scripts.run_collector  # noqa: F401
    from beehive.connectors.registry import get

    assert get("hackernews_stories").type_key == "hackernews_stories"
    assert get("hackernews_query").type_key == "hackernews_query"


def test_official_feed_connectors_are_registered_for_the_collector():
    import scripts.run_collector  # noqa: F401
    from beehive.connectors.registry import get

    for type_key in ("rbnz_news", "nz_government_news", "federal_reserve_news"):
        assert get(type_key).type_key == type_key


def test_international_clearance_connector_is_registered_for_the_collector():
    import scripts.run_collector  # noqa: F401
    from beehive.connectors.registry import get

    assert get("international_clearance").type_key == "international_clearance"


def test_non_deep_read_modes_do_not_load_article_extraction():
    # Every timer tick imports this module; the article extractor is only for deep-read.
    import subprocess
    import sys

    probe = (
        "import sys, scripts.run_collector; "
        "print('trafilatura' in sys.modules, 'beehive.collector.deep_read_worker' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True)

    assert result.stdout.split() == ["False", "False"]


def test_job_modes_refuse_to_run_while_another_process_runs_jobs(tmp_path, monkeypatch):
    from beehive.collector.jobs_lock import JobsLock
    from scripts.run_collector import main

    db_path = str(tmp_path / "busy.db")
    worker_lock = JobsLock(db_path)
    assert worker_lock.try_acquire()
    monkeypatch.setattr("sys.argv", ["run_collector", "--mode", "fetch", "--db-path", db_path])

    with patch("scripts.run_collector.run_fetch") as run_fetch:
        with pytest.raises(SystemExit) as excinfo:
            main()

    run_fetch.assert_not_called()
    assert "Another process is running background jobs" in str(excinfo.value)
    worker_lock.release()


def test_a_job_mode_holds_the_lock_while_it_runs_and_frees_it_after(tmp_path, monkeypatch):
    from beehive.collector.jobs_lock import JobsLock
    from scripts.run_collector import main

    db_path = str(tmp_path / "solo.db")
    monkeypatch.setattr("sys.argv", ["run_collector", "--mode", "digest", "--db-path", db_path])
    seen = {}

    def digest(path):
        seen["lock_free_during_run"] = JobsLock(path).try_acquire()

    with patch("scripts.run_collector.run_digest", side_effect=digest):
        main()

    assert seen["lock_free_during_run"] is False
    assert JobsLock(db_path).try_acquire() is True
