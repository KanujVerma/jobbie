"""Recovery from interrupted empty-target schema preparation."""
import sqlite3

import pytest

libsql = pytest.importorskip('libsql')
from src.atomic_state_prototype import _SCHEMA_DDL
from src.remote_atomic_import import _require_empty_schema


def test_resume_recognizes_and_completes_exact_empty_prefix(tmp_path, monkeypatch):
    from src.turso_runtime import resume_empty_turso_preparation
    path = tmp_path / 'partial.db'; db = sqlite3.connect(path, isolation_level=None)
    for statement in _SCHEMA_DDL[:4]: db.execute(statement)
    db.close()
    connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: connect(str(path), isolation_level=None))
    store = resume_empty_turso_preparation('libsql://example.turso.io', 'synthetic', writers_stopped=True)
    _require_empty_schema(store.db)
    store.db.close()


def test_explicit_resume_imports_representative_history_and_recovers_lock(tmp_path, monkeypatch, capsys):
    import json
    import main
    from types import SimpleNamespace
    from src.atomic_state_prototype import AtomicState
    from src.database_state import StateBusy

    state = {'version': 2,
             'companies': {'Acme': {'seen_jobs': {'job-1': {'alerted': True},
                                                   'job-2': {'alerted': False}}}},
             'alerted_urls': {'https://example.test/job-1': {'company': 'Acme', 'job_id': 'job-1'}},
             'delivery_attempts': {'https://example.test/job-2': {'status': 'uncertain',
                 'created_at': '2026-01-01T00:00:00+00:00'}},
             'freshness_evidence': {'sources': {'Acme': {'urls': ['https://example.test/job-1']}},
                                    'jobs': {'https://example.test/job-1': {'known_stale': True}}},
             'provider_requests_pending': {'example.test': True}}
    source = tmp_path / 'history.json'; source.write_text(json.dumps(state)); before = source.read_bytes()
    path = tmp_path / 'partial.db'; db = sqlite3.connect(path, isolation_level=None)
    for statement in _SCHEMA_DDL[:3]: db.execute(statement)
    db.close()
    connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic'); token.chmod(0o600)
    args = SimpleNamespace(source=str(source), database_turso_url='libsql://example.turso.io',
                           database_token_file=str(token), database_writers_stopped=True,
                           resume_empty_preparation=True, command='database-recovery', apply=False)
    assert main.cmd_database_import(args) == 0
    assert source.read_bytes() == before
    db = sqlite3.connect(path, isolation_level=None); store = AtomicState(db)
    assert store.load() == (state, 0)
    with pytest.raises(StateBusy): store.acquire()
    db.close()
    assert main.cmd_database_recovery(args) == 0
    assert 'matches' in capsys.readouterr().out.lower()
    args.apply = True
    assert main.cmd_database_recovery(args) == 0
    db = sqlite3.connect(path, isolation_level=None); store = AtomicState(db)
    store.acquire(); assert store.load() == (state, 0); store.release(); db.close()


@pytest.mark.parametrize('stage', range(len(_SCHEMA_DDL)))
def test_lost_schema_reply_can_be_inspected_and_resumed_without_reset(tmp_path, monkeypatch, stage):
    from src.database_state import StateOutcomeUnknown
    from src.turso_runtime import resume_empty_turso_preparation
    path = tmp_path / 'partial.db'; db = sqlite3.connect(path, isolation_level=None)
    for statement in _SCHEMA_DDL[:stage]: db.execute(statement)
    db.close()
    native_connect, native_type = libsql.connect, libsql.Connection
    class LostReply:
        def __init__(self): self.db = native_connect(str(path), isolation_level=None)
        @property
        def isolation_level(self): return self.db.isolation_level
        @property
        def in_transaction(self): return self.db.in_transaction
        def execute(self, sql, *args):
            result = self.db.execute(sql, *args)
            if sql == _SCHEMA_DDL[stage]: raise OSError('lost schema response')
            return result
        def close(self): self.db.close()
    monkeypatch.setattr(libsql, 'Connection', LostReply)
    monkeypatch.setattr(libsql, 'connect', lambda **_: LostReply())
    with pytest.raises(StateOutcomeUnknown):
        resume_empty_turso_preparation('libsql://example.turso.io', 'synthetic', writers_stopped=True)
    monkeypatch.setattr(libsql, 'Connection', native_type)
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    store = resume_empty_turso_preparation('libsql://example.turso.io', 'synthetic', writers_stopped=True)
    _require_empty_schema(store.db); store.db.close()


