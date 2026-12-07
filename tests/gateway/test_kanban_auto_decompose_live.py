"""Tests for live auto-decompose settings resolution (issue #49638).

The gateway dispatcher used to capture ``kanban.auto_decompose`` once at boot,
so a user who flipped it to ``false`` to STOP runaway auto-decompose (which had
created and launched tasks they didn't intend) found the flag had no effect
without a full gateway restart. ``_resolve_auto_decompose_settings`` is now
called every tick, reading the current config.
"""

from __future__ import annotations


from gateway.kanban_watchers_common import _resolve_auto_decompose_settings




def test_disabled_when_flag_false():
    enabled, _per_tick = _resolve_auto_decompose_settings(
        lambda: {"kanban": {"auto_decompose": False}}
    )
    assert enabled is False




def test_auto_decompose_tick_gated_cards_do_not_consume_budget(monkeypatch, tmp_path):
    """t_a1978d6c: bare-title triage cards are refused by the evidence gate
    before any aux-LLM spend, so they must neither decompose nor eat one of
    the ``auto_decompose_per_tick`` slots — a pile of gated cards may not
    starve a real, well-specified card in the same tick."""
    import contextlib
    import sys
    from types import SimpleNamespace

    import hermes_cli
    from gateway import kanban_watchers_dispatcher as kwd

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = []

    def fake_decompose(task_id, author=None, auto=False):
        calls.append((task_id, author, auto))
        if task_id.startswith("bare"):
            return SimpleNamespace(
                ok=False, gated=True, fanout=False, child_ids=None,
                reason="auto-fan-out gate: no evidence",
            )
        return SimpleNamespace(
            ok=True, gated=False, fanout=True, child_ids=["c1"], reason=None,
        )

    fake = SimpleNamespace(
        list_triage_ids=lambda: ["bare1", "bare2", "real1", "real2"],
        decompose_task=fake_decompose,
    )
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_decompose", fake)
    monkeypatch.setattr(hermes_cli, "kanban_decompose", fake, raising=False)
    monkeypatch.setattr(kwd, "_default_profile_secret_scope", contextlib.nullcontext)
    monkeypatch.setattr(
        "hermes_cli.kanban_db.pin_first_board_resolution",
        lambda: contextlib.nullcontext(),
    )

    disp = kwd._KanbanDispatcher.__new__(kwd._KanbanDispatcher)
    monkeypatch.setattr(kwd._KanbanDispatcher, "_board_slugs", lambda self: ["default"])

    successes = disp.auto_decompose_tick(2)

    # Both gated cards were consulted (cheap, no LLM) but counted for nothing;
    # the two real cards consumed the whole budget of 2.
    assert [c[0] for c in calls] == ["bare1", "bare2", "real1", "real2"]
    assert successes == 2
    # The auto path must be marked explicitly at the call boundary.
    assert all(c[1] == "auto-decomposer" and c[2] is True for c in calls)


def test_auto_decompose_tick_gated_only_never_spends(monkeypatch, tmp_path):
    """A board of nothing but bare-title cards produces zero decompositions —
    the incident fan-out pattern is impossible from the tick side."""
    import contextlib
    import sys
    from types import SimpleNamespace

    import hermes_cli
    from gateway import kanban_watchers_dispatcher as kwd

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    fake = SimpleNamespace(
        list_triage_ids=lambda: ["bare1", "bare2", "bare3"],
        decompose_task=lambda tid, author=None, auto=False: SimpleNamespace(
            ok=False, gated=True, fanout=False, child_ids=None, reason="gate",
        ),
    )
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_decompose", fake)
    monkeypatch.setattr(hermes_cli, "kanban_decompose", fake, raising=False)
    monkeypatch.setattr(kwd, "_default_profile_secret_scope", contextlib.nullcontext)
    monkeypatch.setattr(
        "hermes_cli.kanban_db.pin_first_board_resolution",
        lambda: contextlib.nullcontext(),
    )
    disp = kwd._KanbanDispatcher.__new__(kwd._KanbanDispatcher)
    monkeypatch.setattr(kwd._KanbanDispatcher, "_board_slugs", lambda self: ["default"])
    assert disp.auto_decompose_tick(5) == 0
