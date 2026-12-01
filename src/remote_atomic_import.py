"""Experimental single-statement import; not a production cutover mechanism.

The caller must independently stop legacy and destination writers and verify
the destination and its cost controls. A post-write failure leaves the target
locked and requires independent reconciliation; never blindly retry.
"""
from pathlib import Path
import uuid

from src.atomic_state_prototype import _SCHEMA_DDL, _copy_state, _digest, _history, _identities, _split
from src.database_state import StateConflict, StateOutcomeUnknown
from src.turso_atomic_lab import TursoLabState, _sql_tokens
from src.turso_migration import _is_control_signal, _read_source, _wire


def inspect_frozen_import(store, source_path, *, writers_stopped=False):
    """Inspect a locked import without unlocking or establishing quiescence."""
    if not isinstance(store, TursoLabState) or writers_stopped is not True or store.token is not None:
        raise StateConflict('verified stopped writers and unused lab store required')
    raw, expected = _read_source(source_path)
    _require_schema(store.db)
    owner, revision, observed, _, _ = store._read()
    try:
        source_same = Path(source_path).read_bytes() == raw
    except OSError:
        source_same = False
    if (not isinstance(owner, str) or not owner or revision != 0 or not source_same
            or _wire(expected) != _wire(observed)):
        raise StateConflict('source or destination differs from frozen import')
    return {'token': owner, 'revision': revision, 'digest': _digest(_wire(observed))}


_SCHEMA_NAMES = ('atomic_state', 'atomic_identity', 'atomic_identity_insert', 'atomic_identity_update',
                 'atomic_history', 'atomic_history_insert', 'atomic_history_update',
                 'atomic_delivery', 'atomic_delivery_insert', 'atomic_delivery_update')


def _require_schema(db):
    names = _SCHEMA_NAMES
    expected = dict(zip(names, _SCHEMA_DDL))
    rows = db.execute("SELECT name,sql FROM sqlite_master WHERE name IN (?,?,?,?,?,?,?,?,?,?)", names).fetchall()
    if len(rows) != len(names) or any(name not in expected or _sql_tokens(sql) != _sql_tokens(expected[name])
                                      for name, sql in rows):
        raise StateConflict('destination schema differs')
    triggers = db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN (?,?,?,?)",
                          ('atomic_state', 'atomic_identity', 'atomic_history', 'atomic_delivery')).fetchall()
    if {row[0] for row in triggers} != {'atomic_identity_insert', 'atomic_identity_update',
                                       'atomic_delivery_insert', 'atomic_delivery_update',
                                       'atomic_history_insert', 'atomic_history_update'}:
        raise StateConflict('destination triggers differ')


def _require_empty_schema(db):
    _require_schema(db)
    if (db.execute('SELECT 1 FROM atomic_state LIMIT 1').fetchone() is not None or
            db.execute('SELECT 1 FROM atomic_identity LIMIT 1').fetchone() is not None or
            db.execute('SELECT 1 FROM atomic_history LIMIT 1').fetchone() is not None or
            db.execute('SELECT 1 FROM atomic_delivery LIMIT 1').fetchone() is not None):
        raise StateConflict('destination is not empty')


def import_frozen_history(store, source_path, *, writers_stopped=False, expected_source=None):
    """Import into an existing empty schema, holding its owner until released.

    The source comparison cannot enforce a writer freeze or exclude later
    changes. A caller must keep writers stopped through cutover.
    """
    if not isinstance(store, TursoLabState) or writers_stopped is not True or store.token is not None:
        raise StateConflict('verified stopped writers and unused lab store required')
    store._usable()
    raw, state = _read_source(source_path)
    if expected_source is not None and raw != expected_source:
        raise StateConflict('legacy history changed during preparation')
    state = _copy_state(state)
    snapshot, safety = _split(state)
    delta = _wire(_identities(state))
    deliveries = _wire(state.get('delivery_attempts', {}))
    history = _wire(_history(state))
    _require_empty_schema(store.db)
    token = uuid.uuid4().hex
    rows = store._change('INSERT INTO atomic_state VALUES (1,?,0,?,?,?,?,?,?,?,?,?,?) '
                         'ON CONFLICT(id) DO NOTHING RETURNING id',
                         (token, snapshot, _digest(snapshot), safety, _digest(safety), delta, _digest(delta),
                          _digest(deliveries), deliveries, _digest(history), history))
    if rows != [(1,)]:
        store.unknown = True
        raise StateOutcomeUnknown('unexpected import response; preserve destination')
    store.token = token
    try:
        owner, revision, observed, _, _ = store._read()
        if (owner != token or revision != 0 or _wire(observed) != _wire(state)
                or Path(source_path).read_bytes() != raw):
            raise StateConflict('source or imported state changed')
    except BaseException as error:
        store.unknown = True
        if _is_control_signal(error):
            raise
        raise StateOutcomeUnknown('import requires reconciliation; preserve destination') from None
    return revision
