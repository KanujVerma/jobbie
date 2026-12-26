from types import SimpleNamespace
import os
from pathlib import Path
import subprocess
import shutil
import sys

import pytest

pytest.importorskip('modal')


def test_scheduled_entry_refuses_unverified_cutover_before_scanner(monkeypatch):
    import main
    import modal_app
    calls = []
    monkeypatch.setattr(main, 'do_run', lambda args: calls.append(args) or 0)
    monkeypatch.delenv('JOBBIE_CUTOVER_READY', raising=False)
    monkeypatch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    monkeypatch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    with pytest.raises(RuntimeError, match='cutover'): modal_app.run_jobbie.local()
    assert calls == []


@pytest.mark.parametrize('missing', ['JOBBIE_LEGACY_WRITERS_STOPPED', 'TURSO_DATABASE_URL'])
def test_scheduled_entry_requires_stopped_writers_and_explicit_database(monkeypatch, missing):
    import main
    import modal_app
    calls = []
    monkeypatch.setattr(main, 'do_run', lambda args: calls.append(args) or 0)
    monkeypatch.setenv('JOBBIE_CUTOVER_READY', 'true')
    monkeypatch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    monkeypatch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError): modal_app.run_jobbie.local()
    assert calls == []


def test_scheduled_entry_invokes_real_scanner_with_explicit_turso(monkeypatch):
    import main
    import modal_app
    calls = []
    monkeypatch.setattr(main, 'do_run', lambda args: calls.append(args) or 0)
    monkeypatch.setenv('JOBBIE_CUTOVER_READY', 'true')
    monkeypatch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    monkeypatch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.test/synthetic')
    assert modal_app.run_jobbie.local() is None
    assert len(calls) == 1 and isinstance(calls[0], SimpleNamespace)
    assert calls[0].command == 'run' and calls[0].dry_run is False
    assert calls[0].database_turso_url == 'libsql://example.turso.io'
    assert calls[0].database_writers_stopped is True


def test_scheduled_entry_propagates_scanner_failure(monkeypatch):
    import main
    import modal_app
    monkeypatch.setattr(main, 'do_run', lambda _: 1)
    monkeypatch.setenv('JOBBIE_CUTOVER_READY', 'true')
    monkeypatch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    monkeypatch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.test/synthetic')
    with pytest.raises(RuntimeError, match='scan failed'): modal_app.run_jobbie.local()


@pytest.mark.parametrize('webhook', [None, '', '   '])
def test_scheduled_entry_rejects_missing_webhook_before_scanner(monkeypatch, webhook):
    import main
    import modal_app
    calls = []
    monkeypatch.setattr(main, 'do_run', lambda args: calls.append(args) or 0)
    monkeypatch.setenv('JOBBIE_CUTOVER_READY', 'true')
    monkeypatch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    monkeypatch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    if webhook is None:
        monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)
    else:
        monkeypatch.setenv('DISCORD_WEBHOOK_URL', webhook)
    with pytest.raises(RuntimeError, match='webhook'): modal_app.run_jobbie.local()
    assert calls == []


def test_scheduled_entry_accepts_ready_discord_app_without_webhook(monkeypatch):
    import main
    import modal_app

    calls = []
    monkeypatch.setattr(main, 'do_run', lambda args: calls.append(args) or 0)
    monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)
    for name, value in {
        'JOBBIE_CUTOVER_READY': 'true',
        'JOBBIE_LEGACY_WRITERS_STOPPED': 'true',
        'TURSO_DATABASE_URL': 'libsql://example.turso.io',
        'JOBBIE_DISCORD_FEEDBACK_READY': 'true',
        'DISCORD_APPLICATION_ID': '123',
        'DISCORD_ALERT_CHANNEL_ID': '234',
        'DISCORD_OWNER_ID': '345',
        'DISCORD_PUBLIC_KEY': 'AB' * 32,
        'DISCORD_BOT_TOKEN': 'synthetic.bot.token',
    }.items():
        monkeypatch.setenv(name, value)

    assert modal_app.run_jobbie.local() is None
    assert len(calls) == 1


