"""Tests for the decomposer module + `hermes kanban decompose` CLI surface.

The auxiliary LLM client is mocked — no network calls. Tests exercise the
prompt plumbing, response parsing, DB writes (via the real DB helper),
and the assignee-fallback logic.
"""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    # decompose_task now routes through call_llm (see #35566) — mock it at
    # the source module so task config, extra_body, and retries stay out of
    # unit-test scope.
    return patch(
        "agent.auxiliary_client.call_llm",
        return_value=_fake_aux_response(content),
    )


def _patch_extra_body():
    # No-op shim retained for call-site compatibility: extra_body plumbing
    # now lives inside call_llm, which _patch_aux_client already mocks.
    return patch("agent.auxiliary_client.get_auxiliary_extra_body", return_value={})


def _patch_list_profiles(names: list[str]):
    """Pretend the named profiles exist. The decomposer uses
    profiles_mod.list_profiles() to build the roster + valid-set, and
    profiles_mod.profile_exists() to resolve orchestrator/default."""
    from types import SimpleNamespace
    fake_profiles = [
        SimpleNamespace(
            name=n, is_default=(i == 0), description=f"desc for {n}",
            description_auto=False, model="m", provider="p", skill_count=1,
        )
        for i, n in enumerate(names)
    ]
    return [
        patch("hermes_cli.profiles.list_profiles", return_value=fake_profiles),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x in names),
        patch("hermes_cli.profiles.get_active_profile_name", return_value=names[0] if names else "default"),
    ]


