import json
import sqlite3
import sys
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

libsql = pytest.importorskip('libsql')
from src.atomic_state_prototype import AtomicState
from src.database_state import StateBusy, StateConflict, StateOutcomeUnknown
from src.turso_runtime import open_turso_state, prepare_empty_turso_state


@pytest.fixture
def target(tmp_path, monkeypatch):
    path = tmp_path / 'remote-simulation.db'
    state = {'version': 2, 'companies': {},
             'alerted_urls': {'https://example.test/old': {'job_id': 'old'}},
             'delivery_attempts': {'https://example.test/uncertain': {
                 'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}}}
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize(db, state); db.close()
    actual_connect = libsql.connect
    requests = []
    def connect(**kwargs):
        requests.append(kwargs)
        return actual_connect(str(path), isolation_level=None)
    monkeypatch.setattr(libsql, 'connect', connect)
    return path, state, requests


def test_runtime_connects_to_explicit_turso_and_checks_history(target):
    _, state, requests = target
    store = open_turso_state('libsql://example.turso.io', 'synthetic-secret')
    try:
        assert store.load() == (state, 0)
        assert requests == [{'database': 'libsql://example.turso.io',
                             'auth_token': 'synthetic-secret', 'isolation_level': None}]
    finally: store.db.close()


@pytest.mark.parametrize('url', ['https://example.turso.io', 'libsql://example.com',
                                 'libsql://user@example.turso.io', 'libsql://example.turso.io:443',
                                 'libsql://example.turso.io/path', 'libsql://example.turso.io?x=1',
                                 'libsql://jobbie-safety-lab-demo.example.turso.io'])
def test_runtime_rejects_untrusted_destinations_before_using_token(target, url):
    _, _, requests = target
    with pytest.raises(ValueError): open_turso_state(url, 'synthetic-secret')
    assert requests == []


def test_runtime_refuses_corrupt_destination_without_reset(target):
    path, _, _ = target
    with sqlite3.connect(path) as db:
        db.execute('DROP TRIGGER atomic_identity_update')
    with pytest.raises(StateConflict): open_turso_state('libsql://example.turso.io', 'synthetic-secret')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM atomic_state').fetchone() == (1,)
        assert db.execute('SELECT count(*) FROM atomic_identity').fetchone() == (1,)


def test_previous_schema_is_refused_without_changing_existing_history(tmp_path, monkeypatch):
    from pathlib import Path
    from src.atomic_state_prototype import _digest
    from src.turso_migration import _wire

    ddl = json.loads((Path(__file__).parent / 'fixtures' / 'atomic-state-v1-schema.json').read_text())
    path = tmp_path / 'old-schema.db'
    state = {'version': 2, 'companies': {},
             'alerted_urls': {'https://example.test/old': {'job_id': 'old'}},
             'delivery_attempts': {'https://example.test/pending': {
                 'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}}}
    snapshot, safety = _wire(state), _wire({})
    db = sqlite3.connect(path, isolation_level=None)
    for statement in ddl:
        db.execute(statement)
    db.execute('INSERT INTO atomic_state VALUES (1,NULL,0,?,?,?,?,?)',
               (snapshot, _digest(snapshot), safety, _digest(safety), _wire(state['alerted_urls'])))
    before = tuple(db.iterdump()); db.close()
    connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: connect(str(path), isolation_level=None))

    with pytest.raises(StateConflict):
        open_turso_state('libsql://example.turso.io', 'synthetic-secret')
    with pytest.raises(StateConflict):
        prepare_empty_turso_state('libsql://example.turso.io', 'synthetic-secret')

    db = sqlite3.connect(path, isolation_level=None)
    assert tuple(db.iterdump()) == before
    db.close()


def test_actual_cli_database_selection_runs_health_with_explicit_remote(tmp_path, monkeypatch, capsys, target):
    import main
    path, state, requests = target
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    args = SimpleNamespace(command='health', database_turso_url='libsql://example.turso.io',
                           database_token_file=str(token), database_writers_stopped=True, format='json')
    assert main.cmd_health(args) == 0
    assert isinstance(json.loads(capsys.readouterr().out), dict)
    assert len(requests) == 1
    with sqlite3.connect(path) as db:
        entries = {key: json.loads(value) for key, value in db.execute('SELECT url,value FROM atomic_identity')}
        assert entries == state['alerted_urls']


def test_remote_selection_never_falls_back_when_credential_or_stop_attestation_missing(monkeypatch):
    import main
    monkeypatch.delenv('TURSO_AUTH_TOKEN', raising=False)
    for options in ({'database_turso_url': 'libsql://example.turso.io'},
                    {'database_turso_url': 'libsql://example.turso.io', 'database_writers_stopped': True}):
        with ExitStack() as resources, pytest.raises(ValueError):
            main._local_database(SimpleNamespace(**options), resources)


def test_scanner_uses_selected_turso_store_and_preserves_delivery_history(tmp_path, monkeypatch):
    from tests.test_database_screening_integration import prepare
    main, source, original, item, sender, args, _, old_store, session, gate = prepare(tmp_path, monkeypatch)
    old_store.db.close()
    path = tmp_path / 'runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    args.command = 'run'; args.database_turso_url = 'libsql://example.turso.io'
    args.database_token_file = str(token); args.database_writers_stopped = True
    sender.send_job_alert.side_effect = [False, True]
    assert main.do_run(args, screening=gate()) == 0
    assert main.do_run(args, screening=gate()) == 0
    assert session.post.call_count == 1 and sender.send_job_alert.call_count == 2
    assert source.read_bytes() == original
    db = sqlite3.connect(path, isolation_level=None)
    saved, _ = AtomicState(db).load()
    assert saved['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    db.close()


@pytest.mark.parametrize('dry_run', [False, 'false'])
def test_remote_scanner_never_sends_without_screening_gate(tmp_path, monkeypatch, dry_run):
    from tests.test_delivery_uncertainty import setup_run
    main, source, _, sender, args = setup_run(tmp_path, monkeypatch)
    for key in ('JOBBIE_JEV_BUDGET_VERIFIED', 'JOBBIE_OPENAI_BUDGET_VERIFIED'):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / 'runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    args.command = 'run'; args.database_turso_url = 'libsql://example.turso.io'
    args.dry_run = dry_run
    args.database_token_file = str(token); args.database_writers_stopped = True
    assert main.do_run(args) == 1
    sender.send_job_alert.assert_not_called()
    main.HTTPClient.assert_not_called()
    db = sqlite3.connect(path)
    assert db.execute('SELECT owner FROM atomic_state').fetchone() == (None,)
    db.close()


def test_remote_dry_run_remains_available_without_screening_gate(tmp_path, monkeypatch):
    from tests.test_delivery_uncertainty import setup_run
    main, source, _, sender, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    args.command = 'run'; args.database_turso_url = 'libsql://example.turso.io'
    args.database_token_file = str(token); args.database_writers_stopped = True; args.dry_run = True
    assert main.do_run(args) == 0
    sender.send_job_alert.assert_not_called()
    db = sqlite3.connect(path)
    assert db.execute('SELECT owner FROM atomic_state').fetchone() == (None,)
    db.close()


def test_remote_entry_loads_environment_before_selecting_database(tmp_path, monkeypatch):
    from tests.test_delivery_uncertainty import setup_run
    main, source, _, _, args = setup_run(tmp_path, monkeypatch)
    path = tmp_path / 'runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    monkeypatch.delenv('TURSO_AUTH_TOKEN', raising=False)
    monkeypatch.setattr(main, 'load_dotenv', lambda: monkeypatch.setenv('TURSO_AUTH_TOKEN', 'synthetic-secret'))
    args.command = 'run'; args.database_turso_url = 'libsql://example.turso.io'
    args.database_writers_stopped = True; args.dry_run = True
    assert main.do_run(args) == 0


def test_real_remote_entry_constructs_screening_and_reuses_cache(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from tests.test_delivery_uncertainty import setup_run
    from tests.test_screening_providers import Response, jev_payload
    from unittest.mock import MagicMock
    import src.screening_providers as providers
    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    object.__setattr__(item, 'raw_text', 'Full-time software engineer, 0-1 years')
    path = tmp_path / 'runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    profile = tmp_path / 'profile.json'; profile.write_text(json.dumps({'skills': ['synthetic']})); profile.chmod(0o600)
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_JSON', raising=False)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_FILE', str(profile))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('JEV_API_KEY', 'synthetic-jev')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    session = MagicMock(); session.post.return_value = Response(200, jev_payload())
    monkeypatch.setattr(providers.requests, 'Session', lambda: session)
    args.command = 'run'; args.database_turso_url = 'libsql://example.turso.io'
    args.database_token_file = str(token); args.database_writers_stopped = True
    sender.send_job_alert.return_value = True
    assert main.do_run(args) == 0
    assert main.do_run(args) == 0
    assert session.post.call_count == 1
    assert sender.send_job_alert.call_count == 1
    db = sqlite3.connect(path, isolation_level=None)
    saved, _ = AtomicState(db).load()
    assert saved['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    assert 'synthetic-jev' not in json.dumps(saved) and 'synthetic' not in json.dumps(saved.get('screening', {}))
    db.close()


@pytest.mark.parametrize('authorization', ['compatible', 'incompatible', 'unknown'])
def test_configured_profile_routes_authorization_through_scanner(tmp_path, monkeypatch, authorization):
    """Fictional inputs and mocked provider; this does not validate model quality."""
    from cryptography.fernet import Fernet
    from unittest.mock import MagicMock
    from tests.test_delivery_uncertainty import setup_run
    from tests.test_screening_providers import Response, jev_payload
    from src.screening_gate import ScreeningGate
    import src.screening_providers as providers

    main, source, item, sender, args = setup_run(tmp_path, monkeypatch)
    object.__setattr__(item, 'raw_text', 'Fictional full-time software role with an authorization requirement.')
    path = tmp_path / 'runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    marker = 'fictional-profile-marker'
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({'work_authorization_summary': marker, 'skills': ['fictional']}))
    profile.chmod(0o600)
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_JSON', raising=False)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_FILE', str(profile))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'test-v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('JEV_API_KEY', 'synthetic-jev')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    for name in ('OPENAI_API_KEY', 'JOBBIE_OPENAI_REASONING_VALIDATED'):
        monkeypatch.delenv(name, raising=False)
    body = jev_payload()
    body['answers']['work_authorization'].update(
        choice=authorization, confidence=1.0,
        probabilities={choice: float(choice == authorization)
                       for choice in ('compatible', 'incompatible', 'unknown')})
    session = MagicMock(); session.post.return_value = Response(200, body)
    monkeypatch.setattr(providers.requests, 'Session', lambda: session)
    routes = []
    evaluate = ScreeningGate.evaluate
    def capture_route(self, *args, **kwargs):
        decision = evaluate(self, *args, **kwargs)
        routes.append(decision.route)
        return decision
    monkeypatch.setattr(ScreeningGate, 'evaluate', capture_route)
    args.command = 'run'; args.database_turso_url = 'libsql://example.turso.io'
    args.database_token_file = str(token); args.database_writers_stopped = True
    sender.send_job_alert.return_value = True

    assert main.do_run(args) == 0
    assert main.do_run(args) == 0
    assert session.post.call_count == 1
    assert marker in json.dumps(session.post.call_args.kwargs['json'])
    assert routes == {'compatible': ['alert'], 'incompatible': ['exclude', 'exclude'],
                      'unknown': ['defer', 'defer']}[authorization]
    assert sender.send_job_alert.call_count == (1 if authorization == 'compatible' else 0)
    db = sqlite3.connect(path, isolation_level=None)
    saved, _ = AtomicState(db).load(); db.close()
    assert saved['companies']['Acme']['seen_jobs']['a']['alerted'] is (authorization == 'compatible')
    if authorization != 'compatible':
        assert item.id in saved['review_queue']
    assert marker not in json.dumps(saved)


@pytest.mark.parametrize('setting', ['JOBBIE_JEV_BUDGET_VERIFIED', 'JOBBIE_JEV_VALIDATED'])
def test_screening_configuration_requires_explicit_provider_checks(tmp_path, monkeypatch, setting):
    from cryptography.fernet import Fernet
    from src.screening_runtime import configured_screening
    profile = tmp_path / 'profile.json'; profile.write_text(json.dumps({'skills': ['synthetic']})); profile.chmod(0o600)
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_JSON', raising=False)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_FILE', str(profile))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('JEV_API_KEY', 'synthetic-jev')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    monkeypatch.delenv('JOBBIE_OPENAI_BUDGET_VERIFIED', raising=False)
    monkeypatch.setenv(setting, 'false')
    with pytest.raises(ValueError, match='no verified screening provider'): configured_screening()


@pytest.mark.parametrize(('contents', 'mode', 'error'), [
    ('{"skills":["synthetic"]}', 0o644, 'owner-only'),
    ('{"skills":[],"skills":[]}', 0o600, 'duplicate JSON key'),
    ('{"unapproved_private_field":"synthetic"}', 0o600, 'invalid screening profile'),
])
def test_screening_rejects_unsafe_or_invalid_profile_before_provider_use(tmp_path, monkeypatch, contents, mode, error):
    from cryptography.fernet import Fernet
    from src.screening_runtime import configured_screening
    import src.screening_providers as providers
    profile = tmp_path / 'profile.json'; profile.write_text(contents); profile.chmod(mode)
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_JSON', raising=False)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_FILE', str(profile))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('JEV_API_KEY', 'synthetic-jev')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    monkeypatch.setattr(providers.requests, 'Session', lambda: pytest.fail('provider session must not be created'))
    with pytest.raises(ValueError, match=error): configured_screening()


def test_screening_accepts_private_hosted_profile_from_environment(monkeypatch):
    from cryptography.fernet import Fernet
    from src.screening_runtime import configured_screening
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_FILE', raising=False)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_JSON', json.dumps({'skills': ['synthetic']}))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('JEV_API_KEY', 'synthetic-jev')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    gate = configured_screening()
    assert gate.profile == {'skills': ['synthetic']}


def test_screening_rejects_ambiguous_profile_sources(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from src.screening_runtime import configured_screening
    profile = tmp_path / 'profile.json'; profile.write_text(json.dumps({'skills': ['synthetic']})); profile.chmod(0o600)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_FILE', str(profile))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_JSON', json.dumps({'skills': ['other']}))
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('JEV_API_KEY', 'synthetic-jev')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v3')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    with pytest.raises(ValueError, match='private screening configuration missing'): configured_screening()


def test_remote_selection_allows_hosted_environment_credential(target, monkeypatch):
    import main
    _, state, requests = target
    monkeypatch.setenv('TURSO_AUTH_TOKEN', 'synthetic-secret')
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_writers_stopped=True)
    with ExitStack() as resources:
        store = main._local_database(args, resources)
        assert store.load() == (state, 0)
    assert len(requests) == 1


def test_connection_failure_is_sanitized_and_never_uses_legacy_state(monkeypatch, caplog):
    import main
    def fail(**_): raise OSError('synthetic-secret')
    monkeypatch.setattr(libsql, 'connect', fail)
    monkeypatch.setenv('TURSO_AUTH_TOKEN', 'synthetic-secret')
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_writers_stopped=True)
    assert main.do_run(args) == 1
    assert 'synthetic-secret' not in caplog.text


