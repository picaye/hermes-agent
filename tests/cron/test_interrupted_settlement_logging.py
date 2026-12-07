"""Per-ID log lines for successor reclaim/settlement (t_2fee21c7, incident 2026-12-02).

The 2026-12-02 restart forensics failed on attribution: gateway.log carried only
count-only lines ("Marked %d interrupted cron execution(s) unknown after restart")
while the durable rows named no per-job trace, so the 15:01:45-48 cross-store sweep
could not be tied to the 14:59:42 restart without sqlite digging — and the literal
``error='interrupted'`` settlement rows left no log line at all naming the execution.

Both writes now name the IDs:
* ``recover_interrupted_executions`` logs one WARNING per reclaimed attempt
  (job_id, execution_id, prior status, owner pid, claimed_at, reason);
* ``recover_receipted_execution`` (the unattended-admission settlement replay chain
  gateway/session_unattended_unknown.py → scheduler_authority.reconcile_pending →
  finish_completed_run(recovered=True)) logs one INFO per settled attempt naming
  job_id, execution_id, the prior owner pid and reason
  ``successor settlement of <prior_pid>``.

Rows and states are unchanged — these tests assert the log surface only.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import timedelta

import pytest

import cron.executions as executions_mod
from cron.executions import (
    _hermes_now,
    _transaction,
    recover_interrupted_executions,
    recover_receipted_execution,
)


@pytest.fixture(autouse=True)
def _ledger(monkeypatch, tmp_path):
    monkeypatch.setattr(executions_mod, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    # Metrics projection is not the subject here (same best-effort posture as
    # _emit_execution_state, which already swallows its own failures).
    monkeypatch.setattr(executions_mod, "record_cron_finish", lambda *a, **k: None)


def _seed(job_id: str, *, status: str, process_id: str, pid: int, age_seconds: float) -> str:
    claimed_at = (_hermes_now() - timedelta(seconds=age_seconds)).isoformat()
    with _transaction() as conn:
        eid = uuid.uuid4().hex
        conn.execute(
            """INSERT INTO executions
               (id, job_id, status, source, process_id, pid, process_started_at, claimed_at)
               VALUES (?, ?, ?, 'cron', ?, ?, ?, ?)""",
            (eid, job_id, status, process_id, pid, int(time.time()), claimed_at),
        )
    return eid


def _reclaim_lines(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if "Cron dead-owner reclaim" in r.getMessage()
    ]


def test_reclaim_line_names_job_execution_and_owner(monkeypatch, caplog):
    """The reclaim warning names every reclaimed ID so the sweep is attributable."""
    monkeypatch.setenv("HERMES_CRON_TIMEOUT", "600")
    bound = executions_mod._live_owner_stale_after_seconds()
    monkeypatch.setattr(executions_mod, "_owner_is_live", lambda pid, started_at: True)
    eid = _seed("job-noon-sweep", status="running", process_id="ext-proc", pid=41111,
                age_seconds=bound + 60)

    with caplog.at_level(logging.WARNING, logger="cron.executions"):
        assert recover_interrupted_executions() == 1

    lines = _reclaim_lines(caplog)
    assert len(lines) == 1, lines
    line = lines[0]
    for needle in ("job_id=job-noon-sweep", f"execution_id={eid}", "running->unknown",
                   "owner_pid=41111"):
        assert needle in line, line


def test_reclaim_line_absent_when_nothing_reclaimed(monkeypatch, caplog):
    """Count-zero sweeps stay silent: the line is tied to a nonzero ``changed``, not to the call."""
    monkeypatch.setenv("HERMES_CRON_TIMEOUT", "3600")
    monkeypatch.setattr(executions_mod, "_owner_is_live", lambda pid, started_at: True)
    _seed("job-recent", status="running", process_id="ext-proc", pid=42222, age_seconds=60)

    with caplog.at_level(logging.WARNING, logger="cron.executions"):
        assert recover_interrupted_executions() == 0

    assert _reclaim_lines(caplog) == []


def test_receipt_settlement_line_names_successor_and_prior_owner(monkeypatch, caplog):
    """The settlement replay logs one INFO naming job_id, execution_id, prior owner pid
    and the ``successor settlement of <pid>`` reason — for the rows that previously left
    only a literal ``error='interrupted'`` behind."""
    monkeypatch.setattr(executions_mod, "_owner_is_live", lambda pid, started_at: False)
    eid = _seed("job-lost-fire", status="running", process_id="dead-proc", pid=13579,
                age_seconds=5400)

    with caplog.at_level(logging.INFO, logger="cron.executions"):
        record = recover_receipted_execution(
            eid, "job-lost-fire", success=False, error="interrupted")

    assert record is not None and record["status"] == "failed"
    lines = [r.getMessage() for r in caplog.records if "Cron receipt settlement" in r.getMessage()]
    assert len(lines) == 1, lines
    line = lines[0]
    for needle in ("job_id=job-lost-fire", f"execution_id={eid}", "previous_owner_pid=13579",
                   "successor settlement of 13579", "error=interrupted"):
        assert needle in line, line


def test_receipt_settlement_line_absent_for_live_owner(monkeypatch, caplog):
    """A live foreign firer still owns its row: no settlement, and no settlement line."""
    monkeypatch.setattr(executions_mod, "_owner_is_live", lambda pid, started_at: True)
    eid = _seed("job-in-flight", status="running", process_id="ext-proc", pid=43333,
                age_seconds=60)

    with caplog.at_level(logging.INFO, logger="cron.executions"):
        assert recover_receipted_execution(eid, "job-in-flight", success=False,
                                           error="interrupted") is None

    assert [r for r in caplog.records if "Cron receipt settlement" in r.getMessage()] == []


def test_settlement_lines_route_to_gateway_log():
    """The card's premise is analyst-readable attribution in gateway.log, and the
    gateway.log file handler only accepts records whose logger name starts with a
    COMPONENT_PREFIXES['gateway'] entry. cron.executions must be listed (narrowly —
    the rest of ``cron`` stays out) or the per-ID lines silently live only in
    agent.log again."""
    from hermes_logging import COMPONENT_PREFIXES, _ComponentFilter

    assert "cron.executions" in COMPONENT_PREFIXES["gateway"]
    gw_filter = _ComponentFilter(COMPONENT_PREFIXES["gateway"])
    record = logging.LogRecord(
        "cron.executions", logging.INFO, "cron/executions.py", 1,
        "Cron dead-owner reclaim: job_id=x", (), None)
    assert gw_filter.filter(record)
    other = logging.LogRecord(
        "cron.scheduler_provider", logging.WARNING, "cron/scheduler_provider.py", 1,
        "Marked 1 interrupted cron execution(s)", (), None)
    assert not gw_filter.filter(other)
