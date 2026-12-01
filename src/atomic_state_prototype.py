"""Local SQLite prototype only; not connected to the scanner or remote Turso.

All runtime mutations are one conditional statement. Bootstrap uses a local
SQLite transaction; no remote guarantees or migration/cutover are implied.
"""
import hashlib
import json
import math
import sqlite3
import uuid
from pathlib import Path

from src.database_state import SAFETY_KEYS, StateBusy, StateConflict, StateOutcomeUnknown
from src.storage import _state_is_malformed
from src.turso_migration import (_is_control_signal, _read_source, _reject_constant,
                                 _unique_pairs, _validate_source_shape, _wire)


_SCHEMA_DDL = (
    'CREATE TABLE atomic_state (id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT, '
    'revision INTEGER NOT NULL, snapshot TEXT NOT NULL, snapshot_digest TEXT NOT NULL, '
    'safety TEXT NOT NULL, safety_digest TEXT NOT NULL, identity_delta TEXT NOT NULL, identity_digest TEXT NOT NULL, '
    'delivery_digest TEXT NOT NULL, delivery_delta TEXT NOT NULL)',
    'CREATE TABLE atomic_identity (url TEXT PRIMARY KEY, value TEXT NOT NULL)',
    '''CREATE TRIGGER atomic_identity_insert AFTER INSERT ON atomic_state BEGIN
        INSERT INTO atomic_identity(url,value) SELECT key,value FROM json_each(NEW.identity_delta);
    END''',
    '''CREATE TRIGGER atomic_identity_update AFTER UPDATE OF identity_delta ON atomic_state BEGIN
        DELETE FROM atomic_identity WHERE url IN (SELECT key FROM json_each(NEW.identity_delta) WHERE type='null');
        INSERT INTO atomic_identity(url,value) SELECT key,value FROM json_each(NEW.identity_delta) WHERE type!='null'
        ON CONFLICT(url) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;
    END''',
    'CREATE TABLE atomic_delivery (url TEXT PRIMARY KEY, value TEXT NOT NULL)',
    '''CREATE TRIGGER atomic_delivery_insert AFTER INSERT ON atomic_state BEGIN
        INSERT INTO atomic_delivery(url,value) SELECT key,value FROM json_each(NEW.delivery_delta);
    END''',
    '''CREATE TRIGGER atomic_delivery_update AFTER UPDATE OF delivery_delta ON atomic_state BEGIN
        DELETE FROM atomic_delivery WHERE url IN (SELECT key FROM json_each(NEW.delivery_delta) WHERE type='null');
        INSERT INTO atomic_delivery(url,value) SELECT key,value FROM json_each(NEW.delivery_delta) WHERE type!='null'
        ON CONFLICT(url) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;
    END''',
)


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _identities(state):
    values = state.get('alerted_urls', {})
    if not isinstance(values, dict) or any(not isinstance(k, str) or not isinstance(v, dict)
                                           for k, v in values.items()):
        raise StateConflict('invalid identity map')
    return values


def _split(state):
    try:
        _validate_source_shape(state)
        if _state_is_malformed(state):
            raise ValueError('invalid ledger')
    except (TypeError, ValueError):
        raise StateConflict('invalid state') from None
    _identities(state)
    pending = state.get('provider_requests_pending', {})
    limits = state.get('provider_rate_limit_until', {})
    if (not isinstance(pending, dict) or not isinstance(limits, dict)
            or any(not isinstance(key, str) for key in pending)
            or any(not isinstance(key, str) for key in limits)
            or any(not _valid_deadline(value) for value in limits.values())
            or not _valid_deadline(state.get('discord_rate_limit_until'))):
        raise StateConflict('invalid safety state')
    snapshot = {k: ({} if k in ('delivery_attempts', 'alerted_urls') else v)
                for k, v in state.items() if k not in SAFETY_KEYS}
    safety = {k: state[k] for k in SAFETY_KEYS if k in state}
    return _wire(snapshot), _wire(safety)


