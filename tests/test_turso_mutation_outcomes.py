import sqlite3

import pytest

libsql = pytest.importorskip('libsql')
from src.atomic_state_prototype import AtomicState
from src.database_state import StateBusy, StateOutcomeUnknown
from src.turso_atomic_lab import TursoLabState


@pytest.mark.parametrize('stage', ['acquire', 'save', 'safety', 'release', 'recover'])
@pytest.mark.parametrize('reply', [[], [('unexpected',)]])
def test_replaced_reply_after_mutation_poisoned(tmp_path, monkeypatch, stage, reply):
    class Replaced(sqlite3.Connection):
        replace = False
        def execute(self, sql, params=()):
            cursor = super().execute(sql, params)
            if self.replace and sql.startswith('UPDATE atomic_state'):
                cursor.fetchall()
                class Empty:
                    def fetchall(self): return reply
                return Empty()
            return cursor
    path = tmp_path / 'state.db'
    db = sqlite3.connect(path, isolation_level=None, factory=Replaced)
    original = {'version': 2, 'companies': {}, 'alerted_urls': {}}
    AtomicState.initialize(db, original)
    monkeypatch.setattr(libsql, 'Connection', sqlite3.Connection)
    writer = TursoLabState(db)
    if stage != 'acquire': writer.acquire()
    if stage == 'recover':
        writer = TursoLabState(db)
        checkpoint = writer.recovery_checkpoint()
    state, revision = writer.load()
    state['provider_requests_pending'] = {'example.test': True}
    db.replace = True
    with pytest.raises(StateOutcomeUnknown):
        if stage == 'acquire': writer.acquire()
        elif stage == 'save': writer.save(state, revision)
        elif stage == 'safety': writer.save_safety(state, revision)
        elif stage == 'release': writer.release()
        else: writer.recover_lock(**checkpoint, writers_stopped=True)
    assert writer.unknown
    with pytest.raises(StateOutcomeUnknown): writer.load()
    db.replace = False
    observer = sqlite3.connect(path, isolation_level=None)
    owner, stored_revision = observer.execute('SELECT owner,revision FROM atomic_state').fetchone()
    assert stored_revision == (1 if stage in ('save', 'safety') else 0)
    assert (owner is None) == (stage in ('release', 'recover'))
    observer.close(); db.close()


def test_existing_remote_writer_is_busy_without_a_mutation(tmp_path, monkeypatch):
    path = tmp_path / 'state.db'; db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize(db, {'version': 2, 'companies': {}})
    monkeypatch.setattr(libsql, 'Connection', sqlite3.Connection)
    first = TursoLabState(db); first.acquire()
    other_db = sqlite3.connect(path, isolation_level=None); other = TursoLabState(other_db)
    statements = []; other_db.set_trace_callback(statements.append)
    with pytest.raises(StateBusy): other.acquire()
    assert not other.unknown
    assert not any(statement.startswith('UPDATE atomic_state') for statement in statements)
    other_db.close(); first.release(); db.close()
