"""Runs the restore commands of deploy/README.md as they are written, against a throwaway home
directory whose live database still has a write-ahead log."""
from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from beehive.civic.spool import CivicSpool
from beehive.db.civic_batches import get_civic_batch
from beehive.db.connection import connect, init_schema
from tests.civic.civic_worker_support import (
    MutableClock,
    create_partymap_watch,
    seal_empty_daily_batches,
)

_DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
_STAMP = "beehive-YYYYMMDD-HHMMSS.db.gz"


def _restore_blocks() -> list[str]:
    section = (_DEPLOY / "README.md").read_text().split("\nRestore:\n", 1)[1]
    section = section.split("\n## ", 1)[0]
    return [re.sub(r"(?m)^   ", "", block)
            for block in re.findall(r"(?ms)^   ```bash\n(.*?)^   ```", section)]


def test_restore_stops_every_civic_unit_before_touching_the_database():
    stop, *later = _restore_blocks()
    for unit in ("beehive-civic.timer", "beehive-civic-maintenance.timer",
                 "beehive-civic.service", "beehive-civic-maintenance.service",
                 "beehive-web.service", "beehive-jobs.service", "beehive-research.service"):
        assert unit in stop
    assert "mv " not in stop and "gunzip" in later[0]


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("gunzip") is None, reason="needs bash and gzip")
def test_the_restore_commands_replace_a_live_database_that_has_a_write_ahead_log(tmp_path):
    volume = tmp_path / ".local/share/containers/storage/volumes/beehive-data/_data"
    backups = tmp_path / "backups/beehive"
    bin_dir = tmp_path / ".local/bin"
    for directory in (volume, backups, bin_dir):
        directory.mkdir(parents=True)
    verify = bin_dir / "verify-beehive-backup.py"
    shutil.copy(_DEPLOY / "backup" / verify.name, verify)
    verify.chmod(0o755)

    source = connect(str(tmp_path / "old.db"))
    init_schema(source)
    source.execute("INSERT INTO app_state (key, value) VALUES ('restored', 'yes')")
    source.commit()
    source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    source.close()
    (backups / _STAMP).write_bytes(gzip.compress((tmp_path / "old.db").read_bytes()))

    live = connect(str(volume / "beehive.db"))
    init_schema(live)
    assert (volume / "beehive.db-wal").stat().st_size > 0

    _stop, unpack, swap, *_ = _restore_blocks()
    result = subprocess.run(
        ["bash", "-euc", unpack + swap], env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert not (volume / "beehive.db-wal").exists()
    live.close()

    restored = sqlite3.connect(volume / "beehive.db")
    assert restored.execute(
        "SELECT value FROM app_state WHERE key = 'restored'").fetchone() == ("yes",)
    restored.close()


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
async def test_the_civic_step_moves_only_what_the_restored_database_does_not_know(tmp_path):
    volume = tmp_path / ".local/share/containers/storage/volumes/beehive-data/_data"
    volume.mkdir(parents=True)
    spool = CivicSpool(tmp_path / ".local/share/partymap-intake")
    clock = MutableClock()
    live = connect(str(tmp_path / "live.db"))
    init_schema(live)
    create_partymap_watch(live)
    old_id, = await seal_empty_daily_batches(live, 1, clock)
    spool.emit_sealed_batches(live, clock())
    backup = connect(str(volume / "beehive.db"))
    live.backup(backup)
    archive = tmp_path / "archive.gz"
    archive.touch()

    # After the backup: PartyMap answers the older Batch, and two more are published, of which it
    # has answered one.
    clock.now += timedelta(days=1)
    new_ids = await seal_empty_daily_batches(live, 2, clock)
    spool.emit_sealed_batches(live, clock())
    spool.outcomes.mkdir(parents=True, exist_ok=True)
    for batch_id in (old_id, new_ids[0]):
        batch = get_civic_batch(live, batch_id)
        (spool.outcomes / f"{batch_id}.json").write_text(json.dumps({
            "schema_version": 1, "idempotency_key": batch.idempotency_key,
            "payload_hash": batch.payload_hash, "outcome": "accepted",
            "recorded_at": clock().isoformat(), "proposal": None}))
    live.close()

    settle = _restore_blocks()[-1]
    result = subprocess.run(
        ["bash", "-euc", f"VOL={volume}\nARCHIVE={archive}\n{settle}"],
        env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr

    spool.emit_sealed_batches(backup, clock())
    outcomes = spool.process_outcomes(backup, clock(), now_fn=clock)
    assert [(item.batch_id, item.disposition.value) for item in outcomes] == [(old_id, "accepted")]
    assert not list(spool.inbox.glob("*.json"))
    backup.close()
