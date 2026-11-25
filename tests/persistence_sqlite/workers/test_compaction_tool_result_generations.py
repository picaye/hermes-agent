"""t_633880f0 (issue class #121519): in-place compaction generations that carry a large tool
result forward verbatim must not multiply ACTIVE rows for one tool_call_id, and the replay
history must send that payload exactly once.

Drive shape mirrors the flywheel evidence (session local-3bb87d4d..., cron f364b6c60618,
2026-11-24 21:23): one 23KB tool result re-carried through three successive in-place
compactions of the same session id — the exact chain that stored 2-4 physical copies.
"""
import sqlite3

from persistence.sqlite.conversation._store.messages import append_messages_batch  # noqa: F401
from tests.persistence_sqlite.workers._runtime_worker import worker  # noqa: F401, PLC0414

TC_ID = "call_repro_0001"
BIG = "X" * 23005
TAIL = 4  # the carried window that keeps the tool result inside every generation


def _seed(store):
    store.append_messages_batch("owned", [
        {"role": "user", "content": "start of conversation with some padding"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": TC_ID, "type": "function",
                         "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "content": BIG, "tool_call_id": TC_ID, "tool_name": "terminal"},
        {"role": "assistant", "content": "answer 1 with filler text"},
        {"role": "user", "content": "follow-up 2 with filler text"},
        {"role": "assistant", "content": "answer 3 with filler text"},
    ])


def _compact_once(store, persistence, gen):
    holder = persistence.holder()
    assert store.try_acquire_compression_lock("owned", f"holder{gen}")
    watermark = store.get_active_message_watermark("owned")
    active = store.get_messages_as_conversation("owned")
    tail = [dict(m) for m in active[-TAIL:]]
    compacted = [{"role": "assistant", "content": f"[COMPACT GEN {gen}]"}] + tail
    n = store.archive_and_compact("owned", compacted, watermark=watermark,
                                     lock_holder=f"holder{gen}", tail_count=TAIL)
    store.release_compression_lock("owned", f"holder{gen}")
    return n


def test_three_compaction_generations_keep_exactly_one_active_copy(worker):
    persistence, store = worker
    _seed(store)
    for gen in range(1, 4):
        _compact_once(store, persistence, gen)

    holder = persistence.holder()
    rows = holder._read_one(
        "SELECT COUNT(*) FROM messages WHERE session_id='owned' AND tool_call_id=? AND active=1",
        (TC_ID,))[0]
    assert rows == 1, f"{rows} ACTIVE rows share {TC_ID} — replay would send the payload {rows}x"

    physical = holder._read_one(
        "SELECT COUNT(*) FROM messages WHERE session_id='owned' AND tool_call_id=?", (TC_ID,))[0]
    assert physical > rows, "expected archived (active=0) originals to remain searchable"


def test_replay_history_carries_the_tool_payload_exactly_once(worker):
    persistence, store = worker
    _seed(store)
    for gen in range(1, 4):
        _compact_once(store, persistence, gen)

    history = store.get_messages_as_conversation("owned")
    hits = [m for m in history if isinstance(m, dict) and m.get("tool_call_id") == TC_ID]
    assert len(hits) == 1, f"tool result replayed {len(hits)}x from the same tool_call_id"
    assert str(hits[0].get("content")) == BIG

    payload_bytes = sum(len(str(m.get("content") or "")) for m in history)
    assert payload_bytes < 2 * len(BIG) + 10_000, (
        f"sent-context bytes {payload_bytes} show per-generation tool-result amplification")


def test_summarized_away_result_reaches_the_a0c1_terminal_state_not_an_orphan(worker):
    """Flywheel evidence call_98e79c53: physical=3, active=0, newest copy ``compacted=1``.

    That is the DOCUMENTED eviction end state — the compressor dropped the 23KB payload out of
    the carry window and folded it into the summary. ``active=0, compacted=1`` means "summarized
    away, still searchable" (archive_and_compact docstring; persistence/sqlite/authority/
    _mutation.py::_summarized_by_compaction). A genuine final-flush race would leave the newest
    copy ``active=0, compacted=0`` — a rewind flag asserting a superseding copy that was never
    inserted (the orphan #137197 guards against). This test pins the discriminator so a future
    lane cannot misread by-design eviction as a drop.
    """
    persistence, store = worker
    _seed(store)
    for gen in range(1, 3):
        _compact_once(store, persistence, gen)

    # Generation 3 evicts the payload production-style: the old 23KB result has fallen out of
    # the carry window, so the compacted set is summary-only (tail_count=0). This is the shape
    # that reproduces the live flag pattern for call_98e79c53 exactly: a0c0, a0c0, a0c1.
    holder = persistence.holder()
    assert store.try_acquire_compression_lock("owned", "holder3")
    watermark = store.get_active_message_watermark("owned")
    compacted = [{"role": "assistant", "content": "[COMPACT GEN 3 — 23KB terminal result summarized]"}]
    store.archive_and_compact("owned", compacted, watermark=watermark,
                              lock_holder="holder3", tail_count=0)
    store.release_compression_lock("owned", "holder3")

    flags = holder._read_all(
        "SELECT active, compacted FROM messages WHERE session_id='owned' AND tool_call_id=? ORDER BY id",
        (TC_ID,))
    assert len(flags) == 3, f"expected 3 physical copies across generations, got {len(flags)}"
    assert [(f["active"], f["compacted"]) for f in flags] == [(0, 0), (0, 0), (0, 1)], (
        "live flywheel pattern is a0c0, a0c0, a0c1 (carried twice, then summarized away)")
    newest = flags[-1]
    assert newest["active"] == 0, "evicted copy must leave the live replay set"
    assert newest["compacted"] == 1, (
        "eviction must archive as summarized-away (a0c1); a newest copy at active=0 compacted=0 "
        "with no active successor is the flush-race orphan this card was filed to catch")
    assert not any(f["active"] for f in flags), "no active copy may remain after eviction"

    # The session continued: the eviction generation committed its replacement set.
    history = store.get_messages_as_conversation("owned")
    assert history, "live session ended with zero active rows — real drop"
    assert any("COMPACT GEN 3" in str(m.get("content") or "") for m in history if isinstance(m, dict)), (
        "the evicting generation must have left its summary row active — otherwise the payload "
        "vanished without replacement, the class-(b) race signature")

    # Summarized-away history stays searchable (non-destructive design).
    all_rows = store.get_messages_as_conversation("owned", include_inactive=True)
    assert any(isinstance(m, dict) and m.get("tool_call_id") == TC_ID and str(m.get("content")) == BIG
               for m in all_rows), "a0c1 originals must remain retrievable for search/rewind"