def test_decompose_with_fanout_creates_children(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship a feature", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "researcher", "parents": []},
            {"title": "build", "body": "code it", "assignee": "engineer", "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "researcher", "engineer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body():
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert outcome.fanout is True
    assert outcome.child_ids and len(outcome.child_ids) == 2

    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert root.status == "todo"
    assert c0.status == "ready"
    assert c1.status == "todo"
    assert c0.assignee == "researcher"
    assert c1.assignee == "engineer"


def test_decompose_fanout_children_inherit_root_assignee_when_unrouted(kanban_home):
    """Unrouted children fall back to the ROOT task's assignee, not
    the decomposer's active profile (#114294). The active profile here is ``private``
    (an incognito profile with no credentials), so the old fallback spawned
    workers that deadlocked on capability blockers."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="zdr", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    # get_active_profile_name() is mocked to names[0] = "private" — the
    # global default chain would resolve there without kanban.default_assignee.
    patches = _patch_list_profiles(["private", "zdr"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "zdr"
    assert c1.assignee == "zdr"
    # Same class for the root: no ``orchestrator_profile`` must not hand the
    # orchestration card to the dispatcher's own (here: incognito) profile.
    assert root.assignee == "zdr"


def test_decompose_explicit_default_assignee_wins_over_root_assignee(kanban_home):
    """An explicitly configured ``kanban.default_assignee`` stays
    authoritative for unroutable children; the root task's assignee only
    fills in when no explicit default is set (explicit config → card
    assignee → active profile)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="engineer", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["engineer", "docs", "private"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "docs"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "docs"
    assert c1.assignee == "docs"


def test_decompose_fanout_false_invalid_llm_assignee_uses_default(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="route me safely", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Tightened title",
        "body": "Route to fallback.",
        "assignee": "made_up",
    })

    patches = _patch_list_profiles(["orchestrator", "fallback"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), _patch_extra_body(), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "fallback"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.assignee == "fallback"


def test_load_routing_falls_back_to_defaults_when_config_unreadable(kanban_home, monkeypatch):
    """decompose_task promises ok=False on expected failures; a config read that raises (missing
    profile home, HomeInitializationError) must not escape _load_routing as an exception."""
    from hermes_cli import config as config_mod

    def _boom():
        raise FileNotFoundError("profile home is gone")

    monkeypatch.setattr(config_mod, "load_config_readonly", _boom)
    routing = decomp._load_routing()
    assert routing.default_assignee == "default" and routing.auto_promote is True


def test_decompose_returns_false_when_task_not_triage(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x")  # ready, not triage

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()
    assert outcome.ok is False




# --- Auto-fan-out evidence gate (t_a1978d6c) --------------------------------
# Incident replay: t_c3be5018 ("auth-trapped lane", body NULL) was escalated
# to triage by block_loop_detected; the auto-decomposer invented a 5-card
# web-auth SDLC project from the two-word title and burned four profiles on a
# false premise. The gate must stop that class of confabulation.

_INCIDENT_FANOUT_PAYLOAD = jsonlib.dumps({
    "fanout": True,
    "rationale": "auth project",
    "tasks": [
        {"title": "Investigate auth-trapped lane incident",
         "body": "Reproduce the auth trap on the lane.",
         "assignee": "pm", "parents": []},
        {"title": "Diagnose current auth lane behavior",
         "body": "Root-cause the redirect/auth failure.",
         "assignee": "dev", "parents": [0]},
        {"title": "Implement the fix",
         "body": "Fix the auth handling.",
         "assignee": "dev", "parents": [1]},
        {"title": "Verify fix and add regression test",
         "body": "Confirm the auth trap no longer occurs.",
         "assignee": "qa", "parents": [2]},
        {"title": "Security review auth lane changes",
         "body": "Ensure the fix does not weaken auth.",
         "assignee": "security", "parents": [2]},
    ],
})

_INCIDENT_PROFILES = ["orchestrator", "pm", "dev", "qa", "security"]


def _auto_decompose(tid: str, payload: str):
    """Run the unattended dispatcher path against a mocked aux LLM that
    replays ``payload``; returns (outcome, aux_mock)."""
    patches = _patch_list_profiles(_INCIDENT_PROFILES)
    for p in patches:
        p.start()
    try:
        with patch("agent.auxiliary_client.call_llm",
                   return_value=_fake_aux_response(payload)) as aux:
            outcome = decomp.decompose_task(
                tid, author="auto-decomposer", auto=True,
            )
    finally:
        for p in patches:
            p.stop()
    return outcome, aux


def test_auto_fanout_gate_blocks_bare_title_incident_replay(kanban_home):
    """The exact incident body (title-only, NULL body) must fan out to 0
    children and spend no aux call."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="auth-trapped lane", triage=True)

    outcome, aux = _auto_decompose(tid, _INCIDENT_FANOUT_PAYLOAD)

    assert outcome.gated is True
    assert outcome.ok is False
    assert outcome.fanout is False
    assert not outcome.child_ids
    assert "auto-fan-out gate" in outcome.reason
    # Gating happens BEFORE the LLM call — the worst-case 5-card reply the
    # real model produced never even gets requested.
    assert aux.call_count == 0
    # Card is left untouched in triage for the human/specifier lane.
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task.status == "triage"
        assert task.body is None
        children = kb.list_tasks(conn, limit=100)
        assert [c.id for c in children if c.id != tid] == []


def test_auto_fanout_allows_explicit_marker(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="auth-trapped lane",
            body="Reframe notes here.\ndecompose: yes\n", triage=True,
        )
    outcome, aux = _auto_decompose(tid, _INCIDENT_FANOUT_PAYLOAD)
    assert outcome.ok and outcome.fanout
    assert len(outcome.child_ids) == 5
    assert aux.call_count == 1


def test_auto_fanout_allows_numbered_step_list(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="release pipeline",
            body="Steps:\n1. bump version\n2. tag\n3. publish\n", triage=True,
        )
    outcome, _ = _auto_decompose(tid, _INCIDENT_FANOUT_PAYLOAD)
    assert outcome.ok and outcome.fanout
    assert len(outcome.child_ids) == 5


def test_auto_fanout_allows_workflow_template(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="templated idea", triage=True)
        conn.execute(
            "UPDATE tasks SET workflow_template_id = 'wf-auth' WHERE id = ?",
            (tid,),
        )
        conn.commit()
    outcome, _ = _auto_decompose(tid, _INCIDENT_FANOUT_PAYLOAD)
    assert outcome.ok and outcome.fanout


def test_manual_decompose_is_never_gated(kanban_home):
    """``hermes kanban decompose`` carries explicit human intent — a bare
    body must not block it (only the auto path gates)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="auth-trapped lane", triage=True)
    patches = _patch_list_profiles(_INCIDENT_PROFILES)
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(_INCIDENT_FANOUT_PAYLOAD):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()
    assert outcome.ok and outcome.fanout and not outcome.gated
    assert len(outcome.child_ids) == 5


@pytest.mark.parametrize("body, expected", [
    (None, False),
    ("", False),
    ("There is an auth bug in the lane, fix it please.", False),
    ("decompose: yes", True),
    ("  Decompose:  YES  \n", True),
    ("prose\ndecompose: yes\nmore prose", True),
    ("decompose: yes, please and thanks", False),  # marker must be its own line
    ("1. fix\n2. verify", True),
    ("Step 1: fix\nStep 2: verify", True),
    ("1) fix\n2) verify", True),
    ("1. only one step and no more", False),  # a lone item is not a list
    ("1 thing\n2 do things", False),  # numbers without delimiter
])
def test_fanout_evidence_body_rules(body, expected):
    task = SimpleNamespace(workflow_template_id=None, body=body)
    allowed, _why = decomp.fanout_evidence(task)
    assert allowed is expected
