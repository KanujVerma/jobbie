import json
import sqlite3

import pytest

from src.turso_migration import migrate
from src.database_state import DatabaseState, StateBusy, StateConflict, StateOutcomeUnknown


def setup_db(tmp_path):
    source = tmp_path / 'legacy.json'
    state = {'version': 2, 'companies': {'Acme': {'seen_jobs': {'j1': {'alerted': True}}}},
             'alerted_urls': {'https://example.test/a': {'company': 'Acme', 'job_id': 'j1'}},
             'delivery_attempts': {'https://example.test/b': {'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}},
             'freshness_evidence': {'sources': {}, 'jobs': {}}, 'provider_rate_limit_until': {'example.test': 123}}
    source.write_text(json.dumps(state))
    path = tmp_path / 'db.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    return path, state


def test_import_is_exact_and_identity_lookup_indexed(tmp_path):
    path, original = setup_db(tmp_path)
    db = sqlite3.connect(path)
    store = DatabaseState(db)
    assert store.load()[0] == original
    assert store.identity('https://example.test/a') == original['alerted_urls']['https://example.test/a']
    plan = db.execute('EXPLAIN QUERY PLAN SELECT value FROM jobbie_identity WHERE url=?', ('x',)).fetchall()
    assert any('INDEX' in str(row).upper() for row in plan)


def test_only_one_writer_and_stale_state_cannot_replace_ack(tmp_path):
    path, _ = setup_db(tmp_path)
    a, b = DatabaseState(sqlite3.connect(path)), DatabaseState(sqlite3.connect(path))
    a.acquire()
    with pytest.raises(StateBusy):
        b.acquire()
    state, revision = a.load()
    state['alerted_urls']['https://example.test/new'] = {'company': 'Acme', 'job_id': 'j2'}
    a.save(state, revision)
    with pytest.raises(StateConflict):
        a.save({'version': 2, 'companies': {}}, revision)
    assert a.identity('https://example.test/new')['job_id'] == 'j2'
    a.release()
    b.acquire()
    assert b.load()[0]['alerted_urls']['https://example.test/new']['job_id'] == 'j2'


def test_crash_preserves_intent_and_lock_until_explicit_recovery(tmp_path):
    path, _ = setup_db(tmp_path)
    db = sqlite3.connect(path)
    a = DatabaseState(db)
    a.acquire()
    state, revision = a.load()
    state['delivery_attempts']['https://example.test/c'] = {'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}
    a.save(state, revision)
    db.close()
    b = DatabaseState(sqlite3.connect(path))
    assert b.load()[0]['delivery_attempts']['https://example.test/c']['status'] == 'uncertain'
    with pytest.raises(StateBusy):
        b.acquire()


def test_commit_failure_invalidates_writer_and_preserves_unknown_outcome(tmp_path):
    path, _ = setup_db(tmp_path)
    raw = sqlite3.connect(path)
    class LostReply:
        def __init__(self): self.fail = False
        def execute(self, *args): return raw.execute(*args)
        def commit(self):
            raw.commit()
            if self.fail: raise OSError('lost response')
        def rollback(self): return raw.rollback()
    db = LostReply()
    store = DatabaseState(db)
    store.acquire()
    state, revision = store.load()
    state['delivery_attempts']['https://example.test/c'] = {'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}
    db.fail = True
    with pytest.raises(StateOutcomeUnknown):
        store.save(state, revision)
    with pytest.raises(StateOutcomeUnknown):
        store.save(state, revision)
    check = DatabaseState(sqlite3.connect(path))
    assert check.load()[0]['delivery_attempts']['https://example.test/c']['status'] == 'uncertain'
    with pytest.raises(StateBusy):
        check.acquire()


def test_scanner_uses_database_for_intent_and_never_changes_json(tmp_path, monkeypatch):
    from tests.test_delivery_uncertainty import setup_run
    from src.notifier import DeliveryUncertain
    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    original = source.read_bytes()
    path = tmp_path / 'scanner.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    def uncertain(*args, **kwargs):
        other = DatabaseState(sqlite3.connect(path))
        assert other.load()[0]['delivery_attempts'][item.url]['status'] == 'uncertain'
        raise DeliveryUncertain('unknown')
    sender.send_job_alert.side_effect = uncertain
    assert main.do_run(args, database=store) == 0
    assert source.read_bytes() == original
    assert DatabaseState(sqlite3.connect(path)).load()[0]['delivery_attempts'][item.url]['status'] == 'uncertain'
    assert main.do_run(args, database=store) == 0
    assert sender.send_job_alert.call_count == 1


def test_initialization_commit_lost_reply_can_be_reconciled_without_overwrite(tmp_path):
    source = tmp_path / 'legacy.json'
    source.write_text(json.dumps({'version': 2, 'companies': {}, 'alerted_urls': {}}))
    path = tmp_path / 'db.sqlite'
    raw = sqlite3.connect(path)
    migrate(raw, source)
    class LostReply:
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): return raw.rollback()
        def commit(self):
            raw.commit()
            raise OSError('reply lost')
    with pytest.raises(StateOutcomeUnknown):
        DatabaseState.initialize(LostReply())
    other = sqlite3.connect(path)
    assert DatabaseState.initialize(other) == 'already_initialized'
    assert DatabaseState(other).load()[0] == json.loads(source.read_text())


def test_health_command_can_read_database_snapshot(tmp_path, capsys):
    import main
    from types import SimpleNamespace
    path, _ = setup_db(tmp_path)
    store = DatabaseState(sqlite3.connect(path))
    args = SimpleNamespace(config='unused', format='json')
    assert main.cmd_health(args, database=store) == 0
    assert isinstance(json.loads(capsys.readouterr().out), dict)


def test_simultaneous_connections_cannot_both_acquire_in_sqlite(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    path, _ = setup_db(tmp_path)
    barrier = Barrier(2)
    def acquire():
        db = sqlite3.connect(path, timeout=1)
        store = DatabaseState(db)
        barrier.wait(timeout=3)
        try:
            store.acquire()
            return 'acquired'
        except (StateBusy, sqlite3.OperationalError, sqlite3.IntegrityError):
            return 'blocked'
        finally:
            db.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: acquire(), range(2)))
    assert sorted(outcomes) == ['acquired', 'blocked']
    with pytest.raises(StateBusy):
        DatabaseState(sqlite3.connect(path)).acquire()


def test_failed_identity_update_rolls_back_snapshot_and_index(tmp_path):
    path, original = setup_db(tmp_path)
    raw = sqlite3.connect(path)
    class FailIndex:
        fail = False
        def execute(self, sql, *args):
            if self.fail and sql.startswith('INSERT INTO jobbie_identity'):
                raise OSError('interrupted')
            return raw.execute(sql, *args)
        def commit(self): return raw.commit()
        def rollback(self): return raw.rollback()
    db = FailIndex()
    store = DatabaseState(db)
    store.acquire()
    state, rev = store.load()
    state['alerted_urls']['https://example.test/new'] = {'company': 'Acme', 'job_id': 'j2'}
    db.fail = True
    with pytest.raises(OSError):
        store.save(state, rev)
    assert store.load() == (original, rev)
    assert store.identity('https://example.test/new') is None
    assert store.identity('https://example.test/a') == original['alerted_urls']['https://example.test/a']
    store.release()


def test_rollback_failure_poisons_writer_and_keeps_lock(tmp_path):
    path, _ = setup_db(tmp_path)
    raw = sqlite3.connect(path)
    class FailedRollback:
        fail = False
        def execute(self, sql, *args):
            if self.fail and sql.startswith('INSERT INTO jobbie_identity'):
                raise OSError('write failed')
            return raw.execute(sql, *args)
        def commit(self): return raw.commit()
        def rollback(self):
            if self.fail: raise OSError('rollback outcome unknown')
            return raw.rollback()
    db = FailedRollback()
    store = DatabaseState(db)
    store.acquire()
    state, rev = store.load()
    state['alerted_urls']['https://example.test/new'] = {'job_id': 'new'}
    db.fail = True
    with pytest.raises(StateOutcomeUnknown):
        store.save(state, rev)
    with pytest.raises(StateOutcomeUnknown):
        store.release()
    raw.close()
    with pytest.raises(StateBusy):
        DatabaseState(sqlite3.connect(path)).acquire()


def test_scanner_database_dry_run_saves_only_provider_safety_state(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import requests
    import main
    from src.config import Config
    from src.http import HTTPClient
    from src.storage import _empty_state

    source = tmp_path / 'legacy.json'
    before = _empty_state()
    source.write_text(json.dumps(before))
    original = source.read_bytes()
    path = tmp_path / 'dry.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    cfg = Config(defaults={'state_path': str(source), 'request_delay_seconds': [0, 0]},
                 filters={}, companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    response = requests.Response()
    response.status_code = 429
    response.url = 'https://example.test/jobs'
    response.headers['Retry-After'] = '3600'
    client = HTTPClient('test', max_retries=0)
    client.session.request = MagicMock(return_value=response)
    class Adapter:
        def __init__(self, name, config, http, **kwargs): self.http = http
        def fetch(self):
            self.http.get('https://example.test/jobs')
            return []
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: client)
    monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)
    args = SimpleNamespace(config='unused', dry_run=True)
    main.do_run(args, database=store)
    after, _ = store.load()
    assert after.pop('provider_rate_limit_until')['example.test'] > 0
    assert after == before
    assert source.read_bytes() == original
    main.do_run(args, database=store)
    client.session.request.assert_called_once()


@pytest.mark.parametrize('phase,commit_before_error', [
    ('intent', False), ('intent', True), ('ack', False), ('ack', True),
])
def test_scanner_ambiguous_database_commit_stops_delivery_and_retains_lock(
        tmp_path, monkeypatch, phase, commit_before_error):
    from tests.test_delivery_uncertainty import setup_run
    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'scanner.sqlite'
    raw = sqlite3.connect(path)
    migrate(raw, source)
    DatabaseState.initialize(raw)
    class LostCommit:
        fail_next = False
        def execute(self, sql, *params):
            if sql.startswith('UPDATE jobbie_state SET'):
                value = json.loads(params[0][1])
                pending = item.url in value.get('delivery_attempts', {})
                ack = item.url in value.get('alerted_urls', {})
                if (phase == 'intent' and pending) or (phase == 'ack' and ack):
                    self.fail_next = True
            return raw.execute(sql, *params)
        def commit(self):
            if self.fail_next:
                if commit_before_error:
                    raw.commit()
                raise OSError('simulated lost response')
            raw.commit()
        def rollback(self): return raw.rollback()
    store = DatabaseState(LostCommit())
    sender.send_job_alert.return_value = True
    assert main.do_run(args, database=store) == 1
    assert store.unknown
    assert sender.send_job_alert.call_count == (0 if phase == 'intent' else 1)
    raw.close()  # discard any uncommitted local transaction, like a lost process
    other = DatabaseState(sqlite3.connect(path))
    state, _ = other.load()
    assert (item.url in state.get('delivery_attempts', {})) == (
        (phase == 'intent' and commit_before_error) or (phase == 'ack' and not commit_before_error))
    assert (item.url in state.get('alerted_urls', {})) == (phase == 'ack' and commit_before_error)
    assert main.do_run(args, database=other) == 1
    assert sender.send_job_alert.call_count == (0 if phase == 'intent' else 1)


def test_scanner_database_dry_run_interruption_keeps_provider_blocker(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    import main
    from src.config import Config
    from src.http import HTTPClient
    from src.storage import _empty_state
    source = tmp_path / 'legacy.json'
    source.write_text(json.dumps(_empty_state()))
    path = tmp_path / 'dry.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    cfg = Config(defaults={'state_path': str(source), 'request_delay_seconds': [0, 0]},
                 filters={}, companies=[{'name': 'Acme', 'adapter': 'stub', 'config': {}}])
    client = HTTPClient('test', max_retries=0)
    client.session.request = MagicMock(side_effect=SystemExit('simulated interruption'))
    class Adapter:
        def __init__(self, name, config, http, **kwargs): self.http = http
        def fetch(self):
            self.http.get('https://example.test/jobs')
            return []
    monkeypatch.setattr(main, 'load_config', lambda _: cfg)
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': Adapter})
    monkeypatch.setattr(main, 'HTTPClient', lambda **_: client)
    monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)
    args = SimpleNamespace(config='unused', dry_run=True)
    with pytest.raises(SystemExit):
        main.do_run(args, database=store)
    assert store.load()[0]['provider_requests_pending'] == {'example.test': True}
    assert main.do_run(args, database=store) == 1
    client.session.request.assert_called_once()