def test_recovery_close_failure_is_sanitized_and_not_reported_as_success(monkeypatch, capsys):
    import main
    class Store:
        def recovery_checkpoint(self): return {'token': 'synthetic-lock', 'revision': 0, 'digest': 'synthetic-digest'}
    def select(_args, resources):
        def fail_close(): raise OSError('synthetic-secret')
        resources.callback(fail_close)
        return Store()
    monkeypatch.setattr(main, '_local_database', select)
    assert main.cmd_database_recovery(SimpleNamespace(apply=False)) == 1
    captured = capsys.readouterr()
    assert 'synthetic-secret' not in captured.err
    assert 'synthetic-lock' not in captured.out


@pytest.mark.parametrize('command', ['import', 'recovery'])
def test_cancellation_survives_failing_remote_close(tmp_path, monkeypatch, command):
    import main
    import src.remote_atomic_import as migration
    import src.turso_runtime as runtime
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps({'version': 2, 'companies': {}}))
    class DB:
        def close(self): raise OSError('synthetic-private-diagnostic')
    class Store:
        db = DB()
        def recovery_checkpoint(self): raise KeyboardInterrupt('cancelled')
    monkeypatch.setattr(runtime, 'prepare_empty_turso_state', lambda *_: Store())
    monkeypatch.setattr(runtime, 'open_turso_state', lambda *_: Store())
    def cancel(*_args, **_kwargs): raise KeyboardInterrupt('cancelled')
    monkeypatch.setattr(migration, 'import_frozen_history', cancel)
    monkeypatch.setenv('TURSO_AUTH_TOKEN', 'synthetic-secret')
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_writers_stopped=True,
                           source=str(source) if command == 'import' else None, apply=False)
    with pytest.raises(KeyboardInterrupt, match='cancelled'):
        if command == 'import': main.cmd_database_import(args)
        else: main.cmd_database_recovery(args)


