import asyncio
import sqlite3

import pytest

libsql = pytest.importorskip('libsql')
from src.atomic_state_prototype import AtomicState
from src.database_state import StateOutcomeUnknown
from src.turso_atomic_lab import TursoLabState
from tests.test_delivery_uncertainty import setup_run


@pytest.mark.parametrize('command', ['scan', 'discord'])
@pytest.mark.parametrize('signal_type', [KeyboardInterrupt, asyncio.CancelledError])
def test_cancellation_survives_unknown_release(tmp_path, monkeypatch, caplog, command, signal_type):
    main, source, _, sender, args = setup_run(tmp_path, monkeypatch)
    class LostRelease(sqlite3.Connection):
        def execute(self, sql, params=()):
            cursor = super().execute(sql, params)
            if sql.startswith('UPDATE atomic_state SET owner=NULL'):
                cursor.fetchall()
                raise OSError('synthetic lost release reply')
            return cursor
    db = sqlite3.connect(tmp_path / 'state.db', isolation_level=None, factory=LostRelease)
    AtomicState.initialize_from_legacy(db, source)
    monkeypatch.setattr(libsql, 'Connection', sqlite3.Connection)
    store = TursoLabState(db)
    if command == 'scan':
        class CancelAdapter:
            def __init__(self, *args, **kwargs): pass
            def fetch(self): raise signal_type('cancelled')
        monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': CancelAdapter})
        run = lambda: main.do_run(args, database=store, screening=object())
    else:
        monkeypatch.setattr(main, '_local_database', lambda *_: store)
        sender.send_summary.side_effect = signal_type('cancelled')
        run = lambda: main.cmd_test_discord(args)
    with pytest.raises(signal_type, match='cancelled'):
        run()
    assert store.unknown
    assert 'Database release outcome unknown' in caplog.text
    assert 'synthetic lost release reply' not in caplog.text
    with pytest.raises(StateOutcomeUnknown): store.load()
    # The injected fault happens after SQLite applied release; the client must
    # still treat the outcome as unknown and never issue a second release.
    assert db.execute('SELECT owner FROM atomic_state').fetchone() == (None,)
    db.close()


@pytest.mark.parametrize('command', ['scan', 'discord'])
def test_unknown_release_does_not_report_success(tmp_path, monkeypatch, capsys, command):
    main, source, _, sender, args = setup_run(tmp_path, monkeypatch)
    class LostRelease(sqlite3.Connection):
        def execute(self, sql, params=()):
            cursor = super().execute(sql, params)
            if sql.startswith('UPDATE atomic_state SET owner=NULL'):
                cursor.fetchall()
                raise OSError('synthetic lost release reply')
            return cursor
    db = sqlite3.connect(tmp_path / 'state.db', isolation_level=None, factory=LostRelease)
    AtomicState.initialize_from_legacy(db, source)
    monkeypatch.setattr(libsql, 'Connection', sqlite3.Connection)
    store = TursoLabState(db)
    if command == 'scan':
        args.dry_run = True
        assert main.do_run(args, database=store) == 1
    else:
        monkeypatch.setattr(main, '_local_database', lambda *_: store)
        sender.send_summary.return_value = True
        assert main.cmd_test_discord(args) == 1
        assert 'sent successfully' not in capsys.readouterr().out
    assert store.unknown
    db.close()


def test_scanner_cancellation_survives_both_release_and_close_failure(tmp_path, monkeypatch, caplog):
    import src.turso_runtime as runtime
    main, source, _, _, args = setup_run(tmp_path, monkeypatch)
    class LostReleaseAndClose(sqlite3.Connection):
        close_calls = 0
        def execute(self, sql, params=()):
            cursor = super().execute(sql, params)
            if sql.startswith('UPDATE atomic_state SET owner=NULL'):
                cursor.fetchall()
                raise OSError('synthetic release detail')
            return cursor
        def close(self):
            self.close_calls += 1
            super().close()
            raise OSError('synthetic close detail')
    path = tmp_path / 'state.db'
    db = sqlite3.connect(path, isolation_level=None, factory=LostReleaseAndClose)
    AtomicState.initialize_from_legacy(db, source)
    monkeypatch.setattr(libsql, 'Connection', sqlite3.Connection)
    store = TursoLabState(db)
    monkeypatch.setattr(runtime, 'open_turso_state', lambda *_: store)
    monkeypatch.setenv('TURSO_AUTH_TOKEN', 'synthetic-secret')
    class CancelAdapter:
        def __init__(self, *args, **kwargs): pass
        def fetch(self): raise KeyboardInterrupt('cancelled')
    monkeypatch.setattr(main, 'ADAPTER_REGISTRY', {'stub': CancelAdapter})
    args.database_turso_url = 'libsql://example.turso.io'
    args.database_writers_stopped = True
    with pytest.raises(KeyboardInterrupt, match='cancelled'): main.do_run(args, screening=object())
    assert store.unknown and db.close_calls == 1
    assert 'Database release outcome unknown' in caplog.text
    assert 'synthetic release detail' not in caplog.text and 'synthetic close detail' not in caplog.text
    check = sqlite3.connect(path)
    assert check.execute('SELECT owner FROM atomic_state').fetchone() == (None,)
    check.close()