@pytest.mark.parametrize('phase,commit_before_error', [
    ('pending', False), ('pending', True), ('finish', False), ('finish', True),
])
def test_real_notifier_database_callback_commit_failure_stops_retries(
        tmp_path, monkeypatch, phase, commit_before_error):
    from unittest.mock import MagicMock
    from tests.test_delivery_uncertainty import setup_run
    import src.notifier as notifier_module
    main, source, item, _, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'notifier.sqlite'
    raw = sqlite3.connect(path)
    migrate(raw, source)
    DatabaseState.initialize(raw)
    class LostCallbackCommit:
        fail_next = False
        saw_pending = False
        def execute(self, sql, *params):
            if sql.startswith('INSERT INTO jobbie_safety') and params[0][0] == 'discord_request_pending':
                value = json.loads(params[0][1])
                pending = value['present'] and value['value'] is True
                if pending:
                    self.saw_pending = True
                if (phase == 'pending' and pending) or (phase == 'finish' and self.saw_pending and not pending):
                    self.fail_next = True
            return raw.execute(sql, *params)
        def commit(self):
            if self.fail_next:
                if commit_before_error:
                    raw.commit()
                raise OSError('simulated lost response')
            raw.commit()
        def rollback(self): return raw.rollback()
    store = DatabaseState(LostCallbackCommit())
    monkeypatch.setattr(main, 'Notifier', notifier_module.Notifier)
    post = MagicMock(return_value=MagicMock(status_code=200, ok=True))
    post.return_value.json.return_value = {"id": "12345"}
    monkeypatch.setattr(notifier_module.requests, 'post', post)
    assert main.do_run(args, database=store) == 1
    assert store.unknown
    assert post.call_count == (0 if phase == 'pending' else 1)
    raw.close()
    other = DatabaseState(sqlite3.connect(path))
    saved, _ = other.load()
    assert saved['delivery_attempts'][item.url]['status'] == 'uncertain'
    assert ('discord_request_pending' in saved) == (
        (phase == 'pending' and commit_before_error) or (phase == 'finish' and not commit_before_error))
    assert item.url not in saved.get('alerted_urls', {})
    assert main.do_run(args, database=other) == 1
    assert post.call_count == (0 if phase == 'pending' else 1)