def test_import_command_migrates_frozen_history_and_keeps_lock(tmp_path, monkeypatch, capsys):
    import main
    history = {'version': 2, 'companies': {},
               'alerted_urls': {'https://example.test/old': {'job_id': 'old'}},
               'delivery_attempts': {'https://example.test/pending': {
                   'status': 'uncertain', 'created_at': '2026-01-01T00:00:00+00:00'}}}
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps(history)); before = source.read_bytes()
    path = tmp_path / 'empty.db'; sqlite3.connect(path).close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_token_file=str(token),
                           database_writers_stopped=True, source=str(source))
    assert main.cmd_database_import(args) == 0
    assert 'lock retained' in capsys.readouterr().out.lower()
    assert source.read_bytes() == before
    db = sqlite3.connect(path, isolation_level=None); store = AtomicState(db)
    assert store.load() == (history, 0)
    with pytest.raises(StateBusy): store.acquire()
    db.close()
    args.command = 'database-recovery'; args.apply = False
    assert main.cmd_database_recovery(args) == 0
    assert 'matches' in capsys.readouterr().out.lower()
    args.apply = True
    assert main.cmd_database_recovery(args) == 0
    db = sqlite3.connect(path, isolation_level=None); store = AtomicState(db)
    store.acquire(); store.release(); db.close()


