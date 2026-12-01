"""Interrupted scanner must preserve its pre-send intent in the database."""
import subprocess
import sys
from types import SimpleNamespace

import pytest

libsql = pytest.importorskip('libsql')
from src.database_state import StateBusy
from src.turso_atomic_lab import TursoLabState
from tests.test_delivery_uncertainty import setup_run


def test_killed_sender_keeps_intent_and_never_retries_after_writer_recovery(tmp_path, monkeypatch):
    child = r'''
import os, sqlite3, sys
from pathlib import Path
from types import SimpleNamespace
import libsql
from pytest import MonkeyPatch
from src.atomic_state_prototype import AtomicState
from src.turso_atomic_lab import TursoLabState
from tests.test_delivery_uncertainty import setup_run
root = Path(sys.argv[1])
mp = MonkeyPatch()
main, source, item, sender, args = setup_run(root, mp)
db_path = root / 'durable.db'
db = sqlite3.connect(db_path, isolation_level=None)
AtomicState.initialize_from_legacy(db, source)
db.close()
store = TursoLabState(libsql.connect(str(db_path), isolation_level=None))
sender.send_job_alert.side_effect = lambda *args, **kwargs: os._exit(73)
gate = SimpleNamespace(evaluate=lambda *args: SimpleNamespace(route='alert', role_category='software', profile_fit='strong'))
main.do_run(args, database=store, screening=gate)
raise SystemExit('scanner did not reach the send')
'''
    result = subprocess.run([sys.executable, '-c', child, str(tmp_path)], capture_output=True,
                            text=True, timeout=20)
    assert result.returncode == 73, result.stderr
    db = libsql.connect(str(tmp_path / 'durable.db'), isolation_level=None)
    store = TursoLabState(db)
    state, _ = store.load()
    assert state['delivery_attempts']['https://example.com/job/a']['status'] == 'uncertain'
    with pytest.raises(StateBusy):
        store.acquire()
    checkpoint = store.recovery_checkpoint()
    store.recover_lock(**checkpoint, writers_stopped=True)
    main, _, _, sender, args = setup_run(tmp_path, monkeypatch)
    gate = SimpleNamespace(evaluate=lambda *args: pytest.fail('uncertain delivery must not be screened again'))
    assert main.do_run(args, database=store, screening=gate) == 0
    sender.send_job_alert.assert_not_called()
    assert store.load()[0]['delivery_attempts']['https://example.com/job/a']['status'] == 'uncertain'
    db.close()