def test_modal_source_filter_excludes_untracked_and_external_files(tmp_path):
    import modal_app
    root = tmp_path / 'src'; root.mkdir()
    (root / 'tracked.py').write_text('pass')
    (root / 'private.py').write_text('synthetic')
    outside = tmp_path / 'outside'; outside.write_text('synthetic')
    (root / 'linked.py').symlink_to(outside)
    allowed = frozenset({'tracked.py', 'linked.py'})
    assert modal_app._ignore_source(root, allowed, Path('tracked.py')) is False
    assert modal_app._ignore_source(root, allowed, Path('private.py')) is True
    assert modal_app._ignore_source(root, allowed, Path('linked.py')) is True


def test_modal_sdk_excludes_files_when_source_root_is_a_symlink(tmp_path):
    from pathlib import PurePosixPath
    from modal.mount import _MountDir
    import modal_app
    external = tmp_path / 'outside'; external.mkdir()
    (external / 'allowed.py').write_text('synthetic')
    root = tmp_path / 'src'; root.symlink_to(external, target_is_directory=True)
    allowed = frozenset({'allowed.py'})
    mount = _MountDir(local_dir=root, remote_path=PurePosixPath('/root/src'),
                      ignore=lambda path: modal_app._ignore_source(root, allowed, path), recursive=True)
    assert list(mount.get_files_to_upload()) == []


def test_modal_source_filter_rejects_symlinked_root_ancestor(tmp_path):
    import modal_app
    real = tmp_path / 'actual'; real.mkdir()
    (real / 'src').mkdir(); (real / 'src' / 'allowed.py').write_text('synthetic')
    alias = tmp_path / 'alias'; alias.symlink_to(real, target_is_directory=True)
    assert modal_app._ignore_source(alias / 'src', frozenset({'allowed.py'}), Path('allowed.py'))


def test_modal_explicit_file_rejects_external_parent_symlink(tmp_path):
    import modal_app
    root = tmp_path / 'project'; root.mkdir()
    external = tmp_path / 'outside'; external.mkdir()
    (external / 'requirements-turso.txt').write_text('synthetic')
    (root / 'deps').symlink_to(external, target_is_directory=True)
    assert not modal_app._safe_project_file(root, Path('deps/requirements-turso.txt'))


def test_modal_source_manifest_matches_tracked_python_files():
    import modal_app
    result = subprocess.run(['git', 'ls-files', '-z', '--', 'src'], cwd=modal_app.ROOT,
                            stdout=subprocess.PIPE, check=True)
    tracked = {str(Path(name).relative_to('src')) for name in result.stdout.decode().split('\0')
               if name.endswith('.py')}
    assert modal_app.SOURCE_FILES == frozenset(tracked)


