import json
import sqlite3

import pytest

from src.turso_migration import MigrationConflict, migrate, read_migrated


def ledger():
    return {
        'version': 2,
        'companies': {'Example': {'seen_jobs': {'legacy-id': {'alerted': True, 'first_seen': '2026-01-01T00:00:00+00:00'}}, 'source_revision': 'r1'}},
        'alerted_urls': {'https://example.test/job': {'company': 'Example', 'job_id': 'legacy-id'}},
        'delivery_attempts': {'https://example.test/uncertain': {'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}},
        'freshness_evidence': {'sources': {'source': {'urls': []}}, 'jobs': {'https://example.test/job': {'absence_at': None}}},
        'extra_future_data': {'unknown': [1, 2]},
    }


def test_migration_round_trips_every_field_and_is_idempotent(tmp_path):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(ledger()))
    before = source.read_bytes()
    db = sqlite3.connect(':memory:')
    assert migrate(db, source) == 'imported'
    assert read_migrated(db) == ledger()
    assert migrate(db, source) == 'already_imported'
    assert source.read_bytes() == before


def test_changed_source_or_destination_cannot_be_overwritten(tmp_path):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(ledger()))
    db = sqlite3.connect(':memory:')
    migrate(db, source)
    changed = ledger()
    changed['delivery_attempts'] = {}
    source.write_text(json.dumps(changed))
    with pytest.raises(MigrationConflict):
        migrate(db, source)
    assert read_migrated(db) == ledger()


def test_mid_import_failure_rolls_back_and_can_resume(tmp_path):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(ledger()))
    db = sqlite3.connect(':memory:')
    class FailingConnection:
        def execute(self, statement, *args):
            if statement.startswith('INSERT INTO jobbie_legacy_records'):
                raise RuntimeError('interrupted')
            return db.execute(statement, *args)
        def commit(self): return db.commit()
        def rollback(self): return db.rollback()
    with pytest.raises(RuntimeError):
        migrate(FailingConnection(), source)
    assert read_migrated(db) is None
    assert migrate(db, source) == 'imported'
    assert read_migrated(db) == ledger()


def test_invalid_or_missing_source_never_initializes_destination(tmp_path):
    db = sqlite3.connect(':memory:')
    source = tmp_path / 'ledger.json'
    with pytest.raises(FileNotFoundError):
        migrate(db, source)
    source.write_text('{')
    with pytest.raises(ValueError):
        migrate(db, source)
    assert read_migrated(db) is None


def test_destination_corruption_is_detected_without_overwrite(tmp_path):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(ledger()))
    db = sqlite3.connect(':memory:')
    migrate(db, source)
    db.execute("UPDATE jobbie_legacy_records SET value='null' WHERE path=?", ('["version"]',))
    db.commit()
    with pytest.raises(MigrationConflict):
        migrate(db, source)
    assert db.execute('SELECT value FROM jobbie_legacy_records WHERE path=?', ('["version"]',)).fetchone()[0] == 'null'


def test_source_change_during_import_rolls_back(tmp_path):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(ledger()))
    db = sqlite3.connect(':memory:')
    class ChangingConnection:
        changed = False
        def execute(self, statement, *args):
            result = db.execute(statement, *args)
            if statement.startswith('INSERT INTO jobbie_legacy_records') and not self.changed:
                self.changed = True
                source.write_text(json.dumps({'version': 2}))
            return result
        def commit(self): return db.commit()
        def rollback(self): return db.rollback()
    with pytest.raises(MigrationConflict):
        migrate(ChangingConnection(), source)
    assert read_migrated(db) is None


def test_import_batches_large_ledgers(tmp_path):
    source = tmp_path / 'ledger.json'
    state = ledger()
    state['extra_future_data'] = {str(i): i for i in range(450)}
    source.write_text(json.dumps(state))
    db = sqlite3.connect(':memory:')
    class CountingConnection:
        inserts = 0
        def execute(self, statement, *args):
            if statement.startswith('INSERT INTO jobbie_legacy_records'):
                self.inserts += 1
            return db.execute(statement, *args)
        def commit(self): return db.commit()
        def rollback(self): return db.rollback()
    wrapped = CountingConnection()
    migrate(wrapped, source)
    assert wrapped.inserts <= 6
    assert read_migrated(db) == state


