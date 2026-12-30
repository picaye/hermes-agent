"""Two cards never work in one directory at the same time, and nothing else waits (#128259, #103303)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_graph import decompose_triage_task


@pytest.fixture
def conn(tmp_path, monkeypatch, all_assignees_spawnable):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    kb.init_db()
    with kbc.connect() as c:
        yield c


@pytest.fixture
def workers():
    """``spawn_fn`` starting one real idle process per card, keyed by task id."""
    procs: dict[str, subprocess.Popen] = {}

    def spawn(task, workspace, board=None):
        procs[task.id] = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        return procs[task.id].pid

    spawn.procs = procs
    yield spawn
    for proc in procs.values():
        proc.kill()
        proc.wait()


def _spawned(conn, workers) -> list[str]:
    return [tid for tid, *_ in kbd.dispatch_once(conn, spawn_fn=workers).spawned]


def _card(conn, path) -> str:
    return kb.create_task(conn, title="card", assignee="coder", workspace_kind="dir", workspace_path=str(path))


def test_cards_sharing_a_directory_take_turns_and_a_crash_frees_it(conn, workers, tmp_path):
    first, second, elsewhere = _card(conn, tmp_path / "ws"), _card(conn, f"{tmp_path}/ws/"), _card(conn, tmp_path / "b")
    assert _spawned(conn, workers) == [first, elsewhere]
    held = kbd.dispatch_once(conn, spawn_fn=workers)
    assert (held.spawned, held.respawn_guarded) == ([], [(second, "workspace_busy")])
    assert kb.get_task(conn, second).status == "ready"
    refusals = [e.payload for e in kb.list_events(conn, second) if e.kind == "claim_rejected"]
    assert refusals == [{"reason": "workspace_busy", "holder": first}]  # once, not once per tick

    # The crashed card may win the retry, but the directory never stays held by a dead worker.
    workers.procs[first].kill()
    workers.procs[first].wait()
    after_crash = _spawned(conn, workers)
    assert len(after_crash) == 1 and after_crash[0] in (first, second)


def test_decomposed_scratch_children_get_their_own_directories(conn, workers):
    root = kb.create_task(conn, title="idea", triage=True)
    conn.execute("UPDATE tasks SET workspace_path = '/x/workspaces/root' WHERE id = ?", (root,))
    children = decompose_triage_task(
        conn, root, root_assignee="lead", author="d",
        children=[{"title": "A", "assignee": "coder"}, {"title": "B", "assignee": "coder"}])
    assert sorted(_spawned(conn, workers)) == sorted(children)
    assert len({kb.get_task(conn, cid).workspace_path for cid in children}) == 2


def test_a_waiting_review_gets_the_directory_before_more_ready_cards(conn, workers, tmp_path):
    review = _card(conn, tmp_path / "ws")
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (review,))
    _card(conn, tmp_path / "ws")
    assert _spawned(conn, workers) == [review]


def test_an_unusable_path_fails_its_own_card_only(conn, workers, tmp_path):
    bad, good = _card(conn, "~no-such-user-here/x"), _card(conn, tmp_path / "ok")
    assert _spawned(conn, workers) == [good]
    assert kb.get_task(conn, bad).status != "running"


def test_worktree_cards_share_a_repo_but_not_one_checkout_outside_it(conn, workers, tmp_path):
    repo, outside = tmp_path / "repo", tmp_path / "feature"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True, stdin=subprocess.DEVNULL)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True, stdin=subprocess.DEVNULL)
    subprocess.run([*git, "worktree", "add", "-q", str(outside)], check=True, stdin=subprocess.DEVNULL)

    def worktree(path):
        return kb.create_task(conn, title="w", assignee="coder", workspace_kind="worktree", workspace_path=str(path))

    in_repo = [worktree(repo), worktree(repo)]
    shared = [worktree(outside), worktree(outside)]
    assert _spawned(conn, workers) == [*in_repo, shared[0]]