def test_import_recovery_refuses_changed_history_and_retains_lock(tmp_path, monkeypatch, capsys):
    import main
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps({'version': 2, 'companies': {}}))
    path = tmp_path / 'empty.db'; sqlite3.connect(path).close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_token_file=str(token),
                           database_writers_stopped=True, source=str(source), command='database-recovery', apply=True)
    assert main.cmd_database_import(args) == 0
    source.write_text(json.dumps({'version': 2, 'companies': {}, 'changed': True}))
    assert main.cmd_database_recovery(args) == 1
    db = sqlite3.connect(path, isolation_level=None)
    with pytest.raises(StateBusy): AtomicState(db).acquire()
    db.close()


def test_import_refuses_source_change_during_schema_preparation(tmp_path, monkeypatch):
    import main
    import src.turso_runtime as runtime
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps({'version': 2, 'companies': {}}))
    path = tmp_path / 'empty.db'; sqlite3.connect(path).close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    prepare = runtime.prepare_empty_turso_state
    def change_source(*args):
        store = prepare(*args)
        source.write_text(json.dumps({'version': 2, 'companies': {}, 'changed': True}))
        return store
    monkeypatch.setattr(runtime, 'prepare_empty_turso_state', change_source)
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_token_file=str(token),
                           database_writers_stopped=True, source=str(source))
    assert main.cmd_database_import(args) == 1
    db = sqlite3.connect(path)
    assert db.execute('SELECT * FROM atomic_state').fetchall() == []
    db.close()