def test_remote_connection_uses_explicit_engine_and_credentials(monkeypatch):
    from types import SimpleNamespace
    from src.turso_migration import connect_remote
    calls = []
    sentinel = object()
    def connect(*args, **kwargs):
        calls.append((args, kwargs))
        return sentinel
    monkeypatch.setattr('src.turso_migration.importlib.import_module', lambda _: SimpleNamespace(connect=connect))
    assert connect_remote('turso', 'turso://example.invalid', 'fake-token') is sentinel
    assert calls == [(('turso://example.invalid',), {'auth_token': 'fake-token'})]
    calls.clear()
    assert connect_remote('libsql', 'libsql://example.invalid', 'fake-token') is sentinel
    assert calls == [((), {'database': 'libsql://example.invalid', 'auth_token': 'fake-token'})]
    with pytest.raises(ValueError):
        connect_remote('unknown', 'url', 'token')
    with pytest.raises(ValueError):
        connect_remote('turso', '', '')


@pytest.mark.parametrize('state', [
    {'version': 2, 'freshness_evidence': {}},
    {'version': 2, 'companies': {}, 'freshness_evidence': {}},
    {'version': 2, 'companies': {}, 'freshness_evidence': {'sources': {}}},
])
def test_rejects_incomplete_runtime_containers(tmp_path, state):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(state))
    db = sqlite3.connect(':memory:')
    with pytest.raises(ValueError):
        migrate(db, source)
    assert read_migrated(db) is None


def test_reconciliation_rejects_type_change_even_if_destination_hash_was_updated(tmp_path):
    import hashlib
    source = tmp_path / 'ledger.json'
    state = ledger()
    state['marker'] = 1
    source.write_text(json.dumps(state))
    db = sqlite3.connect(':memory:')
    migrate(db, source)
    altered = dict(state, marker=True)
    canonical = json.dumps(altered, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    db.execute('UPDATE jobbie_legacy_records SET value=? WHERE path=?', ('true', '["marker"]'))
    db.execute('UPDATE jobbie_legacy_import SET content_hash=? WHERE id=1', (hashlib.sha256(canonical.encode()).hexdigest(),))
    db.commit()
    with pytest.raises(MigrationConflict):
        migrate(db, source)
    assert db.execute('SELECT value FROM jobbie_legacy_records WHERE path=?', ('["marker"]',)).fetchone()[0] == 'true'


def test_repeat_import_detects_source_change_before_reconciliation_returns(tmp_path):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(ledger()))
    db = sqlite3.connect(':memory:')
    migrate(db, source)
    class ChangingConnection:
        def execute(self, statement, *args):
            result = db.execute(statement, *args)
            if statement.startswith('SELECT source_hash, content_hash FROM'):
                source.write_text(json.dumps(dict(ledger(), marker=1)))
            return result
    with pytest.raises(MigrationConflict):
        migrate(ChangingConnection(), source)


@pytest.mark.parametrize('freshness', [
    {'sources': {}, 'jobs': {'https://example.test/job': 'bad'}},
    {'sources': {}, 'jobs': {'https://example.test/job': None}},
    {'sources': {'s': 'bad'}, 'jobs': {}},
    {'sources': {'s': {'urls': [{}]}}, 'jobs': {}},
    {'sources': {'s': {'urls': 'bad'}}, 'jobs': {}},
])
def test_rejects_malformed_nested_freshness_without_writes(tmp_path, freshness):
    source = tmp_path / 'ledger.json'
    source.write_text(json.dumps(dict(ledger(), freshness_evidence=freshness)))
    original = source.read_bytes()
    db = sqlite3.connect(':memory:')
    with pytest.raises(ValueError):
        migrate(db, source)
    assert read_migrated(db) is None
    assert source.read_bytes() == original