def test_real_notifier_timeout_leaves_database_delivery_and_request_uncertain(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from tests.test_delivery_uncertainty import setup_run
    import requests
    import src.notifier as notifier_module
    main, source, item, _, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'timeout.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    monkeypatch.setattr(main, 'Notifier', notifier_module.Notifier)
    post = MagicMock(side_effect=requests.Timeout('simulated timeout'))
    monkeypatch.setattr(notifier_module.requests, 'post', post)
    main.do_run(args, database=store)
    state, _ = store.load()
    assert state['delivery_attempts'][item.url]['status'] == 'uncertain'
    assert state['discord_request_pending'] is True
    assert item.url not in state.get('alerted_urls', {})
    main.do_run(args, database=store)
    post.assert_called_once()


def test_database_dry_run_does_not_send_an_eligible_alert(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from tests.test_delivery_uncertainty import setup_run
    import src.notifier as notifier_module
    main, source, item, _, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'dry-alert.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    monkeypatch.setattr(main, 'Notifier', notifier_module.Notifier)
    post = MagicMock(return_value=MagicMock(status_code=200, ok=True))
    post.return_value.json.return_value = {"id": "12345"}
    monkeypatch.setattr(notifier_module.requests, 'post', post)
    before, _ = store.load()
    args.dry_run = True
    assert main.do_run(args, database=store) == 0
    post.assert_not_called()
    state, _ = store.load()
    assert state == before
    assert item.url not in state.get('delivery_attempts', {})
    assert item.url not in state.get('alerted_urls', {})
    # Positive control: the same job is eligible when delivery is enabled.
    args.dry_run = False
    assert main.do_run(args, database=store) == 0
    post.assert_called_once()
    assert item.url in store.load()[0]['alerted_urls']


def test_real_notifier_database_429_persists_cooldown_before_retry(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from tests.test_delivery_uncertainty import setup_run
    import src.notifier as notifier_module
    main, source, item, _, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'cooldown.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    monkeypatch.setattr(main, 'Notifier', notifier_module.Notifier)
    def rate_limit(*args, **kwargs):
        observer = DatabaseState(sqlite3.connect(path))
        state, _ = observer.load()
        assert state['discord_request_pending'] is True
        assert state['delivery_attempts'][item.url]['status'] == 'uncertain'
        observer.db.close()
        return MagicMock(status_code=429, ok=False, headers={'retry-after': '3600'},
                         json=MagicMock(return_value={}))
    post = MagicMock(side_effect=rate_limit)
    monkeypatch.setattr(notifier_module.requests, 'post', post)
    main.do_run(args, database=store)
    state, _ = store.load()
    assert state['discord_rate_limit_until'] > notifier_module.time.time() + 3500
    assert 'discord_request_pending' not in state
    assert item.url not in state.get('alerted_urls', {})
    main.do_run(args, database=store)
    post.assert_called_once()


def test_safety_checkpoint_does_not_rewrite_snapshot_or_identity(tmp_path):
    path, original = setup_db(tmp_path)
    db = sqlite3.connect(path)
    store = DatabaseState(db)
    store.acquire()
    state, revision = store.load()
    db.execute('CREATE TRIGGER guard_state BEFORE UPDATE ON jobbie_state BEGIN SELECT RAISE(FAIL, "snapshot rewritten"); END')
    db.execute('CREATE TRIGGER guard_identity_delete BEFORE DELETE ON jobbie_identity BEGIN SELECT RAISE(FAIL, "identity rewritten"); END')
    db.commit()
    state['provider_requests_pending'] = {'example.test': True}
    new_revision = store.save_safety(state, revision)
    loaded, current = store.load()
    assert current == new_revision == revision + 1
    assert loaded['provider_requests_pending'] == {'example.test': True}
    assert loaded['alerted_urls'] == original['alerted_urls']
    store.release()


def test_recovery_requires_exact_observed_lock_and_never_replaces_state(tmp_path):
    path, _ = setup_db(tmp_path)
    old = DatabaseState(sqlite3.connect(path))
    old.acquire()
    state, revision = old.load()
    state['alerted_urls']['https://example.test/later'] = {'job_id': 'later'}
    state['delivery_attempts']['https://example.test/unknown'] = {'status': 'uncertain'}
    old.save(state, revision)
    old.db.close()
    recovery = DatabaseState(sqlite3.connect(path))
    checkpoint = recovery.recovery_checkpoint()
    with pytest.raises(StateConflict):
        recovery.recover_lock(checkpoint['token'], checkpoint['revision'] - 1, checkpoint['digest'], writers_stopped=True)
    recovery.recover_lock(checkpoint['token'], checkpoint['revision'], checkpoint['digest'], writers_stopped=True)
    recovery.acquire()
    recovered, _ = recovery.load()
    assert recovered['alerted_urls']['https://example.test/later']['job_id'] == 'later'
    assert recovered['delivery_attempts']['https://example.test/unknown']['status'] == 'uncertain'
    recovery.release()


def test_cli_health_selects_existing_local_database_without_json_fallback(tmp_path, capsys):
    import main
    from types import SimpleNamespace
    path, _ = setup_db(tmp_path)
    args = SimpleNamespace(config='missing.yml', format='json', database_sqlite=str(path), database_writers_stopped=True)
    assert main.cmd_health(args) == 0
    assert isinstance(json.loads(capsys.readouterr().out), dict)
    args.database_sqlite = str(tmp_path / 'missing.sqlite')
    assert main.cmd_health(args) == 1
    assert not (tmp_path / 'missing.sqlite').exists()


def test_recovery_rejects_checkpoint_if_later_safety_state_changed(tmp_path):
    path, _ = setup_db(tmp_path)
    writer = DatabaseState(sqlite3.connect(path))
    writer.acquire()
    recovery = DatabaseState(sqlite3.connect(path))
    checkpoint = recovery.recovery_checkpoint()
    state, revision = writer.load()
    state['discord_request_pending'] = True
    writer.save_safety(state, revision)
    with pytest.raises(StateConflict):
        recovery.recover_lock(**checkpoint, writers_stopped=True)
    with pytest.raises(StateConflict):
        recovery.recover_lock(**recovery.recovery_checkpoint())
    assert recovery.load()[0]['discord_request_pending'] is True
    writer.release()


def test_selected_scanner_uses_index_and_preserves_legacy_file(tmp_path, monkeypatch):
    from tests.test_delivery_uncertainty import setup_run
    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    original = source.read_bytes()
    path = tmp_path / 'scanner-selected.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    store = DatabaseState(db)
    store.acquire()
    state, revision = store.load()
    from src.storage import normalize_url
    state.setdefault('alerted_urls', {})[normalize_url(item.url)] = {'job_id': item.id}
    store.save(state, revision)
    store.release()
    db.close()
    calls = []
    old_identity = DatabaseState.identity
    def identity(self, url):
        calls.append(url)
        return old_identity(self, url)
    monkeypatch.setattr(DatabaseState, 'identity', identity)
    args.database_sqlite = str(path)
    args.database_writers_stopped = True
    assert main.cmd_run(args) == 0
    assert normalize_url(item.url) in calls
    sender.send_job_alert.assert_not_called()
    assert source.read_bytes() == original


def test_database_selector_refuses_missing_attestation_and_empty_path(tmp_path):
    import main
    from contextlib import ExitStack
    from types import SimpleNamespace
    path, _ = setup_db(tmp_path)
    with ExitStack() as stack:
        with pytest.raises(ValueError):
            main._local_database(SimpleNamespace(database_sqlite=str(path)), stack)
        with pytest.raises(ValueError):
            main._local_database(SimpleNamespace(database_sqlite='', database_writers_stopped=True), stack)


def test_corrupt_safety_overlay_fails_closed(tmp_path):
    path, _ = setup_db(tmp_path)
    db = sqlite3.connect(path)
    store = DatabaseState(db)
    store.acquire()
    state, revision = store.load()
    state['discord_request_pending'] = True
    store.save_safety(state, revision)
    db.execute("UPDATE jobbie_safety SET value=? WHERE key='discord_request_pending'", ('{"present":false,"value":null}',))
    db.commit()
    with pytest.raises(StateConflict):
        store.load()


@pytest.mark.parametrize('commit_before_error', [False, True])
def test_recovery_after_ambiguous_ack_never_repeats_delivery(tmp_path, monkeypatch, commit_before_error):
    from tests.test_delivery_uncertainty import setup_run
    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'ambiguous-ack.sqlite'
    raw = sqlite3.connect(path)
    migrate(raw, source)
    DatabaseState.initialize(raw)
    class LostAck:
        fail_next = False
        def execute(self, sql, *params):
            if sql.startswith('UPDATE jobbie_state SET'):
                payload = json.loads(params[0][1])
                if item.url in payload.get('alerted_urls', {}):
                    self.fail_next = True
            return raw.execute(sql, *params)
        def commit(self):
            if self.fail_next:
                if commit_before_error:
                    raw.commit()
                raise OSError('lost commit response')
            raw.commit()
        def rollback(self): return raw.rollback()
    assert main.do_run(args, database=DatabaseState(LostAck())) == 1
    assert sender.send_job_alert.call_count == 1
    raw.close()
    db = sqlite3.connect(path)
    recovery = DatabaseState(db)
    checkpoint = recovery.recovery_checkpoint()
    recovery.recover_lock(**checkpoint, writers_stopped=True)
    assert main.do_run(args, database=recovery) == 0
    assert sender.send_job_alert.call_count == 1
    state, _ = recovery.load()
    assert item.url in state['alerted_urls'] or item.url in state['delivery_attempts']


def test_daemon_runs_selected_database_and_preserves_json(tmp_path, monkeypatch):
    from tests.test_delivery_uncertainty import setup_run
    main, source, _, _, args = setup_run(tmp_path, monkeypatch)
    original = source.read_bytes()
    path = tmp_path / 'daemon.sqlite'
    db = sqlite3.connect(path)
    migrate(db, source)
    DatabaseState.initialize(db)
    db.close()
    args.database_sqlite = str(path)
    args.database_writers_stopped = True
    results = []
    monkeypatch.setattr(main, 'run_loop', lambda fn, interval_minutes: results.append(fn()))
    assert main.cmd_daemon(args) == 0
    assert results == [None]  # run_fn intentionally discards the scanner's exit code
    assert source.read_bytes() == original
    assert DatabaseState(sqlite3.connect(path)).load()[0].get('last_heartbeat')


def test_losing_safety_table_after_upgrade_never_unblocks_requests(tmp_path):
    path, _ = setup_db(tmp_path)
    db = sqlite3.connect(path)
    store = DatabaseState(db)
    store.acquire()
    state, revision = store.load()
    state['discord_request_pending'] = True
    store.save_safety(state, revision)
    db.execute('DROP TABLE jobbie_safety')
    db.commit()
    with pytest.raises(StateConflict):
        store.load()


@pytest.mark.parametrize('operation', ['save_safety', 'save'])
def test_stale_state_cannot_overwrite_newer_safety_checkpoint(tmp_path, operation):
    path, _ = setup_db(tmp_path)
    store = DatabaseState(sqlite3.connect(path))
    store.acquire()
    fresh, revision = store.load()
    stale, stale_revision = store.load()
    assert revision == stale_revision
    fresh['discord_request_pending'] = True
    store.save_safety(fresh, revision)
    with pytest.raises(StateConflict):
        getattr(store, operation)(stale, stale_revision)
    assert store.load()[0]['discord_request_pending'] is True
    store.release()


def test_load_rejects_snapshot_changed_during_read(tmp_path):
    path, _ = setup_db(tmp_path)
    writer = DatabaseState(sqlite3.connect(path))
    writer.acquire()
    state, revision = writer.load()
    observer_db = sqlite3.connect(path)
    class Interleaved:
        def execute(self, sql, *args):
            result = observer_db.execute(sql, *args)
            if sql.startswith('SELECT revision, payload, digest FROM jobbie_state'):
                class AfterFetch:
                    def fetchone(self):
                        row = result.fetchone()
                        state['discord_request_pending'] = True
                        writer.save_safety(state, revision)
                        return row
                return AfterFetch()
            return result
    observer = DatabaseState(Interleaved())
    with pytest.raises(StateConflict):
        observer.load()
    assert writer.load()[0]['discord_request_pending'] is True
    writer.release()


def test_missing_version_table_fails_closed(tmp_path):
    path, _ = setup_db(tmp_path)
    db = sqlite3.connect(path)
    store = DatabaseState(db)
    store.acquire()
    db.execute('DROP TABLE jobbie_version')
    db.commit()
    with pytest.raises(StateConflict):
        store.load()


def test_upgrade_existing_safety_overlay_preserves_pending_request(tmp_path):
    from src.database_state import _write_safety
    path, original = setup_db(tmp_path)
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE jobbie_safety (key TEXT PRIMARY KEY, value TEXT NOT NULL, digest TEXT NOT NULL)')
    original['discord_request_pending'] = True
    _write_safety(db, original)
    db.execute('ALTER TABLE jobbie_state ADD COLUMN safety_enabled INTEGER NOT NULL DEFAULT 1')
    db.commit()
    store = DatabaseState(db)
    store.acquire()
    loaded, revision = store.load()
    assert loaded['discord_request_pending'] is True
    assert revision == 0
    assert store.save_safety(loaded, revision) == 1
    store.release()


def test_native_driver_panic_during_commit_poison_writer_and_preserve_lock(tmp_path):
    panic = type('PanicException', (BaseException,), {'__module__': 'pyo3_runtime'})
    path, _ = setup_db(tmp_path)
    raw = sqlite3.connect(path)
    class PanicCommit:
        fail = False
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): return raw.rollback()
        def commit(self):
            raw.commit()
            if self.fail: raise panic('synthetic-secret')
    wrapper = PanicCommit(); store = DatabaseState(wrapper); store.acquire()
    state, revision = store.load()
    state['delivery_attempts']['https://example.test/new'] = {'status': 'uncertain',
        'created_at': '2026-01-01T00:00:00+00:00'}
    wrapper.fail = True
    with pytest.raises(StateOutcomeUnknown) as captured:
        store.save(state, revision)
    assert store.unknown and 'synthetic-secret' not in str(captured.value)
    with pytest.raises(StateOutcomeUnknown): store.release()
    raw.close()
    db = sqlite3.connect(path)
    with pytest.raises(StateBusy): DatabaseState(db).acquire()
    assert DatabaseState(db).load()[0]['delivery_attempts']['https://example.test/new']['status'] == 'uncertain'
    db.close()


def test_native_panic_during_transaction_poison_writer_without_rollback(tmp_path):
    panic = type('PanicException', (BaseException,), {'__module__': 'pyo3_runtime'})
    path, _ = setup_db(tmp_path); raw = sqlite3.connect(path)
    class PanicWrite:
        fail = False
        rollback_calls = 0
        def execute(self, sql, *args):
            if self.fail and sql.startswith('UPDATE jobbie_state SET'):
                raise panic('synthetic-secret')
            return raw.execute(sql, *args)
        def rollback(self): self.rollback_calls += 1; return raw.rollback()
        def commit(self): return raw.commit()
    wrapper = PanicWrite(); store = DatabaseState(wrapper); store.acquire()
    state, revision = store.load(); wrapper.fail = True
    with pytest.raises(StateOutcomeUnknown): store.save(state, revision)
    assert store.unknown and wrapper.rollback_calls == 0
    raw.close()
    db = sqlite3.connect(path)
    with pytest.raises(StateBusy): DatabaseState(db).acquire()
    db.close()


def test_native_panic_on_rollback_poison_writer(tmp_path):
    panic = type('PanicException', (BaseException,), {'__module__': 'pyo3_runtime'})
    path, _ = setup_db(tmp_path); raw = sqlite3.connect(path)
    class PanicRollback:
        fail = False
        def execute(self, sql, *args):
            if self.fail and sql.startswith('UPDATE jobbie_state SET'):
                raise OSError('synthetic write failure')
            return raw.execute(sql, *args)
        def rollback(self):
            if self.fail: raise panic('synthetic-secret')
            return raw.rollback()
        def commit(self): return raw.commit()
    wrapper = PanicRollback(); store = DatabaseState(wrapper); store.acquire()
    state, revision = store.load(); wrapper.fail = True
    with pytest.raises(StateOutcomeUnknown): store.save(state, revision)
    assert store.unknown
    raw.close()
    db = sqlite3.connect(path)
    with pytest.raises(StateBusy): DatabaseState(db).acquire()
    db.close()


def test_interrupt_during_commit_propagates_and_keeps_writer_locked(tmp_path):
    path, _ = setup_db(tmp_path); raw = sqlite3.connect(path)
    class InterruptedCommit:
        fail = False
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): return raw.rollback()
        def commit(self):
            raw.commit()
            if self.fail: raise KeyboardInterrupt()
    wrapper = InterruptedCommit(); store = DatabaseState(wrapper); store.acquire()
    state, revision = store.load(); wrapper.fail = True
    with pytest.raises(KeyboardInterrupt): store.save(state, revision)
    assert store.unknown
    with pytest.raises(StateOutcomeUnknown): store.release()
    raw.close()
    db = sqlite3.connect(path)
    with pytest.raises(StateBusy): DatabaseState(db).acquire()
    db.close()


def test_initialization_driver_panic_closes_and_requires_reconciliation(tmp_path):
    panic = type('PanicException', (BaseException,), {'__module__': 'pyo3_runtime'})
    source = tmp_path / 'source.json'
    source.write_text(json.dumps({'version': 2, 'companies': {}, 'alerted_urls': {}}))
    path = tmp_path / 'target.sqlite'; raw = sqlite3.connect(path); migrate(raw, source)
    class PanicInitialize:
        closed = False
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): return raw.rollback()
        def commit(self): raw.commit(); raise panic('synthetic-secret')
        def close(self): self.closed = True; raw.close()
    wrapper = PanicInitialize()
    with pytest.raises(StateOutcomeUnknown) as captured: DatabaseState.initialize(wrapper)
    assert wrapper.closed and 'synthetic-secret' not in str(captured.value)
    reopened = sqlite3.connect(path)
    assert DatabaseState.initialize(reopened) == 'already_initialized'
    reopened.close()


