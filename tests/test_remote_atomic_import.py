import json
import sqlite3

import pytest

libsql = pytest.importorskip('libsql')
from src.atomic_state_prototype import _SCHEMA_DDL
from src.database_state import StateBusy, StateConflict, StateOutcomeUnknown
from src.remote_atomic_import import import_frozen_history, inspect_frozen_import
from src.turso_atomic_lab import TursoLabState


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / 'target.db'
    db = sqlite3.connect(path, isolation_level=None)
    for statement in _SCHEMA_DDL:
        db.execute(statement)
    db.close()
    source = tmp_path / 'history.json'
    history = {'version': 2, 'companies': {},
               'alerted_urls': {'https://example.test/old': {'job_id': 'old'}},
               'delivery_attempts': {'https://example.test/pending': {
                   'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}},
               'provider_requests_pending': {'example.test': True}}
    source.write_text(json.dumps(history))
    db = libsql.connect(str(path), isolation_level=None)
    yield path, source, history, db
    db.close()


def test_import_preserves_history_and_holds_exclusive_writer(setup):
    path, source, history, db = setup
    store = TursoLabState(db)
    assert import_frozen_history(store, source, writers_stopped=True) == 0
    observer_db = libsql.connect(str(path), isolation_level=None)
    observer = TursoLabState(observer_db)
    assert observer.load() == (history, 0)
    assert observer.identity('https://example.test/old') == history['alerted_urls']['https://example.test/old']
    with pytest.raises(StateBusy): observer.acquire()
    store.release()
    observer.acquire(); observer.release(); observer_db.close()


def test_import_rejects_unstopped_writers_and_nonempty_destination(setup):
    _, source, _, db = setup
    store = TursoLabState(db)
    with pytest.raises(StateConflict): import_frozen_history(store, source)
    assert db.execute('SELECT * FROM atomic_state').fetchall() == []
    import_frozen_history(store, source, writers_stopped=True)
    with pytest.raises(StateConflict): import_frozen_history(TursoLabState(db), source, writers_stopped=True)


def test_import_source_change_keeps_destination_locked(setup, monkeypatch):
    _, source, history, db = setup
    store = TursoLabState(db)
    read = store._read
    def change_after_insert():
        result = read()
        source.write_text(json.dumps(dict(history, alerted_urls={})))
        return result
    monkeypatch.setattr(store, '_read', change_after_insert)
    with pytest.raises(StateOutcomeUnknown): import_frozen_history(store, source, writers_stopped=True)
    assert db.execute('SELECT owner FROM atomic_state').fetchone()[0] is not None
    assert store.unknown


def test_import_refuses_extra_trigger_on_destination(setup):
    _, source, _, db = setup
    db.execute('CREATE TRIGGER surprise AFTER INSERT ON atomic_state BEGIN DELETE FROM atomic_identity; END')
    with pytest.raises(StateConflict):
        import_frozen_history(TursoLabState(db), source, writers_stopped=True)
    assert db.execute('SELECT * FROM atomic_state').fetchall() == []


def test_import_lost_reply_keeps_written_history_and_lock(setup):
    path, source, history, db = setup
    store = TursoLabState(db)
    class LoseReply:
        isolation_level = None
        in_transaction = False
        def execute(self, sql, params=()):
            cursor = db.execute(sql, params)
            if sql.startswith('INSERT INTO atomic_state'):
                cursor.fetchall()
                raise OSError('simulated lost response')
            return cursor
    store.db = LoseReply()
    with pytest.raises(StateOutcomeUnknown):
        import_frozen_history(store, source, writers_stopped=True)
    assert store.unknown
    observer_db = libsql.connect(str(path), isolation_level=None)
    observer = TursoLabState(observer_db)
    assert observer.load() == (history, 0)
    with pytest.raises(StateBusy): observer.acquire()
    checkpoint = inspect_frozen_import(observer, source, writers_stopped=True)
    observer.recover_lock(**checkpoint, writers_stopped=True)
    observer.acquire()
    assert observer.load() == (history, 0)
    observer.release()
    observer_db.close()


def test_import_replaced_empty_reply_requires_fresh_reconciliation(setup, monkeypatch):
    path, source, history, db = setup
    store = TursoLabState(db)
    change = store._change
    def replace_reply(sql, params):
        assert change(sql, params) == [(1,)]
        return []
    monkeypatch.setattr(store, '_change', replace_reply)
    with pytest.raises(StateOutcomeUnknown):
        import_frozen_history(store, source, writers_stopped=True)
    assert store.unknown
    with pytest.raises(StateOutcomeUnknown): store.load()
    other_db = libsql.connect(str(path), isolation_level=None)
    other = TursoLabState(other_db)
    assert other.load() == (history, 0)
    with pytest.raises(StateBusy): other.acquire()
    checkpoint = inspect_frozen_import(other, source, writers_stopped=True)
    other.recover_lock(**checkpoint, writers_stopped=True)
    other.acquire(); other.release(); other_db.close()


def test_reconciliation_refuses_changed_source_and_never_unlocks(setup):
    path, source, history, db = setup
    writer = TursoLabState(db)
    import_frozen_history(writer, source, writers_stopped=True)
    source.write_text(json.dumps(dict(history, alerted_urls={})))
    other_db = libsql.connect(str(path), isolation_level=None)
    observer = TursoLabState(other_db)
    with pytest.raises(StateConflict):
        inspect_frozen_import(observer, source, writers_stopped=True)
    with pytest.raises(StateBusy): observer.acquire()
    writer.release(); other_db.close()


def test_concurrent_import_does_not_overwrite_existing_history(setup, monkeypatch):
    path, source, history, db = setup
    first = TursoLabState(db)
    other_db = libsql.connect(str(path), isolation_level=None)
    other = TursoLabState(other_db)
    change = first._change
    def raced_change(sql, parameters):
        assert import_frozen_history(other, source, writers_stopped=True) == 0
        return change(sql, parameters)
    monkeypatch.setattr(first, '_change', raced_change)
    with pytest.raises(StateOutcomeUnknown):
        import_frozen_history(first, source, writers_stopped=True)
    assert first.token is None and first.unknown
    assert other.load() == (history, 0)
    other.release(); other_db.close()