def _valid_deadline(value):
    if value is None or value == 'unknown':
        return True
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _close_after_failure(db, message, *errors):
    try:
        db.close()
    except BaseException as close_error:
        errors = (*errors, close_error)
    for error in errors:
        if _is_control_signal(error):
            raise error
    raise StateOutcomeUnknown(message) from None


def _copy_state(state):
    """Use one immutable serialization as the basis for snapshot and delta."""
    def check_keys(value):
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise StateConflict('non-string JSON key')
            for child in value.values():
                check_keys(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                check_keys(child)
    check_keys(state)
    return json.loads(_wire(state), object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)


def _require_local(db):
    if not isinstance(db, sqlite3.Connection) or db.isolation_level is not None or db.in_transaction:
        raise ValueError('prototype requires an autocommit local sqlite3 connection')


def _decode_state(snapshot, snapshot_digest, safety, safety_digest, delivery, identities):
    try:
        if _digest(snapshot) != snapshot_digest or _digest(safety) != safety_digest:
            raise ValueError('state digest mismatch')
        parse = lambda value: json.loads(value, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
        state, overlay = parse(snapshot), parse(safety)
        if not isinstance(state, dict) or not isinstance(overlay, dict) or set(overlay) - set(SAFETY_KEYS):
            raise ValueError('invalid state')
        if any(key in state for key in SAFETY_KEYS):
            raise ValueError('invalid safety overlay')
        if 'alerted_urls' in state:
            if state['alerted_urls'] != {}:
                raise ValueError('invalid identity placeholder')
            state['alerted_urls'] = identities
        elif identities:
            raise ValueError('unexpected identities')
        if 'delivery_attempts' in state:
            if state['delivery_attempts'] != {}:
                raise ValueError('invalid delivery placeholder')
            state['delivery_attempts'] = delivery
        elif delivery:
            raise ValueError('unexpected delivery records')
        state.update(overlay)
        _split(state)
        return state
    except (ValueError, TypeError, UnicodeError):
        raise StateConflict('invalid state or digest') from None


def _read_delivery(db, digest):
    try:
        values = {key: json.loads(value, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
                  for key, value in db.execute('SELECT url,value FROM atomic_delivery').fetchall()}
        if _digest(_wire(values)) != digest:
            raise ValueError('delivery digest mismatch')
        return values
    except (ValueError, TypeError, UnicodeError):
        raise StateConflict('invalid delivery records') from None


def _read_identities(db, digest):
    try:
        values = {key: json.loads(value, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
                  for key, value in db.execute('SELECT url,value FROM atomic_identity').fetchall()}
        if _digest(_wire(values)) != digest:
            raise ValueError('identity digest mismatch')
        return values
    except (ValueError, TypeError, UnicodeError):
        raise StateConflict('invalid identity index') from None


class AtomicState:
    @staticmethod
    def initialize_from_legacy(db, source_path):
        raw, state = _read_source(source_path)
        def verify_source():
            try:
                unchanged = Path(source_path).read_bytes() == raw
            except OSError:
                unchanged = False
            if not unchanged:
                raise StateConflict('legacy source changed during import')
        return AtomicState._initialize(db, state, verify_source)

    @staticmethod
    def initialize(db, state):
        """Import an exact synthetic state into an empty local database."""
        return AtomicState._initialize(db, state)

    @staticmethod
    def _initialize(db, state, verify_source=None):
        _require_local(db)
        state = _copy_state(state)
        snapshot, safety = _split(state)
        delta = _wire(_identities(state))
        try:
            db.execute('BEGIN IMMEDIATE')
        except BaseException as error:
            _close_after_failure(db, 'initialization begin outcome unknown', error)
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1").fetchone():
                raise StateConflict('prototype destination must be empty')
            for statement in _SCHEMA_DDL:
                db.execute(statement)
            deliveries = _wire(state.get('delivery_attempts', {}))
            db.execute('INSERT INTO atomic_state VALUES (1,NULL,0,?,?,?,?,?,?,?,?)',
                       (snapshot, _digest(snapshot), safety, _digest(safety), delta, _digest(delta),
                        _digest(deliveries), deliveries))
            if verify_source is not None:
                verify_source()
        except BaseException as error:
            try:
                db.rollback()
            except BaseException as rollback_error:
                _close_after_failure(db, 'initialization rollback outcome unknown', error, rollback_error)
            raise
        try:
            db.commit()
        except BaseException as error:
            _close_after_failure(db, 'initialization commit outcome unknown', error)
        return 'initialized'

    def __init__(self, db):
        _require_local(db)
        self.db, self.token, self.unknown = db, None, False

    def _usable(self):
        if self.unknown:
            raise StateOutcomeUnknown('outcome unknown; reopen and reconcile')
        if self.db.in_transaction or self.db.isolation_level is not None:
            raise StateConflict('prototype requires autocommit outside an external transaction')

    def _change(self, sql, params):
        self._usable()
        try:
            rows = self.db.execute(sql, params).fetchall()
            if self.db.in_transaction:
                raise RuntimeError('statement did not finish in autocommit mode')
            return rows
        except BaseException as error:
            self.unknown = True
            if _is_control_signal(error):
                raise
            raise StateOutcomeUnknown('statement outcome unknown; reopen and reconcile') from None

    def _read(self):
        self._usable()
        row = self.db.execute('SELECT owner,revision,snapshot,snapshot_digest,safety,safety_digest,delivery_digest,identity_digest '
                              'FROM atomic_state WHERE id=1').fetchone()
        if row is None or type(row[1]) is not int or row[1] < 0:
            raise StateConflict('invalid state row')
        owner, revision, snapshot, snapshot_digest, safety, safety_digest, delivery_digest, identity_digest = row
        state = _decode_state(snapshot, snapshot_digest, safety, safety_digest,
                              _read_delivery(self.db, delivery_digest), _read_identities(self.db, identity_digest))
        if self.db.execute('SELECT revision,snapshot_digest,safety_digest,delivery_digest,identity_digest FROM atomic_state WHERE id=1').fetchone() != (
                revision, snapshot_digest, safety_digest, delivery_digest, identity_digest):
            raise StateConflict('state changed during read')
        return owner, revision, state, snapshot_digest, safety_digest

    def load(self):
        _, revision, state, _, _ = self._read()
        return state, revision

    def identity(self, url):
        self._usable()
        row = self.db.execute('SELECT s.revision,s.snapshot,s.snapshot_digest,s.safety,s.safety_digest,i.value,s.delivery_digest,s.identity_digest '
                              'FROM atomic_state s LEFT JOIN atomic_identity i ON i.url=? WHERE s.id=1',
                              (url,)).fetchone()
        if row is None or type(row[0]) is not int or row[0] < 0:
            raise StateConflict('invalid state row')
        state = _decode_state(*row[1:5], _read_delivery(self.db, row[6]), _read_identities(self.db, row[7]))
        if self.db.execute('SELECT revision,delivery_digest,identity_digest FROM atomic_state WHERE id=1').fetchone() != (row[0], row[6], row[7]):
            raise StateConflict('state changed during lookup')
        try:
            value = json.loads(row[5], object_pairs_hook=_unique_pairs, parse_constant=_reject_constant) if row[5] is not None else None
        except (ValueError, TypeError):
            raise StateConflict('invalid identity index') from None
        if row[5] is not None and not isinstance(value, dict):
            raise StateConflict('invalid identity index')
        if _wire(value) != _wire(_identities(state).get(url)):
            raise StateConflict('identity changed during lookup')
        return value

    def acquire(self):
        self._usable()
        if self.token is not None:
            raise StateConflict('writer already acquired')
        owner, _, _, _, _ = self._read()
        if owner is not None:
            raise StateBusy('writer already active or requires recovery')
        token = uuid.uuid4().hex
        rows = self._change('UPDATE atomic_state SET owner=? WHERE id=1 AND owner IS NULL RETURNING owner', (token,))
        if not rows:
            raise StateBusy('writer already active or requires recovery')
        self.token = token

    def _owned(self, revision):
        owner, current, state, _, _ = self._read()
        if self.token is None or owner != self.token or type(revision) is not int or revision != current:
            raise StateConflict('writer or revision changed')
        return state

    def save(self, state, revision):
        old = self._owned(revision)
        state = _copy_state(state)
        snapshot, safety = _split(state)
        previous_delivery = old.get('delivery_attempts', {})
        next_delivery = state.get('delivery_attempts', {})
        delivery_delta = {key: None for key in previous_delivery.keys() - next_delivery.keys()}
        delivery_delta.update({key: value for key, value in next_delivery.items()
                               if key not in previous_delivery or _wire(previous_delivery[key]) != _wire(value)})
        delivery_wire = _wire(next_delivery)
        before, after = _identities(old), _identities(state)
        delta = {key: None for key in before.keys() - after.keys()}
        delta.update({key: value for key, value in after.items()
                      if key not in before or _wire(before[key]) != _wire(value)})
        if snapshot == _split(old)[0] and not delivery_delta and not delta:
            return self._save_safety_value(safety, revision)
        if snapshot == _split(old)[0]:
            sql = ('UPDATE atomic_state SET revision=revision+1,safety=?,safety_digest=?,'
                   'identity_digest=?,identity_delta=?,delivery_digest=?,delivery_delta=? '
                   'WHERE id=1 AND owner=? AND revision=? RETURNING revision')
            params = (safety, _digest(safety), _digest(_wire(after)), _wire(delta),
                      _digest(delivery_wire), _wire(delivery_delta), self.token, revision)
        else:
            sql = ('UPDATE atomic_state SET revision=revision+1,snapshot=?,snapshot_digest=?,'
                   'safety=?,safety_digest=?,identity_delta=?,identity_digest=?,delivery_digest=?,delivery_delta=? '
                   'WHERE id=1 AND owner=? AND revision=? RETURNING revision')
            params = (snapshot, _digest(snapshot), safety, _digest(safety), _wire(delta),
                      _digest(_wire(after)), _digest(delivery_wire), _wire(delivery_delta), self.token, revision)
        rows = self._change(sql, params)
        if not rows:
            raise StateConflict('writer or revision changed')
        return rows[0][0]

    def save_safety(self, state, revision):
        self._owned(revision)
        state = _copy_state(state)
        _, safety = _split(state)
        return self._save_safety_value(safety, revision)

    def _save_safety_value(self, safety, revision):
        rows = self._change('UPDATE atomic_state SET revision=revision+1,safety=?,safety_digest=? '
                            'WHERE id=1 AND owner=? AND revision=? RETURNING revision',
                            (safety, _digest(safety), self.token, revision))
        if not rows:
            raise StateConflict('writer or revision changed')
        return rows[0][0]

    def recovery_checkpoint(self):
        owner, revision, state, _, _ = self._read()
        if owner is None:
            raise StateConflict('no writer to recover')
        return {'token': owner, 'revision': revision, 'digest': _digest(_wire(state))}

    def recover_lock(self, token, revision, digest, *, writers_stopped=False):
        if not writers_stopped or self.token is not None:
            raise StateConflict('verified writer stop required')
        owner, current, state, snapshot_digest, safety_digest = self._read()
        if (owner, current, _digest(_wire(state))) != (token, revision, digest):
            raise StateConflict('recovery checkpoint changed')
        rows = self._change('UPDATE atomic_state SET owner=NULL WHERE id=1 AND owner=? AND revision=? '
                            'AND snapshot_digest=? AND safety_digest=? AND delivery_digest=? AND identity_digest=? RETURNING id',
                            (token, revision, snapshot_digest, safety_digest,
                             _digest(_wire(state.get('delivery_attempts', {}))), _digest(_wire(_identities(state)))))
        if not rows:
            raise StateConflict('recovery checkpoint changed')

    def release(self):
        self._usable()
        owner, _, _, _, _ = self._read()
        if self.token is None or owner != self.token:
            raise StateConflict('writer changed')
        rows = self._change('UPDATE atomic_state SET owner=NULL WHERE id=1 AND owner=? RETURNING id', (self.token,))
        if not rows:
            raise StateConflict('writer changed')
        self.token = None
