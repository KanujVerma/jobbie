"""Tests for native libSQL state and scanner safety."""
import sqlite3
import pytest
libsql = pytest.importorskip('libsql')
from src.atomic_state_prototype import AtomicState
from src.database_state import StateBusy, StateConflict, StateOutcomeUnknown
from src.turso_atomic_lab import TursoLabState

def prepare(tmp_path):
    path = tmp_path / 'lab.db'
    state = {'version': 2, 'companies': {},
             'alerted_urls': {'https://example.test/old': {'job_id': 'old'}},
             'delivery_attempts': {'https://example.test/uncertain': {
                 'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}}}
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize(db, state); db.close()
    return path, state


def test_native_driver_uses_atomic_state_and_preserves_history(tmp_path):
    path, state = prepare(tmp_path)
    first = libsql.connect(str(path), isolation_level=None)
    second = libsql.connect(str(path), isolation_level=None)
    writer, other = TursoLabState(first), TursoLabState(second)
    writer.acquire()
    with pytest.raises(StateBusy): other.acquire()
    saved, revision = writer.load(); assert saved == state
    saved['alerted_urls']['https://example.test/new'] = {'job_id': 'new'}
    assert writer.save(saved, revision) == 1
    with pytest.raises(StateConflict): writer.save(saved, revision)
    assert other.identity('https://example.test/new') == {'job_id': 'new'}
    assert other.load()[0]['delivery_attempts'] == state['delivery_attempts']
    writer.release(); first.close(); second.close()


def test_native_driver_requires_explicit_autocommit(tmp_path):
    path, _ = prepare(tmp_path)
    db = libsql.connect(str(path))
    with pytest.raises(ValueError): TursoLabState(db)
    db.close()
    sqlite_db = sqlite3.connect(path, isolation_level=None)
    with pytest.raises(ValueError): TursoLabState(sqlite_db)
    sqlite_db.close()


def test_mocked_scanner_uses_native_adapter_and_preserves_legacy(tmp_path, monkeypatch):
    from tests.test_database_screening_integration import prepare
    main, source, original, _, sender, args, _, legacy_store, session, gate = prepare(tmp_path, monkeypatch)
    legacy_store.db.close(); path = tmp_path / 'native-runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native = libsql.connect(str(path), isolation_level=None); store = TursoLabState(native)
    sender.send_job_alert.return_value = True
    assert main.do_run(args, database=store, screening=gate()) == 0
    assert session.post.call_count == 1 and sender.send_job_alert.call_count == 1
    assert source.read_bytes() == original
    assert store.load()[0]['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    native.close()


@pytest.mark.parametrize('method', ['save_safety', 'save'])
def test_native_adapter_lost_safety_reply_poisoned_and_lock_retained(tmp_path, monkeypatch, method):
    path, state = prepare(tmp_path)
    native = libsql.connect(str(path), isolation_level=None); native_type = libsql.Connection
    class LostReply:
        isolation_level = None
        in_transaction = False
        lose = False
        def execute(self, sql, parameters=()):
            cursor = native.execute(sql, parameters)
            if self.lose and sql.startswith('UPDATE atomic_state SET revision=revision+1,safety='):
                cursor.fetchall(); raise OSError('synthetic lost reply')
            return cursor
        def close(self): native.close()
    monkeypatch.setattr(libsql, 'Connection', LostReply)
    wrapper = LostReply(); writer = TursoLabState(wrapper); writer.acquire()
    saved, revision = writer.load(); saved['provider_requests_pending'] = {'example.test': True}
    wrapper.lose = True
    with pytest.raises(StateOutcomeUnknown): getattr(writer, method)(saved, revision)
    with pytest.raises(StateOutcomeUnknown): writer.release()
    monkeypatch.setattr(libsql, 'Connection', native_type)
    check_db = libsql.connect(str(path), isolation_level=None); check = TursoLabState(check_db)
    with pytest.raises(StateBusy): check.acquire()
    assert check.load()[0]['provider_requests_pending'] == {'example.test': True}
    wrapper.close(); check_db.close()


@pytest.mark.parametrize('kind', ['delivery', 'identity'])
def test_native_adapter_lost_incremental_reply_retains_state_and_lock(tmp_path, monkeypatch, kind):
    path, _ = prepare(tmp_path)
    native = libsql.connect(str(path), isolation_level=None); native_type = libsql.Connection
    class LostReply:
        isolation_level = None
        in_transaction = False
        lose = False
        def execute(self, sql, parameters=()):
            cursor = native.execute(sql, parameters)
            if self.lose and 'delivery_delta=?' in sql:
                cursor.fetchall(); raise OSError('synthetic lost reply')
            return cursor
        def close(self): native.close()
    monkeypatch.setattr(libsql, 'Connection', LostReply)
    wrapper = LostReply(); writer = TursoLabState(wrapper); writer.acquire()
    saved, revision = writer.load()
    if kind == 'delivery':
        saved['delivery_attempts']['https://example.test/new'] = {
            'status': 'uncertain', 'created_at': '2026-01-02T00:00:00+00:00'}
    else:
        saved['alerted_urls']['https://example.test/new'] = {'job_id': 'new'}
    wrapper.lose = True
    with pytest.raises(StateOutcomeUnknown): writer.save(saved, revision)
    with pytest.raises(StateOutcomeUnknown): writer.release()
    monkeypatch.setattr(libsql, 'Connection', native_type)
    check_db = libsql.connect(str(path), isolation_level=None); check = TursoLabState(check_db)
    with pytest.raises(StateBusy): check.acquire()
    assert check.load() == (saved, revision + 1)
    checkpoint = check.recovery_checkpoint()
    check.recover_lock(**checkpoint, writers_stopped=True)
    check.acquire(); check.release()
    wrapper.close(); check_db.close()


def test_cli_never_falls_back_when_turso_token_is_supplied_without_test_selection():
    import main
    from contextlib import ExitStack
    from types import SimpleNamespace
    with ExitStack() as stack:
        with pytest.raises(ValueError):
            main._local_database(SimpleNamespace(database_token_file='/synthetic/token'), stack)


@pytest.mark.parametrize('adapter_behavior', ['propagate', 'swallow', 'replace', 'yield'])
def test_dry_run_stops_after_later_provider_safety_outcome_becomes_unknown(tmp_path, monkeypatch, caplog, adapter_behavior):
    from unittest.mock import MagicMock
    from src.config import Config
    from src.http import HTTPClient
    from tests.test_delivery_uncertainty import setup_run
    import main

    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    original = source.read_bytes(); path = tmp_path / 'atomic.db'
    class LostSafety(sqlite3.Connection):
        lose = False
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if self.lose and sql.startswith('UPDATE atomic_state SET revision=revision+1,safety='):
                cursor.fetchall(); raise OSError('synthetic lost safety reply')
            return cursor
    db = sqlite3.connect(path, isolation_level=None, factory=LostSafety)
    AtomicState.initialize_from_legacy(db, source); store = AtomicState(db)
    client = HTTPClient('test', max_retries=0); client.session.request = MagicMock()
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: client)
    seen = []; yielded = []
    class Adapter:
        complete_scan_evidence = True
        def __init__(self, name, config, http, **kwargs): self.name, self.http = name, http
        def fetch(self):
            seen.append(self.name)
            if self.name == 'Second':
                db.lose = True
                try:
                    self.http.get('https://example.test/jobs')
                except StateOutcomeUnknown:
                    if adapter_behavior == 'propagate': raise
                    if adapter_behavior == 'replace': raise RuntimeError('synthetic-private-marker')
                    if adapter_behavior == 'yield':
                        def values():
                            for i in range(2):
                                yielded.append(i)
                                yield item
                        return values()
            return iter(())
    cfg = Config(defaults={'state_path': str(source), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': name, 'adapter': 'stub', 'config': {}} for name in ('First', 'Second', 'Third')])
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    args.dry_run = True
    assert main.do_run(args, database=store) == 1
    assert store.unknown is True and seen == ['First', 'Second']
    if adapter_behavior == 'yield': assert yielded == [0]
    assert 'synthetic-private-marker' not in caplog.text
    client.session.request.assert_not_called(); sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original
    db.lose = False
    check_db = sqlite3.connect(path, isolation_level=None)
    with pytest.raises(StateBusy): AtomicState(check_db).acquire()
    db.close(); check_db.close()


def test_dry_run_stops_if_feed_collection_swallows_unknown_safety_write(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from src.config import Config
    from src.http import HTTPClient
    from tests.test_delivery_uncertainty import setup_run
    import main

    main, source, _, sender, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'atomic.db'; db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); store = AtomicState(db)
    client = HTTPClient('test', max_retries=0); client.session.request = MagicMock()
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: client)
    def fail_safety(*_args):
        store.unknown = True
        raise StateOutcomeUnknown('synthetic uncertain result')
    monkeypatch.setattr(store, 'save_safety', fail_safety)
    def feeds(_manifest, _state, *, http):
        try: http.get('https://example.test/feed')
        except StateOutcomeUnknown: pass
        return [], []
    monkeypatch.setattr(main, 'collect_feeds', feeds)
    cfg = Config(defaults={'state_path': str(source), 'public_feeds_manifest': 'synthetic'},
                 filters={}, companies=[{'name': 'Never', 'adapter': 'stub', 'config': {}}])
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': lambda *_args, **_kwargs: pytest.fail('must stop')})
    args.dry_run = True
    assert main.do_run(args, database=store) == 1
    client.session.request.assert_not_called(); sender.send_job_alert.assert_not_called()
    db.close()


def test_real_workday_detail_stops_scanner_on_unknown_safety_write(tmp_path, monkeypatch, caplog):
    from unittest.mock import MagicMock
    from src.adapters.workday import WorkdayAdapter
    from src.config import Config
    from src.http import HTTPClient
    from tests.test_delivery_uncertainty import setup_run
    from tests.test_workday_adapter import _make_posting, _page
    import main

    main, source, _, sender, args = setup_run(tmp_path, monkeypatch)
    original = source.read_bytes(); path = tmp_path / 'atomic.db'
    class LostDetailSafety(sqlite3.Connection):
        safety_writes = 0
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if sql.startswith('UPDATE atomic_state SET revision=revision+1,safety='):
                self.safety_writes += 1
                if self.safety_writes == 3:
                    cursor.fetchall(); raise OSError('synthetic-private-marker')
            return cursor
    db = sqlite3.connect(path, isolation_level=None, factory=LostDetailSafety)
    AtomicState.initialize_from_legacy(db, source); store = AtomicState(db)
    client = HTTPClient('test', max_retries=0)
    response = MagicMock(status_code=200); response.json.return_value = _page([_make_posting(1), _make_posting(2)], 2)
    client.session.request = MagicMock(return_value=response)
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: client)
    seen = []
    class EmptyAdapter:
        complete_scan_evidence = True
        def __init__(self, name, config, http, **kwargs): self.name = name
        def fetch(self): seen.append(self.name); return iter(())
    cfg = Config(defaults={'state_path': str(source), 'request_delay_seconds': [0, 0]}, filters={},
                 companies=[{'name': 'First', 'adapter': 'stub', 'config': {}},
                            {'name': 'Micron', 'adapter': 'workday', 'config': {
                                'base_url': 'https://example.test', 'tenant': 'micron', 'site': 'External'}},
                            {'name': 'After', 'adapter': 'stub', 'config': {}}])
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': EmptyAdapter, 'workday': WorkdayAdapter})
    args.dry_run = True
    with caplog.at_level('DEBUG'):
        assert main.do_run(args, database=store) == 1
    assert store.unknown is True and seen == ['First']
    assert client.session.request.call_count == 1
    sender.send_job_alert.assert_not_called()
    assert 'synthetic-private-marker' not in caplog.text and source.read_bytes() == original
    check_db = sqlite3.connect(path, isolation_level=None)
    with pytest.raises(StateBusy): AtomicState(check_db).acquire()
    db.close(); check_db.close()
