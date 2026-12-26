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
    'delivery_digest TEXT NOT NULL, delivery_delta TEXT NOT NULL, history_digest TEXT NOT NULL, history_delta TEXT NOT NULL)',
    'CREATE TABLE atomic_identity (url TEXT PRIMARY KEY, value TEXT NOT NULL)',
    '''CREATE TRIGGER atomic_identity_insert AFTER INSERT ON atomic_state BEGIN
        INSERT INTO atomic_identity(url,value) SELECT key,value FROM json_each(NEW.identity_delta);
    END''',
    '''CREATE TRIGGER atomic_identity_update AFTER UPDATE OF identity_delta ON atomic_state BEGIN
        DELETE FROM atomic_identity WHERE url IN (SELECT key FROM json_each(NEW.identity_delta) WHERE type='null');
        INSERT INTO atomic_identity(url,value) SELECT key,value FROM json_each(NEW.identity_delta) WHERE type!='null'
        ON CONFLICT(url) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;
    END''',
    'CREATE TABLE atomic_history (kind TEXT NOT NULL, company TEXT NOT NULL, job_id TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(kind,company,job_id))',
    '''CREATE TRIGGER atomic_history_insert AFTER INSERT ON atomic_state BEGIN
        INSERT INTO atomic_history(kind,company,job_id,value)
        SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),json_extract(value,'$[3]') FROM json_each(NEW.history_delta);
    END''',
    '''CREATE TRIGGER atomic_history_update AFTER UPDATE OF history_delta ON atomic_state BEGIN
        DELETE FROM atomic_history WHERE (kind,company,job_id) IN (SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]') FROM json_each(NEW.history_delta) WHERE json_type(value,'$[3]')='null');
        INSERT INTO atomic_history(kind,company,job_id,value)
        SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),json_extract(value,'$[3]') FROM json_each(NEW.history_delta) WHERE json_type(value,'$[3]')!='null'
        ON CONFLICT(kind,company,job_id) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value;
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
    snapshot['companies'] = {company: {key: ({} if key == 'seen_jobs' else value)
                                      for key, value in row.items()}
                             for company, row in state['companies'].items()}
    if 'freshness_evidence' in state:
        snapshot['freshness_evidence'] = dict(state['freshness_evidence'], jobs={})
    safety = {k: state[k] for k in SAFETY_KEYS if k in state}
    return _wire(snapshot), _wire(safety)


def _history(state):
    rows = [['seen', company, job, value] for company, row in state['companies'].items()
            for job, value in row.get('seen_jobs', {}).items()]
    rows += [['freshness', '', url, value] for url, value in
             state.get('freshness_evidence', {}).get('jobs', {}).items()]
    return sorted(rows, key=lambda row: row[:3])


def _decode_history(records, digest):
    try:
        rows = [[kind, company, job, json.loads(value, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)]
                for kind, company, job, value in records]
        if _digest(_wire(rows)) != digest:
            raise ValueError('history digest mismatch')
        return rows
    except (ValueError, TypeError, UnicodeError):
        raise StateConflict('invalid job history') from None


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


def _decode_state(snapshot, snapshot_digest, safety, safety_digest, delivery, identities, history):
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
        companies = state.get('companies')
        if not isinstance(companies, dict) or any(not isinstance(row, dict) or
                ('seen_jobs' in row and row['seen_jobs'] != {}) for row in companies.values()):
            raise ValueError('invalid history placeholder')
        freshness = state.get('freshness_evidence')
        if freshness is not None and (not isinstance(freshness, dict) or freshness.get('jobs') != {}):
            raise ValueError('invalid freshness placeholder')
        for kind, company, job, value in history:
            if kind == 'seen':
                row = companies.get(company)
                if not isinstance(row, dict) or 'seen_jobs' not in row or job in row['seen_jobs']:
                    raise ValueError('unexpected history row')
                row['seen_jobs'][job] = value
            elif kind == 'freshness' and company == '' and freshness is not None and job not in freshness['jobs']:
                freshness['jobs'][job] = value
            else:
                raise ValueError('unexpected history row')
        state.update(overlay)
        _split(state)
        return state
    except (ValueError, TypeError, UnicodeError):
        raise StateConflict('invalid state or digest') from None


def _decode_index(records, digest, index_name):
    try:
        values = {key: json.loads(value, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
                  for key, value in records}
        if _digest(_wire(values)) != digest:
            raise ValueError('index digest mismatch')
        return values
    except (ValueError, TypeError, UnicodeError):
        raise StateConflict(f'invalid {index_name}') from None


def _read_history(db, digest):
    rows = db.execute('SELECT kind,company,job_id,value FROM atomic_history ORDER BY kind,company,job_id').fetchall()
    return _decode_history(rows, digest)


def _read_delivery(db, digest):
    return _decode_index(db.execute('SELECT url,value FROM atomic_delivery').fetchall(), digest, 'delivery records')


def _read_identities(db, digest):
    return _decode_index(db.execute('SELECT url,value FROM atomic_identity').fetchall(), digest, 'identity index')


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
            history = _wire(_history(state))
            db.execute('INSERT INTO atomic_state VALUES (1,NULL,0,?,?,?,?,?,?,?,?,?,?)',
                       (snapshot, _digest(snapshot), safety, _digest(safety), delta, _digest(delta),
                        _digest(deliveries), deliveries, _digest(history), history))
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

    def _read_owner(self):
        self._usable()
        row = self.db.execute(
            'SELECT owner,revision FROM atomic_state WHERE id=1'
        ).fetchone()
        if row is None or type(row[1]) is not int or row[1] < 0:
            raise StateConflict('invalid state row')
        return row[0], row[1]

    def _read_without_history(self):
        self._usable()
        row = self.db.execute(
            'SELECT owner,revision,snapshot,snapshot_digest,safety,safety_digest,'
            'delivery_digest,identity_digest,history_digest,'
            '(SELECT json_group_array(json_array(url,value)) FROM atomic_delivery),'
            '(SELECT json_group_array(json_array(url,value)) FROM atomic_identity) '
            'FROM atomic_state WHERE id=1'
        ).fetchone()
        if row is None or type(row[1]) is not int or row[1] < 0:
            raise StateConflict('invalid state row')
        (owner, revision, snapshot, snapshot_digest, safety, safety_digest,
         delivery_digest, identity_digest, history_digest, deliveries, identities) = row
        if not isinstance(history_digest, str) or len(history_digest) != 64:
            raise StateConflict('invalid history digest')
        try:
            deliveries, identities = map(json.loads, (deliveries, identities))
        except (TypeError, ValueError):
            raise StateConflict('invalid ledger indexes') from None
        _decode_state(snapshot, snapshot_digest, safety, safety_digest,
                      _decode_index(deliveries, delivery_digest, 'delivery records'),
                      _decode_index(identities, identity_digest, 'identity index'),
                      [])
        return owner, revision

    def _read(self):
        self._usable()
        # Each subquery sees the same transaction snapshot. Preserve the raw JSON
        # fields as strings so the normal decoders can check every stored digest.
        row = self.db.execute(
            'SELECT owner,revision,snapshot,snapshot_digest,safety,safety_digest,'
            'delivery_digest,identity_digest,history_digest,'
            '(SELECT json_group_array(json_array(url,value)) FROM atomic_delivery),'
            '(SELECT json_group_array(json_array(url,value)) FROM atomic_identity),'
            '(SELECT json_group_array(json_array(kind,company,job_id,value)) FROM ('
            ' SELECT kind,company,job_id,value FROM atomic_history ORDER BY kind,company,job_id)) '
            'FROM atomic_state WHERE id=1'
        ).fetchone()
        if row is None or type(row[1]) is not int or row[1] < 0:
            raise StateConflict('invalid state row')
        (owner, revision, snapshot, snapshot_digest, safety, safety_digest, delivery_digest,
         identity_digest, history_digest, deliveries, identities, history) = row
        try:
            deliveries, identities, history = map(json.loads, (deliveries, identities, history))
        except (TypeError, ValueError):
            raise StateConflict('invalid ledger indexes') from None
        state = _decode_state(snapshot, snapshot_digest, safety, safety_digest,
                              _decode_index(deliveries, delivery_digest, 'delivery records'),
                              _decode_index(identities, identity_digest, 'identity index'),
                              _decode_history(history, history_digest))
        return owner, revision, state, snapshot_digest, safety_digest

    def load(self):
        _, revision, state, _, _ = self._read()
        return state, revision

    def identity(self, url):
        self._usable()
        row = self.db.execute('SELECT s.revision,s.snapshot,s.snapshot_digest,s.safety,s.safety_digest,i.value,s.delivery_digest,s.identity_digest '
                              ',s.history_digest FROM atomic_state s LEFT JOIN atomic_identity i ON i.url=? WHERE s.id=1',
                              (url,)).fetchone()
        if row is None or type(row[0]) is not int or row[0] < 0:
            raise StateConflict('invalid state row')
        state = _decode_state(*row[1:5], _read_delivery(self.db, row[6]), _read_identities(self.db, row[7]), _read_history(self.db, row[8]))
        if self.db.execute('SELECT revision,delivery_digest,identity_digest,history_digest FROM atomic_state WHERE id=1').fetchone() != (row[0], row[6], row[7], row[8]):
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
        owner, _ = self._read_owner()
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
        old_snapshot, _ = _split(old)
        previous_delivery = old.get('delivery_attempts', {})
        next_delivery = state.get('delivery_attempts', {})
        delivery_delta = {key: None for key in previous_delivery.keys() - next_delivery.keys()}
        delivery_delta.update({key: value for key, value in next_delivery.items()
                               if key not in previous_delivery or _wire(previous_delivery[key]) != _wire(value)})
        delivery_wire = _wire(next_delivery)
        before, after = _identities(old), _identities(state)
        after_wire = _wire(after)
        delta = {key: None for key in before.keys() - after.keys()}
        delta.update({key: value for key, value in after.items()
                      if key not in before or _wire(before[key]) != _wire(value)})
        before_history = {(k, c, j): v for k, c, j, v in _history(old)}
        next_history = _history(state)
        after_history = {(k, c, j): v for k, c, j, v in next_history}
        history_delta = [[k, c, j, None] for k, c, j in sorted(before_history.keys() - after_history.keys())]
        history_delta += [[k, c, j, value] for (k, c, j), value in sorted(after_history.items())
                          if (k, c, j) not in before_history or _wire(before_history[k, c, j]) != _wire(value)]
        history_digest = _digest(_wire(next_history))
        if snapshot == old_snapshot and not delivery_delta and not delta and not history_delta:
            return self._save_safety_value(safety, revision)
        if snapshot == old_snapshot:
            sql = ('UPDATE atomic_state SET revision=revision+1,safety=?,safety_digest=?,'
                   'identity_digest=?,identity_delta=?,delivery_digest=?,delivery_delta=?,history_digest=?,history_delta=? '
                   'WHERE id=1 AND owner=? AND revision=? RETURNING revision')
            params = (safety, _digest(safety), _digest(after_wire), _wire(delta),
                      _digest(delivery_wire), _wire(delivery_delta), history_digest, _wire(history_delta), self.token, revision)
        else:
            sql = ('UPDATE atomic_state SET revision=revision+1,snapshot=?,snapshot_digest=?,'
                   'safety=?,safety_digest=?,identity_delta=?,identity_digest=?,delivery_digest=?,delivery_delta=?,history_digest=?,history_delta=? '
                   'WHERE id=1 AND owner=? AND revision=? RETURNING revision')
            params = (snapshot, _digest(snapshot), safety, _digest(safety), _wire(delta),
                      _digest(after_wire), _digest(delivery_wire), _wire(delivery_delta), history_digest, _wire(history_delta), self.token, revision)
        rows = self._change(sql, params)
        if not rows:
            raise StateConflict('writer or revision changed')
        return rows[0][0]

    def save_safety(self, state, revision):
        owner, current = self._read_without_history()
        if self.token is None or owner != self.token or type(revision) is not int or revision != current:
            raise StateConflict('writer or revision changed')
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
                            'AND snapshot_digest=? AND safety_digest=? AND delivery_digest=? AND identity_digest=? AND history_digest=? RETURNING id',
                            (token, revision, snapshot_digest, safety_digest,
                             _digest(_wire(state.get('delivery_attempts', {}))), _digest(_wire(_identities(state))), _digest(_wire(_history(state)))))
        if not rows:
            raise StateConflict('recovery checkpoint changed')

    def release(self):
        owner, _ = self._read_owner()
        if self.token is None or owner != self.token:
            raise StateConflict('writer changed')
        rows = self._change('UPDATE atomic_state SET owner=NULL WHERE id=1 AND owner=? RETURNING id', (self.token,))
        if not rows:
            raise StateConflict('writer changed')
        self.token = None