def test_modal_sdk_entrypoint_and_declared_files_support_relocated_import(tmp_path, monkeypatch):
    import importlib
    import modal
    import modal_app
    calls = []
    add_local_file = modal.Image.add_local_file

    def capture(image, local, remote, **kwargs):
        calls.append((Path(local), remote))
        return add_local_file(image, local, remote, **kwargs)

    monkeypatch.setattr(modal.Image, 'add_local_file', capture)
    importlib.reload(modal_app)
    required = {'requirements.txt', 'requirements-turso.txt', 'main.py', 'companies.yaml',
                'public-feeds.yaml', 'modal-source-manifest.txt'}
    mounted = {str(Path(remote).relative_to('/root')): local for local, remote in calls}
    assert required <= set(mounted)
    mounts = modal_app.run_jobbie._get_source_info().get_entrypoint_mount()
    entry = next(iter(mounts.values()))._entries[0]
    assert str(entry.remote_path) == '/root/modal_app.py'
    shutil.copy2(modal_app.ROOT / 'modal_app.py', tmp_path / 'modal_app.py')
    for relative, local in mounted.items():
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local, destination)
    for relative in modal_app.SOURCE_FILES:
        destination = tmp_path / 'src' / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(modal_app.ROOT / 'src' / relative, destination)
    result = subprocess.run([sys.executable, '-c', 'import modal_app; assert modal_app.app.name == "jobbie"'],
                            cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    assert result.returncode == 0, result.stderr.decode()


def test_scheduled_entry_runs_real_scanner_with_mocked_providers(tmp_path, monkeypatch):
    import json
    import sqlite3
    from unittest.mock import MagicMock
    from cryptography.fernet import Fernet
    libsql = pytest.importorskip('libsql')
    from src.atomic_state_prototype import AtomicState
    from tests.test_delivery_uncertainty import setup_run
    from tests.test_screening_providers import Response, jev_payload
    import src.screening_providers as providers
    import modal_app
    main, source, item, sender, _ = setup_run(tmp_path, monkeypatch)
    object.__setattr__(item, 'raw_text', 'Full-time software engineer, 0-1 years')
    path = tmp_path / 'runtime.db'
    db = sqlite3.connect(path, isolation_level=None)
    AtomicState.initialize_from_legacy(db, source); db.close()
    native_connect = libsql.connect
    monkeypatch.setattr(libsql, 'connect', lambda **_: native_connect(str(path), isolation_level=None))
    monkeypatch.setenv('JOBBIE_CUTOVER_READY', 'true')
    monkeypatch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    monkeypatch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    monkeypatch.setenv('TURSO_AUTH_TOKEN', 'synthetic-secret')
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_JSON', json.dumps({'skills': ['synthetic']}))
    monkeypatch.delenv('JOBBIE_SCREENING_PROFILE_FILE', raising=False)
    monkeypatch.setenv('JOBBIE_SCREENING_PROFILE_VERSION', 'v1')
    monkeypatch.setenv('JOBBIE_SCREENING_CACHE_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('JEV_API_KEY', 'synthetic-jev')
    monkeypatch.setenv('JOBBIE_JEV_BUDGET_VERIFIED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED', 'true')
    monkeypatch.setenv('JOBBIE_JEV_VALIDATED_POLICY', 'screening-v4')
    monkeypatch.setenv('JOBBIE_JEV_MIN_CONFIDENCE', '0.5')
    session = MagicMock(); session.post.return_value = Response(200, jev_payload())
    monkeypatch.setattr(providers.requests, 'Session', lambda: session)
    sender.send_job_alert.return_value = True
    assert modal_app.run_jobbie.local() is None
    assert modal_app.run_jobbie.local() is None
    assert session.post.call_count == 1 and sender.send_job_alert.call_count == 1
    db = sqlite3.connect(path, isolation_level=None)
    state, _ = AtomicState(db).load()
    assert state['companies']['Acme']['seen_jobs']['a']['alerted'] is True
    db.close()


@pytest.mark.parametrize('phase', ['claim_returned', 'acquired', 'delivery', 'database_write', 'release'])
def test_scheduled_sigterm_preserves_delivery_fences(tmp_path, phase):
    script = '''
import signal
import sqlite3
import sys
from pathlib import Path

import pytest

import modal_app
from src.atomic_state_prototype import AtomicState
from tests.test_delivery_uncertainty import setup_run

with pytest.MonkeyPatch.context() as patch:
    directory, phase = Path(sys.argv[1]), sys.argv[2]
    main, source, job, sender, _ = setup_run(directory, patch)
    patch.setenv('JOBBIE_CUTOVER_READY', 'true')
    patch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    patch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    db_path = directory / 'ledger.db'

    class InterruptedWrite(sqlite3.Connection):
        def execute(self, sql, params=()):
            cursor = super().execute(sql, params)
            if sql.startswith('UPDATE atomic_state SET revision=revision+1'):
                cursor.fetchall()
                signal.raise_signal(signal.SIGTERM)
            return cursor

    with sqlite3.connect(db_path, isolation_level=None) as db:
        AtomicState.initialize_from_legacy(db, source)
    db.close()
    factory = InterruptedWrite if phase == 'database_write' else sqlite3.Connection
    scan_db = sqlite3.connect(db_path, isolation_level=None, factory=factory)

    class InterruptibleState(AtomicState):
        def _change(self, sql, params):
            rows = super()._change(sql, params)
            if phase == 'claim_returned' and sql.startswith('UPDATE atomic_state SET owner=?'):
                signal.raise_signal(signal.SIGTERM)
            return rows

        def acquire(self):
            super().acquire()
            if phase == 'acquired':
                signal.raise_signal(signal.SIGTERM)

        def release(self):
            if phase == 'release':
                signal.raise_signal(signal.SIGTERM)
            super().release()

    patch.setattr(main, '_local_database', lambda *_: InterruptibleState(scan_db))

    def interrupt_delivery(*args, **kwargs):
        signal.raise_signal(signal.SIGTERM)

    if phase == 'delivery':
        sender.send_job_alert.side_effect = interrupt_delivery
    else:
        sender.send_job_alert.return_value = True
    redelivered = []

    def runner_handler(signum, _frame):
        redelivered.append(signum)

    signal.signal(signal.SIGTERM, runner_handler)
    with pytest.raises(SystemExit) as stopped:
        modal_app.run_jobbie.local()
    assert stopped.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) is runner_handler
    assert redelivered == [signal.SIGTERM]
    scan_db.close()

    with sqlite3.connect(db_path, isolation_level=None) as reopened:
        state, _ = AtomicState(reopened).load()
        held, = reopened.execute('SELECT owner IS NOT NULL FROM atomic_state').fetchone()
    reopened.close()
    if phase == 'database_write':
        assert held
        sender.send_job_alert.assert_not_called()
    elif phase in ('claim_returned', 'acquired'):
        assert not held
        sender.send_job_alert.assert_not_called()
    elif phase == 'release':
        assert not held
        assert state['companies']['Acme']['seen_jobs'][job.id]['alerted'] is True
        sender.send_job_alert.assert_called_once()
    else:
        assert not held
        assert state['delivery_attempts'][job.url]['status'] == 'uncertain'
        retry_db = sqlite3.connect(db_path, isolation_level=None)
        patch.setattr(main, '_local_database', lambda *_: AtomicState(retry_db))
        assert modal_app.run_jobbie.local() is None
        assert sender.send_job_alert.call_count == 1
        assert retry_db.execute('SELECT owner FROM atomic_state').fetchone() == (None,)
        retried_state, _ = AtomicState(retry_db).load()
        assert retried_state['delivery_attempts'][job.url] == state['delivery_attempts'][job.url]
        retry_db.close()
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path), phase],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, f'{result.returncode}: {result.stdout}{result.stderr}'


def test_local_entry_does_not_probe_inaccessible_root(monkeypatch):
    import main
    import modal_app
    original = Path.is_file
    def restricted(path):
        if str(path) == '/root/main.py':
            raise PermissionError('inaccessible root')
        return original(path)
    monkeypatch.setattr(Path, 'is_file', restricted)
    monkeypatch.setenv('JOBBIE_CUTOVER_READY', 'true')
    monkeypatch.setenv('JOBBIE_LEGACY_WRITERS_STOPPED', 'true')
    monkeypatch.setenv('TURSO_DATABASE_URL', 'libsql://example.turso.io')
    monkeypatch.setenv('DISCORD_WEBHOOK_URL', 'https://example.test/synthetic')
    calls = []
    monkeypatch.setattr(main, 'do_run', lambda args: calls.append(args) or 0)
    assert modal_app.run_jobbie.local() is None
    assert len(calls) == 1


def test_sdk_generated_mount_inventory_contains_nested_runtime_files(tmp_path, monkeypatch):
    import importlib
    import modal._image
    import modal_app

    mounts = []
    original_dir = modal._image._Mount._add_local_dir
    original_file = modal._image._Mount._from_local_file

    def record_dir(*args, **kwargs):
        mount = original_dir(*args, **kwargs)
        mounts.append(mount)
        return mount

    def record_file(*args, **kwargs):
        mount = original_file(*args, **kwargs)
        mounts.append(mount)
        return mount

    monkeypatch.setattr(modal._image._Mount, '_add_local_dir', staticmethod(record_dir))
    monkeypatch.setattr(modal._image._Mount, '_from_local_file', staticmethod(record_file))
    importlib.reload(modal_app)
    files = {}
    for mount in mounts:
        for entry in mount._entries:
            for local, remote in entry.get_files_to_upload():
                files[str(remote)] = local
    assert {f'/root/{name}' for name in modal_app.PACKAGED_FILES} <= files.keys()
    assert {f'/root/src/{name}' for name in modal_app.SOURCE_FILES} <= files.keys()
    assert '/root/src/adapters/workday.py' in files
    assert '/root/src/adapters/ashby.py' in files
    expected = ({f'/root/{name}' for name in modal_app.PACKAGED_FILES} |
                {f'/root/src/{name}' for name in modal_app.SOURCE_FILES} | {'/root/modal_app.py'})
    assert set(files) == expected, sorted(set(files) - expected)
    for remote, local in files.items():
        target = tmp_path / str(Path(remote).relative_to('/root'))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local, target)
    result = subprocess.run([sys.executable, '-c',
                             'import modal_app; import main; assert main.canonical_job_url; assert main.ADAPTER_REGISTRY'],
                            cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    assert result.returncode == 0, result.stderr.decode()


def test_feedback_readiness_is_set_before_source_mounts():
    script = '''
from modal import Image

env = Image.env
add_dir = Image.add_local_dir
steps = []

def record_env(image, variables):
    if variables.get("JOBBIE_DISCORD_FEEDBACK_READY") == "true":
        steps.append("feedback readiness")
    return env(image, variables)

def record_dir(image, *args, **kwargs):
    steps.append("source mount")
    return add_dir(image, *args, **kwargs)

Image.env = record_env
Image.add_local_dir = record_dir
import modal_app
assert steps.index("feedback readiness") < steps.index("source mount")
'''
    deployment_env = dict(os.environ, JOBBIE_DISCORD_ENDPOINT_DEPLOY="true", JOBBIE_DISCORD_FEEDBACK_READY="true")
    result = subprocess.run([sys.executable, "-c", script], env=deployment_env,
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_discord_endpoint_registration_is_opt_in(monkeypatch):
    import modal_app

    command = [sys.executable, "-c", "import modal_app; print(sorted(modal_app.app.registered_functions))"]
    for mode, names in {
        "false": ["run_jobbie"], "true": ["discord_interactions", "run_jobbie"],
        "only": ["discord_interactions"],
    }.items():
        monkeypatch.setenv("JOBBIE_DISCORD_ENDPOINT_DEPLOY", mode)
        result = subprocess.run(command, cwd=modal_app.ROOT, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == repr(names)

    monkeypatch.setenv("JOBBIE_DISCORD_ENDPOINT_DEPLOY", "invalid")
    result = subprocess.run(command, cwd=modal_app.ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode != 0


def test_image_keeps_deployment_modes_for_container_import(monkeypatch):
    monkeypatch.setenv("JOBBIE_DISCORD_ENDPOINT_DEPLOY", "true")
    monkeypatch.setenv("JOBBIE_OPENAI_DEPLOY", "true")
    project = Path(__file__).resolve().parents[1]
    command = """
import modal
env = modal.Image.env
add_local_dir = modal.Image.add_local_dir
captured = {}
def record(image, variables):
    captured.update(variables)
    return env(image, variables)
def verify_mount(image, *args, **kwargs):
    assert captured['JOBBIE_OPENAI_DEPLOY'] == 'true'
    return add_local_dir(image, *args, **kwargs)
modal.Image.env = record
modal.Image.add_local_dir = verify_mount
import modal_app
assert captured['JOBBIE_DISCORD_ENDPOINT_DEPLOY'] == 'true'
assert captured['JOBBIE_OPENAI_DEPLOY'] == 'true'
assert len(modal_app.run_jobbie._spec_.secrets) == 3
assert len(modal_app.discord_interactions._spec_.secrets) == 2
"""
    result = subprocess.run([sys.executable, "-c", command], cwd=project, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
