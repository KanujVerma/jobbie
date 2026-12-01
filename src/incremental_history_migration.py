"""Offline local migration for the experimental atomic ledger.

The caller must stop every writer. Remote migration is deliberately unsupported:
the pinned remote driver's multi-statement atomicity has not been established.
"""
import json

from src.atomic_state_prototype import (_SCHEMA_DDL, _close_after_failure, _copy_state,
    _digest, _history, _identities, _read_delivery, _read_identities, _require_local, _split)
from src.database_state import StateConflict
from src.turso_atomic_lab import _sql_tokens
from src.turso_migration import _reject_constant, _unique_pairs, _wire

_V1_DDL = ('CREATE TABLE atomic_state (id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT, revision INTEGER NOT '
 'NULL, snapshot TEXT NOT NULL, snapshot_digest TEXT NOT NULL, safety TEXT NOT NULL, safety_digest '
 'TEXT NOT NULL, identity_delta TEXT NOT NULL, identity_digest TEXT NOT NULL, delivery_digest TEXT '
 'NOT NULL, delivery_delta TEXT NOT NULL)',
 'CREATE TABLE atomic_identity (url TEXT PRIMARY KEY, value TEXT NOT NULL)',
 'CREATE TRIGGER atomic_identity_insert AFTER INSERT ON atomic_state BEGIN\n'
 '        INSERT INTO atomic_identity(url,value) SELECT key,value FROM '
 'json_each(NEW.identity_delta);\n'
 '    END',
 'CREATE TRIGGER atomic_identity_update AFTER UPDATE OF identity_delta ON atomic_state BEGIN\n'
 '        DELETE FROM atomic_identity WHERE url IN (SELECT key FROM json_each(NEW.identity_delta) '
 "WHERE type='null');\n"
 '        INSERT INTO atomic_identity(url,value) SELECT key,value FROM '
 "json_each(NEW.identity_delta) WHERE type!='null'\n"
 '        ON CONFLICT(url) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;\n'
 '    END',
 'CREATE TABLE atomic_delivery (url TEXT PRIMARY KEY, value TEXT NOT NULL)',
 'CREATE TRIGGER atomic_delivery_insert AFTER INSERT ON atomic_state BEGIN\n'
 '        INSERT INTO atomic_delivery(url,value) SELECT key,value FROM '
 'json_each(NEW.delivery_delta);\n'
 '    END',
 'CREATE TRIGGER atomic_delivery_update AFTER UPDATE OF delivery_delta ON atomic_state BEGIN\n'
 '        DELETE FROM atomic_delivery WHERE url IN (SELECT key FROM json_each(NEW.delivery_delta) '
 "WHERE type='null');\n"
 '        INSERT INTO atomic_delivery(url,value) SELECT key,value FROM '
 "json_each(NEW.delivery_delta) WHERE type!='null'\n"
 '        ON CONFLICT(url) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;\n'
 '    END')
_V1_NAMES = ('atomic_state', 'atomic_identity', 'atomic_identity_insert', 'atomic_identity_update',
             'atomic_delivery', 'atomic_delivery_insert', 'atomic_delivery_update')


def migrate_local_v1(db, *, writers_stopped=False):
    """Replace a validated v1 schema atomically, preserving state and revision."""
    _require_local(db)
    if writers_stopped is not True:
        raise StateConflict('verified writer stop required')
    try:
        db.execute('BEGIN IMMEDIATE')
    except BaseException as error:
        _close_after_failure(db, 'migration begin outcome unknown', error)
    try:
        rows = db.execute("SELECT name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchall()
        expected = dict(zip(_V1_NAMES, _V1_DDL))
        if len(rows) != len(expected) or any(name not in expected or _sql_tokens(sql) != _sql_tokens(expected[name])
                                               for name, sql in rows):
            raise StateConflict('unexpected v1 schema')
        row = db.execute('SELECT owner,revision,snapshot,snapshot_digest,safety,safety_digest,identity_digest,delivery_digest '
                         'FROM atomic_state WHERE id=1').fetchone()
        if row is None or row[0] is not None or type(row[1]) is not int or row[1] < 0:
            raise StateConflict('invalid or locked v1 ledger')
        owner, revision, snapshot, snapshot_hash, safety, safety_hash, identity_hash, delivery_hash = row
        if _digest(snapshot) != snapshot_hash or _digest(safety) != safety_hash:
            raise StateConflict('invalid v1 digest')
        parse = lambda value: json.loads(value, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
        state, overlay = parse(snapshot), parse(safety)
        from src.database_state import SAFETY_KEYS
        if (not isinstance(state, dict) or not isinstance(overlay, dict) or set(overlay) - set(SAFETY_KEYS)
                or set(state) & set(SAFETY_KEYS)):
            raise StateConflict('invalid v1 state')
        for key, values in (('alerted_urls', _read_identities(db, identity_hash)),
                            ('delivery_attempts', _read_delivery(db, delivery_hash))):
            if key in state:
                if state[key] != {}: raise StateConflict('invalid v1 placeholder')
                state[key] = values
            elif values:
                raise StateConflict('unexpected v1 records')
        state.update(overlay)
        state = _copy_state(state)
        snapshot, safety = _split(state)
        identities = _wire(_identities(state)); delivery = _wire(state.get('delivery_attempts', {}))
        history = _wire(_history(state))
        for name in ('atomic_identity_insert','atomic_identity_update','atomic_delivery_insert','atomic_delivery_update'):
            db.execute('DROP TRIGGER ' + name)
        for name in ('atomic_state','atomic_identity','atomic_delivery'):
            db.execute('DROP TABLE ' + name)
        for statement in _SCHEMA_DDL: db.execute(statement)
        db.execute('INSERT INTO atomic_state VALUES (1,NULL,?,?,?,?,?,?,?,?,?,?,?)',
                   (revision, snapshot, _digest(snapshot), safety, _digest(safety), identities, _digest(identities),
                    _digest(delivery), delivery, _digest(history), history))
        if (_read_identities(db, _digest(identities)) != _identities(state)
                or _read_delivery(db, _digest(delivery)) != state.get('delivery_attempts', {})):
            raise StateConflict('migration verification failed')
        from src.atomic_state_prototype import _read_history
        if _wire(_read_history(db, _digest(history))) != history:
            raise StateConflict('migration verification failed')
    except BaseException as error:
        try:
            db.rollback()
        except BaseException as rollback_error:
            _close_after_failure(db, 'migration rollback outcome unknown', error, rollback_error)
        raise
    try:
        db.commit()
    except BaseException as error:
        _close_after_failure(db, 'migration commit outcome unknown', error)
    return revision