def test_import_refuses_source_change_just_before_import(tmp_path, monkeypatch):
    import main
    import src.remote_atomic_import as migration
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps({'version': 2, 'companies': {}}))
    path = tmp_path / 'empty.db'; sqlite3.connect(path).close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    original = migration.import_frozen_history
    def change_before_import(*args, **kwargs):
        source.write_text(json.dumps({'version': 2, 'companies': {}, 'changed': True}))
        return original(*args, **kwargs)
    monkeypatch.setattr(migration, 'import_frozen_history', change_before_import)
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_token_file=str(token),
                           database_writers_stopped=True, source=str(source))
    assert main.cmd_database_import(args) == 1
    db = sqlite3.connect(path)
    assert db.execute('SELECT * FROM atomic_state').fetchall() == []
    db.close()


def test_import_command_refuses_existing_database_without_changes(tmp_path, monkeypatch, capsys, target):
    import main
    path, state, _ = target
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps(state))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    args = SimpleNamespace(database_turso_url='libsql://example.turso.io', database_token_file=str(token),
                           database_writers_stopped=True, source=str(source))
    assert main.cmd_database_import(args) == 1
    assert 'synthetic-secret' not in capsys.readouterr().err
    db = sqlite3.connect(path, isolation_level=None)
    assert AtomicState(db).load() == (state, 0)
    db.close()