def test_native_panic_during_nested_snapshot_read_never_rolls_back_or_unlocks(tmp_path):
    panic = type('PanicException', (BaseException,), {'__module__': 'pyo3_runtime'})
    path, _ = setup_db(tmp_path); raw = sqlite3.connect(path)
    class PanicRead:
        fail = False
        rollback_calls = 0
        def execute(self, sql, *args):
            if self.fail and sql.startswith('SELECT revision FROM jobbie_version'):
                raise panic('synthetic-secret')
            return raw.execute(sql, *args)
        def rollback(self): self.rollback_calls += 1; return raw.rollback()
        def commit(self): return raw.commit()
    wrapper = PanicRead(); store = DatabaseState(wrapper); store.acquire()
    state, revision = store.load(); wrapper.fail = True
    with pytest.raises(StateOutcomeUnknown): store.save(state, revision)
    assert store.unknown and wrapper.rollback_calls == 0
    raw.close()
    db = sqlite3.connect(path)
    with pytest.raises(StateBusy): DatabaseState(db).acquire()
    db.close()


def test_initialization_lost_reply_retires_connection_before_reconciliation(tmp_path):
    source = tmp_path / 'source.json'
    source.write_text(json.dumps({'version': 2, 'companies': {}, 'alerted_urls': {}}))
    path = tmp_path / 'target.sqlite'; raw = sqlite3.connect(path); migrate(raw, source)
    class LostInitialize:
        closed = False
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): return raw.rollback()
        def commit(self): raw.commit(); raise OSError('synthetic-secret')
        def close(self): self.closed = True; raw.close()
    wrapper = LostInitialize()
    with pytest.raises(StateOutcomeUnknown) as captured: DatabaseState.initialize(wrapper)
    assert wrapper.closed and 'synthetic-secret' not in str(captured.value)
    reopened = sqlite3.connect(path)
    assert DatabaseState.initialize(reopened) == 'already_initialized'
    reopened.close()


