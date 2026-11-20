"""A local "Bot Chat" whose lane an older build's ``/new`` left behind on a successor used to
refuse every delivery forever (``admission_conflict``) — cto and dawn went blind this way.

The reset stamped the Bot Chat's row ended, opened a successor on the same route with its own
history, and left the canonical title and the binding receipt on the stamped row. Every cron
``deliver: bot-chat`` — self-targeted or not — then walked into ``restore_local_session``'s
route-conflict branch: the successor was no empty replacement (#140642 heals only those) and no
stray, so the refusal surfaced as ``admission_conflict`` with nothing written, on every beat,
surviving restarts, until a door judges the lane the way the boot release judges a handed-off
chat (#143286): move the dead chat aside and mint the profile a fresh Bot Chat.
"""
from pathlib import Path

import pytest

from persistence.core.errors import AuthorityRefusal

from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway import test_peer_dm_bot_chat_headless as _headless_gateway

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes

headless = _headless_gateway.headless
_local_owner = _headless_gateway._local_owner


async def _deliver(authority, key):
    from gateway.session_authorities import served_profile_name
    from gateway.session_bot import deliver
    from persistence_assembly import store_location
    from tools.bot_live_delivery import _bot_chat_tip
    home = Path(store_location(authority.persistence.scope)).parent.resolve()
    # The cron producer's door: ``bot_relay.deliver`` on a local interactive connection, pinned
    # to the Bot Chat it discovered first (``find_canonical_live_owner``).
    pinned = _bot_chat_tip(home)
    return await deliver(_local_owner(authority), dict(
        id=key * 32, profile=served_profile_name(home), message='cron beat',
        **({'session_id': pinned} if pinned else {})))


async def _wedge_chat(headless, tmp_path):
    """A real bound local chat titled 'Bot Chat', stamped ``session_reset``, with a successor
    conversation holding its lane — exactly the state cto/dawn's stores carry."""
    from gateway.session_local import create_local_session
    authority, db = headless.authority, headless.authority.persistence
    ref = create_local_session(authority, _local_owner(authority).actor, dict(
        source='cli', cwd=str(tmp_path), model='m', toolsets=[], request_id='pre-wedge'))
    db.sessions.set_title(ref.session_id, 'Bot Chat')
    live = authority.sessions[ref.session_id]
    route = live.route
    db.sessions.end(ref.session_id, 'session_reset')
    successor = '20261109_105515_006cf2de'
    seed_session(db, successor, 'cli', session_key=route, chat_id=successor,
                 chat_type='dm', user_id='uid:1000')
    seed_messages(db, successor, {'role': 'user', 'content': 'the reset opened this'})
    del authority.sessions[ref.session_id]  # the restart that dropped the live conversation
    store = authority.runner.session_store
    with store._lock:
        store._entries[route].session_id = successor
    return ref.session_id, successor, route


@pytest.mark.asyncio
async def test_the_beat_lands_and_the_dead_chat_is_moved_aside(headless, tmp_path):
    from tests.waiting import async_wait_until
    authority, db = headless.authority, headless.authority.persistence
    old, successor, route = await _wedge_chat(headless, tmp_path)
    print("MARKS:", authority.persistence.bindings.binding_marks(old))
    print("ENTRY:", authority.runner.session_store.lookup_by_session_key(route))
    first = await _deliver(headless.authority, 'a1')  # before the fix: raises admission_conflict
    new = first['session_id']
    print("NEW ROW:", {k: getattr(new_row, k, None) for k in ('session_id', 'chat_id', 'source', 'ended_at', 'end_reason')}
          if (new_row := authority.persistence.sessions.get(new)) is not None else None)
    assert new not in (old, successor), first
    assert db.sessions.get_by_title('Bot Chat').session_id == new
    moved = db.sessions.get(old)
    assert moved.title == f'Bot Chat (cli {old})', 'the dead chat keeps its history under a visible name'
    kept = db.sessions.get(successor)
    assert kept.title is None and kept.session_key == route, 'the lane holder is nobody to rename'
    # Every later beat finds the minted chat: no further move, no second Bot Chat.
    second = await _deliver(headless.authority, 'b2')
    assert second['session_id'] == new
    await async_wait_until(lambda: len(headless.executed) == 2, timeout=10, interval=.05)
    assert [sid for sid, _, _ in headless.executed] == [new, new]


@pytest.mark.asyncio
async def test_a_stamped_chat_whose_lane_still_names_its_lineage_is_never_moved(headless, tmp_path):
    # #140642's stamped local route is still the chat's own: the first admitted turn reopens it.
    from tests.waiting import async_wait_until
    authority, db = headless.authority, headless.authority.persistence
    old, _successor, route = await _wedge_chat(headless, tmp_path)
    with authority.runner.session_store._lock:
        authority.runner.session_store._entries[route].session_id = old  # no lane change
    first = await _deliver(headless.authority, 'c3')
    assert first['session_id'] == old
    assert db.sessions.get(old).title == 'Bot Chat'
    await async_wait_until(lambda: len(headless.executed) == 1, timeout=10, interval=.05)