def test_import_is_wired_through_cli_parser(tmp_path, monkeypatch, capsys):
    import main
    source = tmp_path / 'legacy.json'; source.write_text(json.dumps({'version': 2, 'companies': {}}))
    path = tmp_path / 'empty.db'; sqlite3.connect(path).close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    token = tmp_path / 'token'; token.write_text('synthetic-secret'); token.chmod(0o600)
    monkeypatch.setattr(sys, 'argv', ['main.py', 'database-import', '--source', str(source),
                                    '--database-turso-url', 'libsql://example.turso.io',
                                    '--database-token-file', str(token), '--database-writers-stopped'])
    with pytest.raises(SystemExit) as result: main.main()
    assert result.value.code == 0
    assert 'lock retained' in capsys.readouterr().out.lower()
    db = sqlite3.connect(path, isolation_level=None)
    assert AtomicState(db).load()[0] == {'version': 2, 'companies': {}}
    db.close()


def test_partial_remote_schema_failure_is_unknown_and_never_reset(tmp_path, monkeypatch):
    path = tmp_path / 'partial.db'; sqlite3.connect(path).close()
    native_connect = libsql.connect
    native_type = libsql.Connection
    class LostSchemaReply:
        def __init__(self): self.db = native_connect(str(path), isolation_level=None)
        @property
        def isolation_level(self): return self.db.isolation_level
        @property
        def in_transaction(self): return self.db.in_transaction
        def execute(self, sql, *args):
            result = self.db.execute(sql, *args)
            if sql.startswith('CREATE TABLE atomic_identity'):
                raise OSError('simulated lost response')
            return result
        def close(self): self.db.close()
    monkeypatch.setattr(libsql, 'Connection', LostSchemaReply)
    monkeypatch.setattr(libsql, 'connect', lambda **_: LostSchemaReply())
    with pytest.raises(StateOutcomeUnknown):
        prepare_empty_turso_state('libsql://example.turso.io', 'synthetic-secret')
    db = sqlite3.connect(path)
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert names == {'atomic_state', 'atomic_identity'}
    db.close()
    monkeypatch.setattr(libsql, 'Connection', native_type)
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    with pytest.raises(StateConflict):
        prepare_empty_turso_state('libsql://example.turso.io', 'synthetic-secret')
    db = sqlite3.connect(path)
    assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == names
    db.close()
