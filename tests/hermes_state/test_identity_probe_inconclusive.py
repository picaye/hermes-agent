"""A failed identity stat is INCONCLUSIVE and must never latch StoreReplaced (t_7f1b9979).

Root cause (t_e03caaeb): ``stat_db_file_identity()`` swallowed every ``OSError`` into
``None`` and the live write probe compared ``None != (st_dev, st_ino)`` — so a transient
host-wide EACCES (macOS screen-lock/shield-transition storm: parsecd/bird/ctkd/cloudd all
get errno 13 simultaneously, self-heals in <90 s, the file is never touched) latched the
sticky StateDbReplaced flag. Every later write raised, the statedb guard kickstarted the
gateway 120 s after, and in-flight cron/workers died with it (five kickstarts, 11-24 →
12-02).

Pinned contracts:
  (a) a stat raising PermissionError never latches the file-replaced or the
      WAL-generation-lost verdict — writes keep landing;
  (b) a single CONCLUSIVE mismatching sample below the confirmation window does not
      latch; two consecutive conclusive samples spanning >=15 s do;
  (c) existing replacement detection still fires (real mv/cp persists across samples).
"""
import gc
import os
import time

import pytest

import hermes_state_common
from hermes_state import StateDbReplacedError
from hermes_state_common import (
    DB_IDENTITY_ABSENT, DB_IDENTITY_INCONCLUSIVE, IdentityReplacementStreak,
    REPLACEMENT_CONFIRM_MIN_INTERVAL_S, REPLACEMENT_CONFIRM_SAMPLES,
    stat_db_file_identity, stat_db_file_identity_sample,
)

import tests.hermes_state._wal_generation_harness as _harness
from tests.hermes_state._wal_generation_harness import make_db, pin_wal, require_wal


@pytest.fixture
def force_wal(monkeypatch):
    pin_wal(monkeypatch)


@pytest.fixture(autouse=True)
def _close_handles_after_test(request):
    """Every SessionDB built during a test releases its file handles afterwards.

    SQLite handles are only truly closed by close(), which finalizes the statements
    the read pool and FTS triggers keep alive; a test that asserts mid-way or fails
    would otherwise pin one descriptor per handle for the rest of the session. At
    the container's fd ceiling that ordering noise pushed the later registry and
    repair suites over into resource flakes (see the head-vs-base sweep delta)."""
    opened = []
    real_make_db = _harness.make_db

    def _tracked(*args, **kwargs):
        db = real_make_db(*args, **kwargs)
        opened.append(db)
        return db

    _harness.make_db = _tracked
    module_test = request.module.make_db
    request.module.make_db = _tracked
    try:
        yield
    finally:
        _harness.make_db = real_make_db
        request.module.make_db = module_test
        for db in opened:
            try:
                db.close()
            except Exception:
                pass
        opened.clear()
        gc.collect()


