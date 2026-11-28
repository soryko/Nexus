"""A finished delegated session removes its own catalog rows; nothing else is ever removed."""
from contextlib import closing
import sqlite3

import pytest

from nexus_memory.domain.errors import GrantRevoked, PublicationBusy
from test_ceiling import catalog, ceiling, grant, read


def rows(cat, session):
    with closing(sqlite3.connect(cat.path)) as db:
        return {table: db.execute(f'SELECT count(*) FROM {table} WHERE session=?', (session,)).fetchone()[0]
                for table in ('sessions', 'exposure', 'publications')}


def test_a_finished_delegated_session_leaves_no_rows(tmp_path):
    cat, space = catalog(tmp_path)
    keep = grant(cat, space, 'read_only', 'keep', role='delegated')
    sub = grant(cat, space, 'read_only', 'sub', role='delegated')
    env, queue = read(cat, sub, space)
    assert queue.drain(env.publication_id) == b'recalled text'
    assert rows(cat, sub.session_id) == {'sessions': 1, 'exposure': 1, 'publications': 1}
    before = rows(cat, keep.session_id)
    assert cat.end_delegated_session(sub) is True
    assert rows(cat, sub.session_id) == {'sessions': 0, 'exposure': 0, 'publications': 0}
    assert rows(cat, keep.session_id) == before                   # another session is untouched
    with pytest.raises(GrantRevoked):
        read(cat, sub, space)                                     # the ended grant reads nothing more
    assert cat.end_delegated_session(sub) is False                # and a second end is a no-op


def test_root_and_revoked_sessions_are_never_removed(tmp_path):
    cat, space = catalog(tmp_path)
    root = grant(cat, space, 'read_only', 'root')
    assert cat.end_delegated_session(root) is False
    assert rows(cat, root.session_id)['sessions'] == 1
    sub = grant(cat, space, 'read_only', 'sub', role='delegated')
    ceiling(cat, space, 'off', 'off')                             # revoked: the grant is no longer current
    assert cat.end_delegated_session(sub) is False
    assert rows(cat, sub.session_id)['sessions'] == 1


def test_ending_before_a_read_drains_fails_closed(tmp_path):
    cat, space = catalog(tmp_path)
    sub = grant(cat, space, 'read_only', 'sub', role='delegated')
    env, queue = read(cat, sub, space)
    assert cat.end_delegated_session(sub) is True
    try:
        with pytest.raises(PublicationBusy):
            queue.drain(env.publication_id)
    finally:
        # The refused drain leaves its slot in the process-wide queue (a byte-capped budget other
        # tests reserve from). The hook never meets this: it ends its session after the drain.
        from nexus_memory.spaces.queue import _entries
        _entries.pop(env.publication_id, None)
