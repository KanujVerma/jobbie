"""Durability and bounded writes for individual job-history changes."""
import json
import sqlite3

import pytest

from src.atomic_state_prototype import AtomicState


def test_one_history_change_keeps_snapshot_and_other_rows_unchanged(tmp_path):
    db = sqlite3.connect(tmp_path / 'ledger.db', isolation_level=None)
    state = {'version': 2, 'companies': {'Acme': {'seen_jobs': {
        str(i): {'alerted': False, 'first_seen': '2026-01-01T00:00:00+00:00'} for i in range(1000)}}},
        'alerted_urls': {'https://example.test/old': {'job_id': 'old'}},
        'delivery_attempts': {'https://example.test/uncertain': {
            'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}}}
    AtomicState.initialize(db, state)
    store = AtomicState(db); store.acquire()
    loaded, rev = store.load()
    before = db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone()
    loaded['companies']['Acme']['seen_jobs']['5']['alerted'] = True
    store.save(loaded, rev)
    assert db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone() == before
    assert store.load() == (loaded, rev + 1)
    assert db.execute('SELECT COUNT(*) FROM atomic_history').fetchone() == (1000,)
    store.release(); db.close()


V1_DDL = ('CREATE TABLE atomic_state (id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT, revision INTEGER NOT '
 'NULL, snapshot TEXT NOT NULL, snapshot_digest TEXT NOT NULL, safety TEXT NOT NULL, safety_digest '
 'TEXT NOT NULL, identity_delta TEXT NOT NULL, identity_digest TEXT NOT NULL, delivery_digest TEXT '
 'NOT NULL, delivery_delta TEXT NOT NULL)',
 'CREATE TABLE atomic_identity (url TEXT PRIMARY KEY, value TEXT NOT NULL)',
 'CREATE TRIGGER atomic_identity_insert AFTER INSERT ON atomic_state BEGIN\n'
 '        INSERT INTO atomic_identity(url,value) SELECT key,value FROM '
 'json_each(NEW.identity_delta);\n'
 '    END',
 'CREATE TRIGGER atomic_identity_update AFTER UPDATE OF identity_delta ON atomic_state BEGIN\n'
 '        DELETE FROM atomic_identity WHERE url IN (SELECT key FROM json_each(NEW.identity_delta) '
 "WHERE type='null');\n"
 '        INSERT INTO atomic_identity(url,value) SELECT key,value FROM '
 "json_each(NEW.identity_delta) WHERE type!='null'\n"
 '        ON CONFLICT(url) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;\n'
 '    END',
 'CREATE TABLE atomic_delivery (url TEXT PRIMARY KEY, value TEXT NOT NULL)',
 'CREATE TRIGGER atomic_delivery_insert AFTER INSERT ON atomic_state BEGIN\n'
 '        INSERT INTO atomic_delivery(url,value) SELECT key,value FROM '
 'json_each(NEW.delivery_delta);\n'
 '    END',
 'CREATE TRIGGER atomic_delivery_update AFTER UPDATE OF delivery_delta ON atomic_state BEGIN\n'
 '        DELETE FROM atomic_delivery WHERE url IN (SELECT key FROM json_each(NEW.delivery_delta) '
 "WHERE type='null');\n"
 '        INSERT INTO atomic_delivery(url,value) SELECT key,value FROM '
 "json_each(NEW.delivery_delta) WHERE type!='null'\n"
 '        ON CONFLICT(url) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;\n'
 '    END')

def make_v1(db, state):
    from src.atomic_state_prototype import _digest
    from src.turso_migration import _wire
    snapshot = dict(state, alerted_urls={}, delivery_attempts={})
    snapshot = {k: v for k, v in snapshot.items() if k != 'provider_requests_pending'}
    safety = {'provider_requests_pending': state['provider_requests_pending']}
    identity = _wire(state['alerted_urls']); delivery = _wire(state['delivery_attempts'])
    for statement in V1_DDL: db.execute(statement)
    db.execute('INSERT INTO atomic_state VALUES (1,NULL,7,?,?,?,?,?,?,?,?)',
               (_wire(snapshot), _digest(_wire(snapshot)), _wire(safety), _digest(_wire(safety)),
                identity, _digest(identity), _digest(delivery), delivery))


def test_v1_migration_preserves_all_state_and_revision(tmp_path):
    from src.incremental_history_migration import migrate_local_v1
    db = sqlite3.connect(tmp_path / 'old.db', isolation_level=None)
    state = {'version': 2, 'companies': {'A': {'seen_jobs': {'id': {'alerted': True}}}},
             'alerted_urls': {'https://example.test/x': {'job_id': 'id'}},
             'delivery_attempts': {'https://example.test/y': {'status': 'uncertain',
                 'created_at': '2026-01-01T00:00:00+00:00'}},
             'provider_requests_pending': {'example.test': True}}
    make_v1(db, state)
    migrate_local_v1(db, writers_stopped=True)
    store = AtomicState(db); assert store.load() == (state, 7)
    store.acquire(); state['companies']['A']['seen_jobs']['id']['alerted'] = False
    assert store.save(state, 7) == 8
    assert store.load() == (state, 8)
    store.release(); db.close()


def sample_state():
    return {'version': 2, 'companies': {'A': {'seen_jobs': {'x': {'alerted': True}}}},
            'alerted_urls': {'https://example.test/x': {'job_id': 'x'}},
            'delivery_attempts': {'https://example.test/y': {'status': 'uncertain',
                'created_at': '2026-01-01T00:00:00+00:00'}},
            'provider_requests_pending': {'example.test': True},
            'freshness_evidence': {'sources': {'A': {'urls': ['https://example.test/x']}},
                                   'jobs': {'https://example.test/x': {'known_stale': False}}}}


def test_interrupted_local_migration_rolls_back_original_ledger(tmp_path):
    from src.incremental_history_migration import migrate_local_v1
    class Interrupt(sqlite3.Connection):
        fail = False
        def execute(self, sql, parameters=()):
            if self.fail and sql.startswith('INSERT INTO atomic_state'):
                raise OSError('injected interruption')
            return super().execute(sql, parameters)
    db = sqlite3.connect(tmp_path / 'old.db', isolation_level=None, factory=Interrupt)
    make_v1(db, sample_state())
    before = list(db.iterdump()); db.fail = True
    with pytest.raises(OSError, match='injected interruption'):
        migrate_local_v1(db, writers_stopped=True)
    db.fail = False
    assert list(db.iterdump()) == before
    migrate_local_v1(db, writers_stopped=True)
    assert AtomicState(db).load() == (sample_state(), 7)
    db.close()


def test_unknown_migration_commit_closes_connection_and_can_be_inspected(tmp_path):
    from src.incremental_history_migration import migrate_local_v1
    from src.database_state import StateOutcomeUnknown
    class LostCommit(sqlite3.Connection):
        def commit(self):
            super().commit()
            raise OSError('reply lost')
    path = tmp_path / 'old.db'
    db = sqlite3.connect(path, isolation_level=None, factory=LostCommit)
    make_v1(db, sample_state())
    with pytest.raises(StateOutcomeUnknown): migrate_local_v1(db, writers_stopped=True)
    with pytest.raises(sqlite3.ProgrammingError): db.execute('SELECT 1')
    check = sqlite3.connect(path, isolation_level=None)
    assert AtomicState(check).load() == (sample_state(), 7)
    check.close()


def test_history_insert_delete_and_corruption_fail_closed(tmp_path):
    from src.database_state import StateConflict
    db = sqlite3.connect(tmp_path / 'ledger.db', isolation_level=None)
    AtomicState.initialize(db, sample_state()); store = AtomicState(db); store.acquire()
    state, rev = store.load(); del state['companies']['A']['seen_jobs']['x']
    state['companies']['A']['seen_jobs']['weird "λ'] = {'alerted': False, 'n': True}
    state['alerted_urls']['https://example.test/new'] = {'job_id': 'new'}
    state['delivery_attempts']['https://example.test/new'] = {'status': 'uncertain',
        'created_at': '2026-01-02T00:00:00+00:00'}
    assert store.save(state, rev) == rev + 1
    assert store.load() == (state, rev + 1)
    db.execute('DELETE FROM atomic_history')
    with pytest.raises(StateConflict): store.load()
    with pytest.raises(StateConflict): store.save(state, rev + 1)
    with pytest.raises(StateConflict): store.recovery_checkpoint()
    db.close()


def test_freshness_job_change_does_not_rewrite_large_history_snapshot(tmp_path):
    db = sqlite3.connect(tmp_path / 'ledger.db', isolation_level=None)
    state = sample_state()
    state['freshness_evidence'] = {'sources': {}, 'jobs': {
        f'https://example.test/{i}': {'known_stale': False} for i in range(1000)}}
    AtomicState.initialize(db, state); store = AtomicState(db); store.acquire()
    loaded, rev = store.load(); before = db.execute('SELECT snapshot FROM atomic_state').fetchone()
    loaded['freshness_evidence']['jobs']['https://example.test/5']['known_stale'] = True
    store.save(loaded, rev)
    assert db.execute('SELECT snapshot FROM atomic_state').fetchone() == before
    assert store.load() == (loaded, rev + 1)
    store.release(); db.close()


def test_pinned_driver_lost_history_write_is_recovered_without_unlocking(tmp_path, monkeypatch):
    libsql = pytest.importorskip('libsql')
    from src.database_state import StateBusy, StateOutcomeUnknown
    from src.turso_atomic_lab import TursoLabState
    path = tmp_path / 'ledger.db'; sqlite = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize(sqlite, sample_state()); sqlite.close()
    native = libsql.connect(str(path), isolation_level=None); native_type = libsql.Connection
    class LostReply:
        isolation_level = None
        in_transaction = False
        lose = False
        def execute(self, sql, parameters=()):
            cursor = native.execute(sql, parameters)
            if self.lose and 'history_delta=?' in sql:
                cursor.fetchall(); raise OSError('synthetic lost reply')
            return cursor
    monkeypatch.setattr(libsql, 'Connection', LostReply)
    wrapper = LostReply(); writer = TursoLabState(wrapper); writer.acquire()
    changed, rev = writer.load(); changed['companies']['A']['seen_jobs']['x']['alerted'] = False
    wrapper.lose = True
    with pytest.raises(StateOutcomeUnknown): writer.save(changed, rev)
    with pytest.raises(StateOutcomeUnknown): writer.release()
    monkeypatch.setattr(libsql, 'Connection', native_type)
    check_db = libsql.connect(str(path), isolation_level=None); check = TursoLabState(check_db)
    with pytest.raises(StateBusy): check.acquire()
    assert check.load() == (changed, rev + 1)
    checkpoint = check.recovery_checkpoint()
    check.recover_lock(**checkpoint, writers_stopped=True)
    check.acquire(); check.release(); check_db.close(); native.close()


def test_migration_rejects_live_writer_and_unexpected_schema(tmp_path):
    from src.database_state import StateConflict
    from src.incremental_history_migration import migrate_local_v1
    db = sqlite3.connect(tmp_path / 'old.db', isolation_level=None); make_v1(db, sample_state())
    before = list(db.iterdump())
    with pytest.raises(StateConflict): migrate_local_v1(db)
    assert list(db.iterdump()) == before
    db.execute("UPDATE atomic_state SET owner='active'")
    locked = list(db.iterdump())
    with pytest.raises(StateConflict): migrate_local_v1(db, writers_stopped=True)
    assert list(db.iterdump()) == locked
    db.execute('UPDATE atomic_state SET owner=NULL')
    db.execute('CREATE TABLE extra_data (value TEXT)')
    unexpected = list(db.iterdump())
    with pytest.raises(StateConflict): migrate_local_v1(db, writers_stopped=True)
    assert list(db.iterdump()) == unexpected
    db.close()


def test_old_schema_is_refused_by_remote_runtime_without_mutation(tmp_path):
    from src.database_state import StateConflict
    from src.remote_atomic_import import _require_schema
    db = sqlite3.connect(tmp_path / 'old.db', isolation_level=None); make_v1(db, sample_state())
    before = list(db.iterdump())
    with pytest.raises(StateConflict): _require_schema(db)
    assert list(db.iterdump()) == before
    db.close()