def test_initialization_read_only_rollback_failure_is_not_retried(tmp_path):
    path, _ = setup_db(tmp_path)
    raw = sqlite3.connect(path)
    class LostRollback:
        calls = 0
        closed = False
        def execute(self, *args): return raw.execute(*args)
        def commit(self): return raw.commit()
        def rollback(self):
            self.calls += 1
            raw.rollback()
            raise OSError('synthetic lost rollback response')
        def close(self): self.closed = True; raw.close()
    wrapper = LostRollback()
    with pytest.raises(StateOutcomeUnknown): DatabaseState.initialize(wrapper)
    assert wrapper.calls == 1 and wrapper.closed
    reopened = sqlite3.connect(path)
    assert DatabaseState.initialize(reopened) == 'already_initialized'
    reopened.close()


@pytest.mark.parametrize('commit_before_panic', [False, True])
def test_ambiguous_release_requires_inspection_of_both_possible_lock_outcomes(tmp_path, commit_before_panic):
    panic = type('PanicException', (BaseException,), {'__module__': 'pyo3_runtime'})
    path, original = setup_db(tmp_path); raw = sqlite3.connect(path)
    class PanicRelease:
        fail = False
        def execute(self, *args): return raw.execute(*args)
        def rollback(self): return raw.rollback()
        def commit(self):
            if self.fail:
                if commit_before_panic: raw.commit()
                raise panic('synthetic-secret')
            raw.commit()
    wrapper = PanicRelease(); store = DatabaseState(wrapper); store.acquire(); wrapper.fail = True
    with pytest.raises(StateOutcomeUnknown): store.release()
    assert store.unknown
    raw.close()
    reopened = sqlite3.connect(path); recovery = DatabaseState(reopened)
    state, _ = recovery.load()
    assert state['alerted_urls'] == original['alerted_urls']
    if commit_before_panic:
        with pytest.raises(StateConflict, match='no writer'): recovery.recovery_checkpoint()
    else:
        checkpoint = recovery.recovery_checkpoint()
        recovery.recover_lock(**checkpoint, writers_stopped=True)
    reopened.close()