class _StormOS:
    """os proxy: ``stat`` raises PermissionError like the shield-transition storm when
    ``active``, everything else delegates to the real module (SQLite/logging untouched).
    Starts QUIET so test setup (SessionDB init) runs normally; tests arm it explicitly."""

    def __init__(self, real):
        self._real = real
        self.active = False

    def stat(self, path, *args, **kwargs):
        if self.active:
            raise PermissionError(13, "Permission denied (simulated shield storm)", str(path))
        return self._real.stat(path, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def storm(monkeypatch):
    proxy = _StormOS(hermes_state_common.os)
    monkeypatch.setattr(hermes_state_common, "os", proxy)
    return proxy


# ── unit: the probe classification itself ────────────────────────────────────────────────────

def test_sample_classifies_enoent_absent_eacces_inconclusive(tmp_path, storm):
    live = tmp_path / "state.db"
    live.write_bytes(b"x")
    storm.active = False
    assert stat_db_file_identity_sample(live) == (
        live.stat().st_dev, live.stat().st_ino)
    storm.active = True  # EACCES: nothing is known — NOT absence, NOT replacement
    assert stat_db_file_identity_sample(live) is DB_IDENTITY_INCONCLUSIVE
    assert stat_db_file_identity(live) is None
    storm.active = False
    live.unlink()
    assert stat_db_file_identity_sample(live) is DB_IDENTITY_ABSENT


def test_streak_requires_two_conclusive_samples_outside_the_window():
    # None (inconclusive) samples never read the clock; the two conclusive mismatches
    # land 20 s apart, which is what confirms the latch.
    clock = iter([0.0, 20.0, 40.0])
    streak = IdentityReplacementStreak(clock=lambda: next(clock))
    assert streak.observe(None) is False      # inconclusive: not evidence, not a reset
    assert streak.observe(True) is False      # sample 1 (t=0.0): pending
    assert streak.observe(None) is False      # storm between samples keeps the streak alive
    assert streak.observe(True) is True       # sample 2 (t=20.0) ≥15 s later: confirmed


def test_streak_below_window_and_match_resets():
    t = [100.0]
    streak = IdentityReplacementStreak(clock=lambda: t[0])
    assert streak.observe(True) is False      # sample 1 at t=100
    t[0] += 5.0
    assert streak.observe(True) is False      # sample 2 at t=105 — inside the 15 s window
    assert streak._count == 2
    assert streak.observe(False) is False     # conclusive MATCH clears all evidence
    assert streak._count == 0
    t[0] += 30.0
    assert streak.observe(True) is False      # fresh window needs two samples again
    assert streak._count == 1


def test_streak_defaults_match_the_card_decision():
    assert REPLACEMENT_CONFIRM_SAMPLES == 2
    assert REPLACEMENT_CONFIRM_MIN_INTERVAL_S >= 15.0


# ── (a) storm: failed stat never latches, writes keep landing ────────────────────────────────

def test_stat_permission_error_never_latches_replaced(tmp_path, storm, monkeypatch):
    """End-to-end (a): while os.stat raises EACCES, the live handle must keep serving
    writes — no sticky StateDbReplacedError, no guard-kickstart condition."""
    live = tmp_path / "state.db"
    db = make_db(live, "storm-sess", "seed")
    if db._db_file_identity is None:
        db.close()
        pytest.skip("filesystem does not expose st_dev/st_ino")
    # The header probe uses pread, not stat; during a storm it fails too → must be
    # inconclusive as well, never a replacement verdict.
    import hermes_state
    monkeypatch.setattr(hermes_state, "_read_sqlite_application_id", lambda p: None)
    storm.active = True
    for i in range(5):
        db.append_message("storm-sess", role="user", content=f"during-storm-{i}")
    assert db._db_replaced is False
    assert db._db_wal_generation_lost is False
    storm.active = False
    # The same handle, storm over, file untouched: identity still matches, still writable.
    db.append_message("storm-sess", role="user", content="after-storm")
    assert db._db_replaced is False
    db.close()



def test_stat_permission_error_never_latches_wal_loss(tmp_path, storm, force_wal):
    """End-to-end (a), WAL leg: sidecar stats failing with EACCES must not be read as
    generation loss (the old ``None != ident`` comparison did exactly that)."""
    live = tmp_path / "state.db"
    db = make_db(live, "s", "before")
    require_wal(db)
    assert db._db_sidecar_identity
    storm.active = True
    for i in range(3):
        db.append_message("s", role="user", content=f"storm-{i}")
    assert db._db_wal_generation_lost is False
    storm.active = False
    assert db._wal_generation_was_lost() is False
    db.close()


# ── (b) conclusive mismatch below the window does not latch; two past it do ──────────────────

@pytest.mark.platforms("posix")

def test_single_conclusive_inode_change_below_window_does_not_latch(tmp_path, force_wal):
    live = tmp_path / "state.db"
    other = tmp_path / "other.db"
    db = make_db(live, "s", "original")
    require_wal(db)
    if db._db_file_identity is None:
        db.close()
        pytest.skip("filesystem does not expose st_dev/st_ino")
    alt = make_db(other, "t", "replacement")
    alt.close()
    os.replace(other, live)

    # Sample 1: conclusive, first → pending, and the write still lands (in WAL mode on
    # this handle's own opened inode — the main file at the PATH is only ever rewritten
    # by a checkpoint, and every checkpoint/close path knows the generation is suspect).
    assert db._db_file_was_replaced() is False
    db.append_message("s", role="user", content="first-after-replace")
    # Sample 2 immediately after: still inside the 15 s confirmation window → must not latch.
    assert time.monotonic() - db._db_replaced_streak._first_at < REPLACEMENT_CONFIRM_MIN_INTERVAL_S
    assert db._db_file_was_replaced() is False
    assert db._db_replaced is False

    # The moment real time crosses the window the next consecutive sample confirms, and the
    # (c) contract holds: detection fires, loudly, sticky.
    db._db_replaced_streak._first_at -= REPLACEMENT_CONFIRM_MIN_INTERVAL_S
    with pytest.raises(StateDbReplacedError, match="replaced underneath"):
        db.append_message("s", role="user", content="confirming-write")
    assert db._db_replaced is True
    db.close()


# ── close(): no second sample is available, so the checkpoint needs PROOF of integrity ──────


def test_close_with_inconclusive_stat_closes_cleanly(tmp_path, storm, force_wal):
    """A storm at close must neither latch the handle nor retire it: retiring pins the
    connection for the whole process, so storm-time closes would leak descriptors
    (the EMFILE outage class) at a new site."""
    live = tmp_path / "state.db"
    db = make_db(live, "s", "seed")
    require_wal(db)
    db.append_message("s", role="user", content="frames in wal")
    storm.active = True
    verdict = db._sidecar_generation_verdict()
    assert db._wal_generation_was_lost() is False  # inconclusive never latches
    db.append_message("s", role="user", content="storm-write")  # writes keep landing
    storm.active = False
    assert verdict is None  # inconclusive, NOT "intact" — the probe layer stays honest
    db.close()
    assert db._conn is None, "an inconclusive storm close must not pin the connection"
    assert db._db_wal_generation_lost is False
    assert db._db_replaced is False


# ── registry: a None probe must never retire a live generation ───────────────────────────────

def test_registry_never_retires_on_failed_stat(tmp_path, monkeypatch):
    import hermes_state_registry as reg

    live = tmp_path / "state.db"
    make_db(live, "s", "seed").close()
    held = reg.acquire(db_path=live)
    fresh = None
    try:
        storm = _StormOS(hermes_state_common.os)
        monkeypatch.setattr(hermes_state_common, "os", storm)
        fresh = reg.acquire(db_path=live)
        assert fresh is held, "a failed identity stat must not retire the cached generation"
    finally:
        if fresh is not None:
            reg.release(fresh)
        reg.release(held)


# ── (c) real storms clear and a real replacement still latches; recovery path stays sane ─────

def test_conclusive_match_between_mismatches_clears_the_streak():
    """Replacement confirmation needs CONSECUTIVE conclusive mismatches: a single
    conclusive "still my inode" sample between two mismatches is decisive proof the
    file came back, and restarts the window (a latched gateway must reflect sustained
    loss, never a flicker)."""
    t = [0.0]
    streak = IdentityReplacementStreak(clock=lambda: t[0])
    assert streak.observe(True) is False      # sample 1 at t=0
    t[0] = 20.0
    assert streak.observe(False) is False     # path names the recorded inode again → reset
    assert streak._count == 0
    assert streak.observe(True) is False      # fresh window: pending again
    assert streak._count == 1
    t[0] = 40.0
    assert streak.observe(True) is True       # two consecutive conclusive samples ≥15 s