@pytest.mark.parametrize('kind', ['unexpected-table', 'unexpected-trigger', 'wrong-definition', 'missing-prefix', 'existing-row'])
def test_resume_refuses_unexpected_or_nonempty_destination_without_changes(tmp_path, monkeypatch, kind):
    from src.database_state import StateConflict
    from src.turso_runtime import resume_empty_turso_preparation
    path = tmp_path / 'unsafe.db'; db = sqlite3.connect(path, isolation_level=None)
    if kind == 'wrong-definition':
        db.execute('CREATE TABLE atomic_state (id INTEGER PRIMARY KEY)')
    elif kind == 'missing-prefix':
        db.execute(_SCHEMA_DDL[0]); db.execute(_SCHEMA_DDL[4])
    else:
        for statement in _SCHEMA_DDL[:4]: db.execute(statement)
        if kind == 'unexpected-table': db.execute('CREATE TABLE retained (value TEXT)')
        elif kind == 'unexpected-trigger':
            db.execute('CREATE TRIGGER retained AFTER INSERT ON atomic_identity BEGIN SELECT 1; END')
        else:
            db.execute("INSERT INTO atomic_identity VALUES ('synthetic', '{}')")
    before = list(db.iterdump()); db.close()
    connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: connect(str(path), isolation_level=None))
    with pytest.raises(StateConflict):
        resume_empty_turso_preparation('libsql://example.turso.io', 'synthetic', writers_stopped=True)
    db = sqlite3.connect(path, isolation_level=None)
    assert list(db.iterdump()) == before
    db.close()


def test_resume_requires_stopped_writers_before_connecting(monkeypatch):
    from src.turso_runtime import resume_empty_turso_preparation
    monkeypatch.setattr(libsql, 'connect', lambda **_: pytest.fail('must not connect'))
    with pytest.raises(ValueError):
        resume_empty_turso_preparation('libsql://example.turso.io', 'synthetic')


def test_representative_import_lost_reply_is_inspected_before_recovery(tmp_path, monkeypatch, capsys):
    import json
    import main
    from types import SimpleNamespace
    from src.atomic_state_prototype import AtomicState
    from src.database_state import StateBusy

    state = {'version': 2, 'companies': {'Acme': {'seen_jobs': {'id': {'alerted': True}}}},
             'alerted_urls': {'https://example.test/id': {'company': 'Acme', 'job_id': 'id'}},
             'delivery_attempts': {'https://example.test/pending': {'status': 'uncertain',
                 'created_at': '2026-01-01T00:00:00+00:00'}},
             'freshness_evidence': {'sources': {'Acme': {'urls': ['https://example.test/id']}},
                                    'jobs': {'https://example.test/id': {'known_stale': True}}}}
    source = tmp_path / 'history.json'; source.write_text(json.dumps(state)); before = source.read_bytes()
    token = tmp_path / 'token'; token.write_text('synthetic'); token.chmod(0o600)
    path = tmp_path / 'target.db'; sqlite3.connect(path).close()
    connect, native_type = libsql.connect, libsql.Connection
    class LostImportReply:
        def __init__(self): self.db = connect(str(path), isolation_level=None)
        @property
        def isolation_level(self): return self.db.isolation_level
        @property
        def in_transaction(self): return self.db.in_transaction
        def execute(self, sql, *args):
            result = self.db.execute(sql, *args)
            if sql.startswith('INSERT INTO atomic_state'):
                result.fetchall(); raise OSError('lost import response')
            return result
        def close(self): self.db.close()
    monkeypatch.setattr(libsql, 'Connection', LostImportReply)
    monkeypatch.setattr(libsql, 'connect', lambda **_: LostImportReply())
    args = SimpleNamespace(source=str(source), database_turso_url='libsql://example.turso.io',
                           database_token_file=str(token), database_writers_stopped=True,
                           command='database-recovery', apply=False)
    assert main.cmd_database_import(args) == 1
    assert source.read_bytes() == before
    monkeypatch.setattr(libsql, 'Connection', native_type)
    monkeypatch.setattr(libsql, 'connect', lambda **_: connect(str(path), isolation_level=None))
    db = sqlite3.connect(path, isolation_level=None); store = AtomicState(db)
    assert store.load() == (state, 0)
    with pytest.raises(StateBusy): store.acquire()
    db.close()
    assert main.cmd_database_recovery(args) == 0
    assert 'matches' in capsys.readouterr().out.lower()
    args.apply = True
    assert main.cmd_database_recovery(args) == 0
    db = sqlite3.connect(path, isolation_level=None); store = AtomicState(db)
    store.acquire(); assert store.load() == (state, 0); store.release(); db.close()
