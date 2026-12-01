"""Local native-libsql contract checks; they are not remote Turso evidence."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import json

import pytest

libsql = pytest.importorskip('libsql')

from src.database_state import DatabaseState, StateBusy, StateConflict, StateOutcomeUnknown
from src.turso_migration import migrate, read_migrated


def prepared(tmp_path):
    source = tmp_path / 'synthetic-ledger.json'
    ledger = {'version': 2, 'companies': {'Synthetic': {'seen_jobs': {'one': {'alerted': True}}}},
              'alerted_urls': {'https://example.test/one': {'company': 'Synthetic', 'job_id': 'one'}},
              'delivery_attempts': {'https://example.test/two': {'status': 'uncertain',
                                    'created_at': '2026-01-01T00:00:00+00:00'}},
              'freshness_evidence': {'sources': {}, 'jobs': {}}, 'future_field': {'value': 1}}
    source.write_text(json.dumps(ledger))
    path = tmp_path / 'local-libsql.db'
    connection = libsql.connect(str(path))
    assert migrate(connection, source) == 'imported'
    assert read_migrated(connection) == ledger
    assert migrate(connection, source) == 'already_imported'
    assert DatabaseState.initialize(connection) == 'initialized'
    return path, source, ledger, connection


def test_native_libsql_migration_revision_and_stale_safety(tmp_path):
    path, source, ledger, db = prepared(tmp_path)
    before = source.read_bytes()
    store = DatabaseState(db)
    store.acquire()
    snapshot, revision = store.load()
    assert snapshot == ledger
    changed = dict(snapshot, provider_rate_limit_until={'example.test': 12345})
    new_revision = store.save_safety(changed, revision)
    with pytest.raises(StateConflict):
        store.save(snapshot, revision)
    assert store.load()[1] == new_revision
    assert store.load()[0]['provider_rate_limit_until'] == {'example.test': 12345}
    assert store.identity('https://example.test/one')['job_id'] == 'one'
    store.release()
    db.close()
    assert source.read_bytes() == before


def test_native_libsql_rollback_hides_uncommitted_writes(tmp_path):
    path = tmp_path / 'isolation.db'
    first = libsql.connect(str(path)); second = libsql.connect(str(path))
    first.execute('CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)')
    first.commit()
    first.execute('BEGIN')
    first.execute('INSERT INTO sample (id, value) VALUES (?, ?)', (1, 'synthetic'))
    assert first.execute('SELECT value FROM sample WHERE id=1').fetchone() == ('synthetic',)
    assert second.execute('SELECT value FROM sample WHERE id=1').fetchone() is None
    first.rollback()
    assert second.execute('SELECT value FROM sample WHERE id=1').fetchone() is None
    first.close(); second.close()


def test_native_libsql_concurrent_writer_lock_is_not_stolen(tmp_path):
    path, _, _, db = prepared(tmp_path)
    db.close()
    barrier = Barrier(2)
    def attempt(_):
        conn = libsql.connect(str(path), timeout=1)
        store = DatabaseState(conn)
        barrier.wait(timeout=3)
        try:
            store.acquire()
            return 'acquired'
        except Exception as error:
            return type(error).__name__
        finally:
            conn.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(attempt, range(2)))
    assert result.count('acquired') == 1
    assert next(value for value in result if value != 'acquired') in {'StateBusy', 'OperationalError'}
    check_db = libsql.connect(str(path))
    with pytest.raises(StateBusy):
        DatabaseState(check_db).acquire()
    check_db.close()


def test_native_libsql_lost_commit_reply_keeps_exact_recovery_checkpoint(tmp_path):
    path, source, ledger, raw = prepared(tmp_path)
    class LostReply:
        fail = False
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): return raw.rollback()
        def commit(self):
            raw.commit()
            if self.fail:
                raise OSError('synthetic lost response')
    wrapped = LostReply(); store = DatabaseState(wrapped)
    store.acquire()
    snapshot, revision = store.load()
    snapshot['delivery_attempts']['https://example.test/three'] = {'status': 'uncertain',
        'created_at': '2026-01-01T00:00:00+00:00'}
    wrapped.fail = True
    with pytest.raises(StateOutcomeUnknown):
        store.save(snapshot, revision)
    raw.close()
    reopened = libsql.connect(str(path)); recovery = DatabaseState(reopened)
    with pytest.raises(StateBusy):
        recovery.acquire()
    checkpoint = recovery.recovery_checkpoint()
    recovery.recover_lock(**checkpoint, writers_stopped=True)
    restored, _ = recovery.load()
    assert restored['delivery_attempts']['https://example.test/three']['status'] == 'uncertain'
    assert restored['alerted_urls'] == ledger['alerted_urls']
    reopened.close()


def test_injected_scanner_with_native_libsql_persists_screening_before_send(tmp_path, monkeypatch):
    from tests.test_database_screening_integration import prepare
    from tests.test_screening_providers import Response, jev_payload
    main, source, original, item, sender, args, path, sqlite_store, session, gate = prepare(tmp_path, monkeypatch)
    sqlite_store.db.close()
    local = libsql.connect(str(path))
    observed = []
    def respond(*args, **kwargs):
        independent = libsql.connect(str(path))
        snapshot, _ = DatabaseState(independent).load()
        observed.append(any(entry.get('status') == 'pending' for entry in snapshot.get('screening', {}).values()))
        independent.close()
        return Response(200, jev_payload())
    session.post.side_effect = respond
    sender.send_job_alert.return_value = True
    assert main.do_run(args, database=DatabaseState(local), screening=gate()) == 0
    assert observed == [True] and session.post.call_count == 1 and sender.send_job_alert.call_count == 1
    assert source.read_bytes() == original
    snapshot, _ = DatabaseState(local).load()
    assert snapshot['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    local.close()


@pytest.mark.parametrize('commit_before_error', [False, True])
def test_native_libsql_migration_ambiguous_commit_reopens_and_reconciles(tmp_path, commit_before_error):
    from src.turso_migration import MigrationOutcomeUnknown
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps({'version': 2, 'companies': {}, 'alerted_urls': {}}))
    before = source.read_bytes(); path = tmp_path / 'lab.db'; raw = libsql.connect(str(path))
    class LostMigrationReply:
        rollback_calls = 0
        close_calls = 0
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): self.rollback_calls += 1; return raw.rollback()
        def close(self): self.close_calls += 1; return raw.close()
        def commit(self):
            if commit_before_error: raw.commit()
            raise OSError('synthetic lost response')
    wrapper = LostMigrationReply()
    with pytest.raises(MigrationOutcomeUnknown):
        migrate(wrapper, source)
    assert wrapper.rollback_calls == 0 and wrapper.close_calls == 1
    reopened = libsql.connect(str(path))
    assert migrate(reopened, source) == ('already_imported' if commit_before_error else 'imported')
    assert read_migrated(reopened) == json.loads(before) and source.read_bytes() == before
    reopened.close()
