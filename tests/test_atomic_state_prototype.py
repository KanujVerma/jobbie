"""Local-only behavioral checks for the single-statement state prototype."""
import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from src.atomic_state_prototype import AtomicState
from src.database_state import StateBusy, StateConflict, StateOutcomeUnknown


@pytest.fixture
def state():
    return {'version': 2, 'companies': {'Acme': {'seen_jobs': {'x': {'alerted': True}}}},
            'alerted_urls': {'https://example.test/x': {'company': 'Acme', 'job_id': 'x'}},
            'delivery_attempts': {'https://example.test/y': {'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}},
            'provider_rate_limit_until': {'example.test': 123}}


def connection(path):
    return sqlite3.connect(path, isolation_level=None)


def test_import_and_save_preserve_history_identity_and_safety(tmp_path, state):
    path = tmp_path / 'db'; db = connection(path)
    AtomicState.initialize(db, state)
    writer = AtomicState(db); writer.acquire()
    loaded, rev = writer.load()
    assert loaded == state and rev == 0
    assert writer.identity('https://example.test/x') == state['alerted_urls']['https://example.test/x']
    plan = db.execute('EXPLAIN QUERY PLAN SELECT value FROM atomic_identity WHERE url=?', ('x',)).fetchall()
    assert any('INDEX' in str(row).upper() for row in plan)
    loaded['alerted_urls']['https://example.test/new'] = {'job_id': 'new'}
    del loaded['alerted_urls']['https://example.test/x']
    assert writer.save(loaded, rev) == 1
    assert writer.identity('https://example.test/x') is None
    assert writer.identity('https://example.test/new') == {'job_id': 'new'}
    safety, rev = writer.load(); safety['provider_requests_pending'] = {'example.test': True}
    assert writer.save_safety(safety, rev) == 2
    after, rev = writer.load()
    assert after['delivery_attempts'] == state['delivery_attempts']
    assert after['provider_requests_pending'] == {'example.test': True}
    assert rev == 2
    writer.release(); db.close()


def test_regular_save_avoids_rewriting_unchanged_snapshot(tmp_path, state):
    state['alerted_urls'].update({f'https://example.test/{i}': {'job_id': str(i)} for i in range(2000)})
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    writer = AtomicState(db); writer.acquire(); updated, revision = writer.load()
    before = db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone()
    updated['provider_requests_pending'] = {'example.test': True}
    statements = []; db.set_trace_callback(statements.append)
    assert writer.save(updated, revision) == 1
    db.set_trace_callback(None)
    mutations = [sql for sql in statements if sql.startswith('UPDATE atomic_state SET revision=')]
    assert len(mutations) == 1
    assert 'snapshot=' not in mutations[0]
    assert db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone() == before
    assert writer.load() == (updated, 1)
    with pytest.raises(StateConflict):
        writer.save(updated, revision)
    writer.release(); db.close()


def test_delivery_attempt_update_does_not_rewrite_job_history(tmp_path, state):
    state['alerted_urls'].update({f'https://example.test/{i}': {'job_id': str(i)} for i in range(2000)})
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    writer = AtomicState(db); writer.acquire(); updated, revision = writer.load()
    before = db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone()
    updated['delivery_attempts']['https://example.test/new-delivery'] = {
        'status': 'uncertain', 'created_at': '2026-01-02T00:00:00+00:00'}
    assert writer.save(updated, revision) == 1
    assert db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone() == before
    assert writer.load() == (updated, 1)
    del updated['delivery_attempts']['https://example.test/y']
    assert writer.save(updated, 1) == 2
    assert writer.load() == (updated, 2)
    assert db.execute('SELECT COUNT(*) FROM atomic_delivery').fetchone() == (1,)
    writer.release(); db.close()


def test_delivery_corruption_blocks_reads_writes_and_recovery(tmp_path, state):
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    writer = AtomicState(db); writer.acquire(); current, revision = writer.load()
    db.execute('DELETE FROM atomic_delivery')
    with pytest.raises(StateConflict): writer.load()
    with pytest.raises(StateConflict): writer.identity('https://example.test/x')
    with pytest.raises(StateConflict): writer.save(current, revision)
    with pytest.raises(StateConflict): writer.recovery_checkpoint()
    assert db.execute('SELECT revision FROM atomic_state').fetchone() == (revision,)
    db.close()


def test_identity_update_does_not_rewrite_job_history(tmp_path, state):
    state['alerted_urls'].update({f'https://example.test/{i}': {'job_id': str(i)} for i in range(2000)})
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    writer = AtomicState(db); writer.acquire(); updated, revision = writer.load()
    before = db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone()
    updated['alerted_urls']['https://example.test/new'] = {'job_id': 'new'}
    assert writer.save(updated, revision) == 1
    assert db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone() == before
    assert writer.identity('https://example.test/new') == {'job_id': 'new'}
    assert writer.load() == (updated, 1)
    del updated['alerted_urls']['https://example.test/new']
    assert writer.save(updated, 1) == 2
    assert writer.identity('https://example.test/new') is None
    assert writer.load() == (updated, 2)
    assert db.execute('SELECT snapshot,snapshot_digest FROM atomic_state').fetchone() == before
    writer.release(); db.close()


def test_competing_writers_stale_revision_and_recovery(tmp_path, state):
    path = tmp_path / 'db'; db = connection(path); AtomicState.initialize(db, state); db.close()
    barrier = Barrier(2, timeout=3)
    def attempt(_):
        db = connection(path); store = AtomicState(db); barrier.wait()
        try:
            store.acquire(); return 'acquired'
        except StateBusy:
            return 'busy'
        finally: db.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ['acquired', 'busy']
    db = connection(path); recovery = AtomicState(db); checkpoint = recovery.recovery_checkpoint()
    with pytest.raises(StateConflict): recovery.recover_lock(**checkpoint)
    recovery.recover_lock(**checkpoint, writers_stopped=True)
    recovery.acquire(); current, rev = recovery.load(); recovery.save(current, rev)
    with pytest.raises(StateConflict): recovery.save(current, rev)
    recovery.release(); db.close()


def test_corrupt_identity_is_rejected_before_further_writes(tmp_path, state):
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    writer = AtomicState(db); writer.acquire()
    db.execute('DELETE FROM atomic_identity')
    with pytest.raises(StateConflict): writer.load()
    with pytest.raises(StateConflict): writer.save(state, 0)
    db.close()


def test_identity_lookup_checks_index_and_full_digest(tmp_path, state):
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    store = AtomicState(db); store.acquire()
    statements = []; db.set_trace_callback(statements.append)
    assert store.identity('https://example.test/x') == state['alerted_urls']['https://example.test/x']
    assert store.identity('https://example.test/missing') is None
    db.set_trace_callback(None)
    assert any('LEFT JOIN atomic_identity i ON i.url=' in sql for sql in statements)
    assert any('SELECT url,value FROM atomic_identity' in sql for sql in statements)
    db.execute('UPDATE atomic_state SET revision=-1 WHERE id=1')
    with pytest.raises(StateConflict): store.identity('https://example.test/x')
    db.execute('UPDATE atomic_state SET revision=0 WHERE id=1')
    db.execute('DELETE FROM atomic_identity WHERE url=?', ('https://example.test/x',))
    with pytest.raises(StateConflict): store.identity('https://example.test/x')
    with pytest.raises(StateConflict): store.load()
    db.close()


def test_json_null_identity_row_is_not_treated_as_absent(tmp_path, state):
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    store = AtomicState(db); store.acquire()
    url = 'https://example.test/orphan'
    assert store.identity(url) is None
    db.execute('INSERT INTO atomic_identity(url,value) VALUES (?,?)', (url, 'null'))
    with pytest.raises(StateConflict): store.identity(url)
    db.close()


def test_other_index_corruption_is_caught_before_any_safety_save(tmp_path, state):
    state['alerted_urls']['https://example.test/other'] = {'job_id': 'other'}
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    store = AtomicState(db); store.acquire(); current, revision = store.load()
    db.execute('DELETE FROM atomic_identity WHERE url=?', ('https://example.test/other',))
    with pytest.raises(StateConflict):
        store.identity('https://example.test/x')
    current['provider_requests_pending'] = {'example.test': True}
    with pytest.raises(StateConflict): store.save_safety(current, revision)
    assert db.execute('SELECT revision FROM atomic_state WHERE id=1').fetchone() == (revision,)
    db.close()


def test_safety_save_validates_ledger_in_one_snapshot_read(tmp_path, state):
    db = connection(tmp_path / 'db')
    AtomicState.initialize(db, state)
    store = AtomicState(db)
    store.acquire()
    state, revision = store.load()
    statements = []
    db.set_trace_callback(statements.append)
    state['provider_requests_pending'] = {'example.test': True}

    assert store.save_safety(state, revision) == revision + 1

    db.set_trace_callback(None)
    reads = [sql for sql in statements if sql.lstrip().upper().startswith('SELECT')]
    assert len(reads) == 1
    assert store.load() == (state, revision + 1)
    store.release()
    db.close()


def test_identity_boolean_and_integer_are_distinct_in_delta_and_validation(tmp_path, state):
    state['alerted_urls']['https://example.test/x']['flag'] = True
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    store = AtomicState(db); store.acquire(); updated, revision = store.load()
    updated['alerted_urls']['https://example.test/x']['flag'] = 1
    store.save(updated, revision)
    result = store.identity('https://example.test/x')
    assert type(result['flag']) is int
    db.execute('UPDATE atomic_identity SET value=? WHERE url=?',
               (json.dumps({'company': 'Acme', 'job_id': 'x', 'flag': True}), 'https://example.test/x'))
    with pytest.raises(StateConflict): store.load()
    db.close()


def test_invalid_delivery_ledger_is_rejected_on_initialize_save_and_read(tmp_path, state):
    import hashlib
    db = connection(tmp_path / 'db')
    with pytest.raises(StateConflict): AtomicState.initialize(db, dict(state, delivery_attempts=[]))
    AtomicState.initialize(db, state); store = AtomicState(db); store.acquire()
    current, revision = store.load(); invalid = dict(current, delivery_attempts=[])
    with pytest.raises(StateConflict): store.save(invalid, revision)
    assert store.load() == (current, revision)
    snapshot = db.execute('SELECT snapshot FROM atomic_state WHERE id=1').fetchone()[0]
    corrupt = json.loads(snapshot); corrupt['delivery_attempts'] = []
    encoded = json.dumps(corrupt, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    db.execute('UPDATE atomic_state SET snapshot=?,snapshot_digest=? WHERE id=1', (encoded, digest))
    with pytest.raises(StateConflict): store.load()
    db.close()


@pytest.mark.parametrize(('field', 'value'), [
    ('provider_requests_pending', []),
    ('provider_rate_limit_until', []),
    ('provider_rate_limit_until', {'example.test': True}),
    ('provider_rate_limit_until', {'example.test': 'not-a-deadline'}),
    ('discord_rate_limit_until', True),
    ('discord_rate_limit_until', 'not-a-deadline'),
])
def test_invalid_safety_shape_is_rejected_on_import_save_and_read(tmp_path, state, field, value):
    import hashlib
    db = connection(tmp_path / 'db')
    invalid = dict(state, **{field: value})
    with pytest.raises(StateConflict): AtomicState.initialize(db, invalid)
    AtomicState.initialize(db, state); store = AtomicState(db); store.acquire()
    original, revision = store.load()
    with pytest.raises(StateConflict): store.save_safety(invalid, revision)
    assert store.load() == (original, revision)
    overlay = json.loads(db.execute('SELECT safety FROM atomic_state WHERE id=1').fetchone()[0])
    overlay[field] = value
    encoded = json.dumps(overlay, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    db.execute('UPDATE atomic_state SET safety=?,safety_digest=? WHERE id=1',
               (encoded, hashlib.sha256(encoded.encode()).hexdigest()))
    with pytest.raises(StateConflict): store.load()
    db.close()


def test_unknown_and_present_safety_blockers_are_preserved(tmp_path, state):
    state.update(provider_rate_limit_until={'example.test': 'unknown'},
                 provider_requests_pending={'example.test': False},
                 discord_rate_limit_until='unknown', discord_request_pending=False)
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    assert AtomicState(db).load()[0] == state
    db.close()


@pytest.mark.parametrize('patch', [
    {'alerted_urls': {1: {'job_id': 'x'}}},
    {'provider_requests_pending': {1: True}},
    {'companies': {'Acme': {'nested': {1: 'value'}}}},
])
def test_non_string_json_keys_are_rejected_without_coercion(tmp_path, state, patch):
    db = connection(tmp_path / 'db'); invalid = dict(state, **patch)
    with pytest.raises(StateConflict): AtomicState.initialize(db, invalid)
    AtomicState.initialize(db, state); store = AtomicState(db); store.acquire()
    _, revision = store.load()
    with pytest.raises(StateConflict): store.save(invalid, revision)
    assert store.load() == (state, revision)
    store.release(); db.close()


@pytest.mark.parametrize('signal', [KeyboardInterrupt, asyncio.CancelledError])
def test_rollback_cancellation_propagates_and_closes_connection(tmp_path, state, signal):
    class CancelRollback(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.startswith('CREATE TABLE atomic_state'): raise OSError('synthetic setup failure')
            return super().execute(sql, parameters)
        def rollback(self): raise signal()
    db = sqlite3.connect(tmp_path / 'db', isolation_level=None, factory=CancelRollback)
    with pytest.raises(signal): AtomicState.initialize(db, state)
    with pytest.raises(sqlite3.ProgrammingError): db.execute('SELECT 1')


@pytest.mark.parametrize('stage', ['begin', 'rollback', 'commit'])
@pytest.mark.parametrize('signal', [KeyboardInterrupt, asyncio.CancelledError])
def test_close_cancellation_is_not_swallowed(tmp_path, state, stage, signal):
    class CancelClose(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if stage == 'begin' and sql == 'BEGIN IMMEDIATE': raise OSError('begin failure')
            if stage == 'rollback' and sql.startswith('CREATE TABLE atomic_state'): raise OSError('setup failure')
            return super().execute(sql, parameters)
        def rollback(self):
            if stage == 'rollback': raise OSError('rollback failure')
            return super().rollback()
        def commit(self):
            if stage == 'commit': raise OSError('commit failure')
            return super().commit()
        def close(self):
            super().close()
            raise signal()
    db = sqlite3.connect(tmp_path / 'db', isolation_level=None, factory=CancelClose)
    with pytest.raises(signal): AtomicState.initialize(db, state)
    with pytest.raises(sqlite3.ProgrammingError): db.execute('SELECT 1')


def test_original_cancellation_takes_precedence_over_close_cancellation(tmp_path, state):
    class CancelBeginAndClose(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == 'BEGIN IMMEDIATE': raise KeyboardInterrupt()
            return super().execute(sql, parameters)
        def close(self):
            super().close()
            raise asyncio.CancelledError()
    db = sqlite3.connect(tmp_path / 'db', isolation_level=None, factory=CancelBeginAndClose)
    with pytest.raises(KeyboardInterrupt): AtomicState.initialize(db, state)
    with pytest.raises(sqlite3.ProgrammingError): db.execute('SELECT 1')


@pytest.mark.parametrize('patch', [
    {'companies': {'Acme': {'seen_jobs': []}}},
    {'delivery_attempts': {'u': {'status': 'uncertain', 'created_at': 'not-a-timestamp'}}},
    {'freshness_evidence': {'sources': [], 'jobs': {}}},
    {'review_queue': []},
])
def test_direct_and_saved_state_share_legacy_schema_validation(tmp_path, state, patch):
    db = connection(tmp_path / 'db')
    invalid = dict(state, **patch)
    with pytest.raises(StateConflict): AtomicState.initialize(db, invalid)
    AtomicState.initialize(db, state); store = AtomicState(db); store.acquire()
    _, revision = store.load()
    with pytest.raises(StateConflict): store.save(invalid, revision)
    assert store.load() == (state, revision)
    store.release(); db.close()


def test_external_transaction_is_refused_before_acquiring_writer(tmp_path, state):
    db = connection(tmp_path / 'db'); AtomicState.initialize(db, state)
    writer = AtomicState(db)
    db.execute('BEGIN')
    with pytest.raises(StateConflict): writer.acquire()
    db.rollback()
    writer.acquire(); writer.release(); db.close()


def test_prototype_refuses_non_sqlite_and_non_autocommit_connections(tmp_path, state):
    libsql = pytest.importorskip('libsql')
    native = libsql.connect(':memory:', isolation_level=None)
    with pytest.raises(ValueError): AtomicState.initialize(native, state)
    native.close()
    db = sqlite3.connect(tmp_path / 'db')
    with pytest.raises(ValueError): AtomicState.initialize(db, state)
    db.close()


def test_lost_reply_poisoning_does_not_unlock_or_repeat(tmp_path, state):
    class Faulty(sqlite3.Connection):
        lose = False
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if self.lose and sql.startswith('UPDATE atomic_state'):
                cursor.fetchall()
                raise OSError('lost response after local execution')
            return cursor
    path = tmp_path / 'db'
    db = sqlite3.connect(path, isolation_level=None, factory=Faulty)
    AtomicState.initialize(db, state); writer = AtomicState(db); writer.acquire()
    loaded, rev = writer.load(); loaded['provider_requests_pending'] = {'example.test': True}
    db.lose = True
    with pytest.raises(StateOutcomeUnknown): writer.save_safety(loaded, rev)
    with pytest.raises(StateOutcomeUnknown): writer.release()
    db.lose = False
    check = AtomicState(connection(path))
    with pytest.raises(StateBusy): check.acquire()
    assert check.load()[0]['provider_requests_pending'] == {'example.test': True}
    checkpoint = check.recovery_checkpoint()
    check.recover_lock(**checkpoint, writers_stopped=True)
    check.acquire()
    recovered, revision = check.load()
    assert revision == rev + 1
    assert recovered['provider_requests_pending'] == {'example.test': True}
    assert recovered['delivery_attempts'] == state['delivery_attempts']
    check.release()
    db.close(); check.db.close()


def test_unknown_initial_commit_is_reported_and_existing_import_is_preserved(tmp_path, state):
    class LostCommit(sqlite3.Connection):
        def commit(self):
            super().commit()
            raise OSError('lost commit response')
    path = tmp_path / 'db'
    db = sqlite3.connect(path, isolation_level=None, factory=LostCommit)
    with pytest.raises(StateOutcomeUnknown): AtomicState.initialize(db, state)
    db.close()
    existing = connection(path)
    assert AtomicState(existing).load()[0] == state
    with pytest.raises(StateConflict): AtomicState.initialize(existing, state)
    assert AtomicState(existing).load()[0] == state
    existing.close()


def test_unknown_initial_begin_closes_connection_and_preserves_empty_destination(tmp_path, state):
    class LostBegin(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if sql == 'BEGIN IMMEDIATE': raise OSError('lost begin response')
            return cursor
    path = tmp_path / 'db'
    db = sqlite3.connect(path, isolation_level=None, factory=LostBegin)
    with pytest.raises(StateOutcomeUnknown): AtomicState.initialize(db, state)
    with pytest.raises(sqlite3.ProgrammingError): db.execute('SELECT 1')
    check = connection(path)
    assert check.execute("SELECT name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchall() == []
    check.close()


@pytest.mark.parametrize('stage', ['acquire', 'release', 'recover'])
def test_lost_statement_response_poisoned_across_ownership_changes(tmp_path, state, stage):
    class Faulty(sqlite3.Connection):
        lose = False
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if self.lose and sql.startswith('UPDATE atomic_state'):
                cursor.fetchall()
                raise OSError('lost response after local execution')
            return cursor
    path = tmp_path / 'db'
    db = sqlite3.connect(path, isolation_level=None, factory=Faulty)
    AtomicState.initialize(db, state)
    store = AtomicState(db)
    if stage != 'acquire': store.acquire()
    if stage == 'recover':
        db.close(); db = sqlite3.connect(path, isolation_level=None, factory=Faulty)
        store = AtomicState(db); checkpoint = store.recovery_checkpoint()
    db.lose = True
    with pytest.raises(StateOutcomeUnknown):
        if stage == 'acquire': store.acquire()
        elif stage == 'release': store.release()
        else: store.recover_lock(**checkpoint, writers_stopped=True)
    assert store.unknown
    with pytest.raises(StateOutcomeUnknown): store.load()
    db.lose = False; db.close()
    check_db = connection(path); check = AtomicState(check_db)
    if stage == 'acquire':
        with pytest.raises(StateBusy): check.acquire()
    else:
        check.acquire(); check.release()
    check_db.close()


def test_rejects_invalid_import_and_nonempty_destination(tmp_path, state):
    db = connection(tmp_path / 'db')
    with pytest.raises(StateConflict): AtomicState.initialize(db, dict(state, alerted_urls={'u': None}))
    with pytest.raises(StateConflict): AtomicState.initialize(db, dict(state, version=3))
    db.execute('CREATE TABLE unrelated(id INTEGER)')
    with pytest.raises(StateConflict): AtomicState.initialize(db, state)
    assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('unrelated',)]
    db.close()


def test_legacy_file_import_is_exact_and_leaves_source_untouched(tmp_path, state):
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps(state))
    before = source.read_bytes(); db = connection(tmp_path / 'db')
    assert AtomicState.initialize_from_legacy(db, source) == 'initialized'
    assert AtomicState(db).load() == (state, 0)
    assert source.read_bytes() == before
    db.close()


def test_legacy_change_during_import_rolls_back_destination(tmp_path, state):
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps(state))
    replacement = dict(state, alerted_urls={})
    db = connection(tmp_path / 'db')
    def change_source(statement):
        if statement.startswith('INSERT INTO atomic_state VALUES'):
            source.write_text(json.dumps(replacement))
    db.set_trace_callback(change_source)
    with pytest.raises(StateConflict, match='source changed'):
        AtomicState.initialize_from_legacy(db, source)
    db.set_trace_callback(None)
    assert json.loads(source.read_text()) == replacement
    assert db.execute("SELECT name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchall() == []
    db.close()


def test_legacy_import_rejects_duplicate_keys_without_creating_schema(tmp_path):
    source = tmp_path / 'legacy.json'; source.write_text('{"version":2,"version":2,"companies":{}}')
    db = connection(tmp_path / 'db')
    with pytest.raises(ValueError): AtomicState.initialize_from_legacy(db, source)
    assert db.execute("SELECT name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchall() == []
    db.close()


def test_injected_scanner_preserves_screening_intent_and_legacy_file(tmp_path, monkeypatch):
    from tests.test_database_screening_integration import prepare
    main, source, original, item, sender, args, _, legacy_store, session, gate = prepare(tmp_path, monkeypatch)
    legacy_store.db.close()
    db = connection(tmp_path / 'atomic.db')
    AtomicState.initialize_from_legacy(db, source)
    store = AtomicState(db)
    sender.send_job_alert.side_effect = [False, True]
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1 and sender.send_job_alert.call_count == 2
    assert source.read_bytes() == original
    saved, _ = store.load()
    assert saved['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    db.close()


def test_trigger_failure_keeps_snapshot_index_and_revision_together(tmp_path, state):
    path = tmp_path / 'db'; db = connection(path); AtomicState.initialize(db, state)
    store = AtomicState(db); store.acquire(); before, rev = store.load()
    db.execute("CREATE TRIGGER fail_identity BEFORE INSERT ON atomic_identity "
               "WHEN NEW.url='https://example.test/new' BEGIN SELECT RAISE(ABORT, 'injected'); END")
    changed = json.loads(json.dumps(before))
    changed['alerted_urls']['https://example.test/new'] = {'job_id': 'new'}
    with pytest.raises(StateOutcomeUnknown): store.save(changed, rev)
    check_db = connection(path); check = AtomicState(check_db)
    assert check.load() == (before, rev)
    assert check.identity('https://example.test/new') is None
    with pytest.raises(StateBusy): check.acquire()
    db.close(); check_db.close()


def test_safety_only_does_not_touch_snapshot_or_identity_and_stale_recovery_fails(tmp_path, state):
    path = tmp_path / 'db'; db = connection(path); AtomicState.initialize(db, state)
    store = AtomicState(db); store.acquire(); before, rev = store.load()
    observer_db = connection(path); observer = AtomicState(observer_db)
    checkpoint = observer.recovery_checkpoint()
    db.execute("CREATE TRIGGER guard_snapshot BEFORE UPDATE OF snapshot ON atomic_state "
               "BEGIN SELECT RAISE(ABORT, 'snapshot rewritten'); END")
    before['provider_requests_pending'] = {'example.test': True}
    assert store.save_safety(before, rev) == rev + 1
    with pytest.raises(StateConflict): observer.recover_lock(**checkpoint, writers_stopped=True)
    assert observer.identity('https://example.test/x') == state['alerted_urls']['https://example.test/x']
    store.release(); db.close(); observer_db.close()


def test_screening_intent_is_durable_before_provider_call(tmp_path, monkeypatch):
    from tests.test_database_screening_integration import prepare
    from tests.test_screening_providers import Response, jev_payload
    main, source, _, _, _, args, _, legacy_store, session, gate = prepare(tmp_path, monkeypatch)
    legacy_store.db.close(); path = tmp_path / 'atomic.db'; db = connection(path)
    AtomicState.initialize_from_legacy(db, source); store = AtomicState(db)
    observations = []
    def respond(*args, **kwargs):
        observer_db = connection(path)
        snapshot, _ = AtomicState(observer_db).load(); observer_db.close()
        observations.append(any(row.get('status') == 'pending' for row in snapshot.get('screening', {}).values()))
        return Response(200, jev_payload())
    session.post.side_effect = respond
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert observations == [True]
    db.close()


def test_scanner_can_select_existing_atomic_sqlite_only_explicitly(tmp_path, monkeypatch):
    from tests.test_database_screening_integration import prepare
    main, source, original, _, sender, args, _, legacy_store, session, gate = prepare(tmp_path, monkeypatch)
    legacy_store.db.close(); path = tmp_path / 'atomic-cli.db'; db = connection(path)
    AtomicState.initialize_from_legacy(db, source); db.close()
    args.database_atomic_sqlite = str(path)
    args.database_writers_stopped = True
    sender.send_job_alert.return_value = True
    assert main.do_run(args, screening=gate()) == 0
    assert session.post.call_count == 1 and sender.send_job_alert.call_count == 1
    assert source.read_bytes() == original
    db = connection(path); saved, _ = AtomicState(db).load()
    assert saved['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    db.close()


def test_atomic_sqlite_selection_refuses_unstopped_missing_and_conflicting_paths(tmp_path):
    import main
    from contextlib import ExitStack
    from types import SimpleNamespace
    path = tmp_path / 'missing.db'
    with ExitStack() as stack:
        with pytest.raises(ValueError):
            main._local_database(SimpleNamespace(database_atomic_sqlite=str(path)), stack)
        with pytest.raises(sqlite3.OperationalError):
            main._local_database(SimpleNamespace(database_atomic_sqlite=str(path), database_writers_stopped=True), stack)
        with pytest.raises(ValueError):
            main._local_database(SimpleNamespace(database_atomic_sqlite=str(path), database_sqlite=str(path),
                                                 database_writers_stopped=True), stack)
    assert not path.exists()


def test_corrupt_requested_identity_stops_scanner_before_external_calls(tmp_path, monkeypatch):
    from tests.test_database_screening_integration import prepare
    main, source, original, _, sender, args, _, legacy_store, session, gate = prepare(tmp_path, monkeypatch)
    legacy_store.db.close(); db = connection(tmp_path / 'atomic.db')
    AtomicState.initialize_from_legacy(db, source); store = AtomicState(db)
    lookup = store.identity
    def corrupt_before_lookup(url):
        db.execute('INSERT INTO atomic_identity(url,value) VALUES (?,?)', (url, 'null'))
        return lookup(url)
    monkeypatch.setattr(store, 'identity', corrupt_before_lookup)
    with pytest.raises(StateConflict): main.do_run(args, database=store, screening=gate())
    session.post.assert_not_called()
    sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original
    db.close()


def test_acquire_release_and_save_safety_skip_atomic_history_scans(tmp_path):
    state = {
        'version': 2,
        'companies': {
            'Acme': {
                'seen_jobs': {
                    f'job-{i}': {'alerted': False, 'first_seen': '2026-01-01T00:00:00+00:00'}
                    for i in range(1200)
                }
            }
        },
        'alerted_urls': {'https://example.test/x': {'company': 'Acme', 'job_id': 'job-0'}},
        'delivery_attempts': {'https://example.test/y': {'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}},
        'provider_rate_limit_until': {'example.test': 123},
    }
    db = connection(tmp_path / 'db')
    AtomicState.initialize(db, state)
    store = AtomicState(db)
    loaded, rev = store.load()
    statements = []
    db.set_trace_callback(statements.append)
    store.acquire()
    loaded['provider_requests_pending'] = {'example.test': True}
    rev = store.save_safety(loaded, rev)
    store.release()
    db.set_trace_callback(None)
    assert statements
    assert not any('atomic_history' in sql for sql in statements)
    assert rev == 1
    assert store.load() == (loaded, 1)

    store.acquire()
    db.execute('DELETE FROM atomic_delivery')
    with pytest.raises(StateConflict):
        store.save_safety(loaded, rev)
    store.release()
    db.close()
