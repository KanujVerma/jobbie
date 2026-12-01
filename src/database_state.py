"""Experimental DB-API ledger boundary; local SQLite runtime only.

Requires verified transactional semantics and externally stopped legacy writers.
A persistent writer token has no expiry. Recovery requires independent proof
that every previous writer has stopped and an exact current checkpoint.
SQLite tests do not establish remote driver correctness or safe cutover.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from functools import wraps

from src.turso_migration import read_migrated, _wire, _close_unknown, _is_control_signal


class StateBusy(RuntimeError):
    """A writer already owns the persistent lock."""


class StateConflict(RuntimeError):
    """The writer, revision or data no longer matches."""


class StateOutcomeUnknown(RuntimeError):
    """A commit may have succeeded; stop and reconcile on a new connection."""


def _guard_driver_failure(method):
    """Poison the writer on native panics or interruption without swallowing cancellation."""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except BaseException as error:
            if isinstance(error, Exception):
                raise
            self.unknown = True
            if _is_control_signal(error):
                raise
            raise StateOutcomeUnknown('driver outcome unknown; reopen and reconcile') from None
    return guarded


def _guard_initialization_failure(method):
    @wraps(method)
    def guarded(db, *args, **kwargs):
        try:
            return method(db, *args, **kwargs)
        except BaseException as error:
            if isinstance(error, Exception):
                raise
            _close_unknown(db)
            if _is_control_signal(error):
                raise
            raise StateOutcomeUnknown('driver outcome unknown; reopen and reconcile') from None
    return guarded


def _digest(payload):
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _identities(db, state):
    identities = state.get('alerted_urls', {})
    if not isinstance(identities, dict):
        raise StateConflict('invalid identity map')
    db.execute('DELETE FROM jobbie_identity')
    for url, value in identities.items():
        if not isinstance(url, str) or not isinstance(value, dict):
            raise StateConflict('invalid identity record')
        db.execute('INSERT INTO jobbie_identity(url, value) VALUES (?, ?)', (url, _wire(value)))


SAFETY_KEYS = ('provider_rate_limit_until', 'provider_requests_pending',
               'discord_rate_limit_until', 'discord_request_pending')


def _safety_value(state, key):
    return _wire({'present': key in state, 'value': state.get(key)})


def _safety_table(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobbie_safety'").fetchone())


def _safety_marker(db):
    return any(row[1] == 'safety_enabled' for row in db.execute('PRAGMA table_info(jobbie_state)').fetchall())


def _version_schema(db):
    marker = any(row[1] == 'version_enabled' for row in db.execute('PRAGMA table_info(jobbie_state)').fetchall())
    table = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobbie_version'").fetchone())
    if marker != table:
        raise StateConflict('incomplete version schema')
    return marker


def _advance_version(db, revision):
    db.execute('UPDATE jobbie_version SET revision=? WHERE id=1 AND revision=?', (revision + 1, revision))
    if db.execute('SELECT revision FROM jobbie_version WHERE id=1').fetchone() != (revision + 1,):
        raise StateConflict('conditional version update failed')


def _write_safety(db, state):
    for key in SAFETY_KEYS:
        value = _safety_value(state, key)
        db.execute('INSERT INTO jobbie_safety(key, value, digest) VALUES (?, ?, ?) '
                   'ON CONFLICT(key) DO UPDATE SET value=excluded.value, digest=excluded.digest '
                   'WHERE value<>excluded.value OR digest<>excluded.digest', (key, value, _digest(value)))


class DatabaseState:
    def __init__(self, db):
        self.db = db
        self.token = None
        self.unknown = False

    @staticmethod
    @_guard_initialization_failure
    def initialize(db):
        """Stage an already reconciled import, in one transaction; no cutover."""
        rollback_attempted = False
        try:
            db.execute('BEGIN')
            state = read_migrated(db)
            if state is None:
                raise StateConflict('verified import required')
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('jobbie_state', 'jobbie_writer', 'jobbie_identity')"
            ).fetchall()}
            if names:
                if names != {'jobbie_state', 'jobbie_writer', 'jobbie_identity'}:
                    raise StateConflict('incomplete state schema')
                payload = _wire(state)
                row = db.execute('SELECT revision, payload, digest FROM jobbie_state WHERE id=1').fetchone()
                identities = dict(db.execute('SELECT url, value FROM jobbie_identity').fetchall())
                expected = {url: _wire(value) for url, value in state.get('alerted_urls', {}).items()}
                if (row != (0, payload, _digest(payload)) or identities != expected or
                        db.execute('SELECT 1 FROM jobbie_writer LIMIT 1').fetchone()):
                    raise StateConflict('existing state cannot be reconciled as initial import')
                if _safety_table(db) != _safety_marker(db):
                    raise StateConflict('incomplete safety schema')
                if _version_schema(db):
                    if (db.execute('SELECT version_enabled FROM jobbie_state WHERE id=1').fetchone() != (1,) or
                            db.execute('SELECT revision FROM jobbie_version WHERE id=1').fetchone() != (0,)):
                        raise StateConflict('version differs from initial import')
                if _safety_table(db):
                    if db.execute('SELECT safety_enabled FROM jobbie_state WHERE id=1').fetchone() != (1,):
                        raise StateConflict('invalid safety schema marker')
                    safety = {key: (value, digest) for key, value, digest in db.execute(
                        'SELECT key, value, digest FROM jobbie_safety').fetchall()}
                    expected_safety = {key: (_safety_value(state, key), _digest(_safety_value(state, key)))
                                       for key in SAFETY_KEYS}
                    if safety != expected_safety:
                        raise StateConflict('safety state differs from initial import')
                rollback_attempted = True
                db.rollback()
                return 'already_initialized'
            db.execute('CREATE TABLE jobbie_state (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL)')
            db.execute('CREATE TABLE jobbie_writer (id INTEGER PRIMARY KEY, token TEXT NOT NULL)')
            db.execute('CREATE TABLE jobbie_identity (url TEXT PRIMARY KEY, value TEXT NOT NULL)')
            payload = _wire(state)
            db.execute('INSERT INTO jobbie_state VALUES (1, 0, ?, ?)', (payload, _digest(payload)))
            _identities(db, state)
        except Exception:
            if rollback_attempted:
                _close_unknown(db)
                raise StateOutcomeUnknown('rollback outcome unknown; reopen and reconcile') from None
            try:
                db.rollback()
            except Exception:
                _close_unknown(db)
                raise StateOutcomeUnknown('rollback outcome unknown; reopen and reconcile') from None
            raise
        try:
            db.commit()
        except Exception:
            _close_unknown(db)
            raise StateOutcomeUnknown('initialization outcome unknown; reopen and reconcile') from None
        return 'initialized'

    def _usable(self):
        if self.unknown:
            raise StateOutcomeUnknown('connection outcome unknown; reopen and reconcile')

    @_guard_driver_failure
    def _commit(self):
        try:
            self.db.commit()
        except Exception:
            self.unknown = True
            raise StateOutcomeUnknown('commit outcome unknown; reopen and reconcile') from None

    @_guard_driver_failure
    def _rollback(self):
        self._usable()
        try:
            self.db.rollback()
        except Exception:
            self.unknown = True
            raise StateOutcomeUnknown('rollback outcome unknown; reopen and reconcile') from None

    @_guard_driver_failure
    def load(self):
        self._usable()
        versioned_before = _version_schema(self.db)
        before = (self.db.execute('SELECT revision FROM jobbie_version WHERE id=1').fetchone()
                  if versioned_before else None)
        row = self.db.execute('SELECT revision, payload, digest FROM jobbie_state WHERE id=1').fetchone()
        if row is None or _digest(row[1]) != row[2]:
            raise StateConflict('missing or corrupt state')
        state = json.loads(row[1])
        has_safety = _safety_table(self.db)
        has_marker = _safety_marker(self.db)
        if has_safety != has_marker:
            raise StateConflict('incomplete safety schema')
        if has_safety:
            if self.db.execute('SELECT safety_enabled FROM jobbie_state WHERE id=1').fetchone() != (1,):
                raise StateConflict('invalid safety schema marker')
            values = {key: (value, digest) for key, value, digest in
                      self.db.execute('SELECT key, value, digest FROM jobbie_safety').fetchall()}
            if set(values) != set(SAFETY_KEYS):
                raise StateConflict('incomplete safety state')
            for key, (encoded, digest) in values.items():
                if _digest(encoded) != digest:
                    raise StateConflict('corrupt safety state')
                value = json.loads(encoded)
                if not isinstance(value, dict) or type(value.get('present')) is not bool or 'value' not in value:
                    raise StateConflict('invalid safety state')
                if value['present']:
                    state[key] = value['value']
                else:
                    state.pop(key, None)
        revision = row[0]
        versioned_after = _version_schema(self.db)
        if versioned_before != versioned_after:
            raise StateConflict('version schema changed during read')
        if versioned_after:
            if self.db.execute('SELECT version_enabled FROM jobbie_state WHERE id=1').fetchone() != (1,):
                raise StateConflict('invalid version schema marker')
            version = self.db.execute('SELECT revision FROM jobbie_version WHERE id=1').fetchone()
            if version is None or type(version[0]) is not int or version[0] < revision or version != before:
                raise StateConflict('invalid version')
            revision = version[0]
        return state, revision

    @_guard_driver_failure
    def identity(self, url):
        self._usable()
        row = self.db.execute('SELECT value FROM jobbie_identity WHERE url=?', (url,)).fetchone()
        return json.loads(row[0]) if row else None

    @_guard_driver_failure
    def acquire(self):
        self._usable()
        if self.token is not None:
            raise StateConflict('writer already acquired')
        token = uuid.uuid4().hex
        try:
            self.db.execute('BEGIN')
            if self.db.execute('SELECT 1 FROM jobbie_writer WHERE id=1').fetchone():
                raise StateBusy('writer already active or requires recovery')
            if not _safety_table(self.db):
                state, _ = self.load()
                self.db.execute('CREATE TABLE jobbie_safety (key TEXT PRIMARY KEY, value TEXT NOT NULL, digest TEXT NOT NULL)')
                _write_safety(self.db, state)
                self.db.execute('ALTER TABLE jobbie_state ADD COLUMN safety_enabled INTEGER NOT NULL DEFAULT 1')
            if not _version_schema(self.db):
                _, revision = self.load()
                self.db.execute('CREATE TABLE jobbie_version (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)')
                self.db.execute('INSERT INTO jobbie_version(id, revision) VALUES (1, ?)', (revision,))
                self.db.execute('ALTER TABLE jobbie_state ADD COLUMN version_enabled INTEGER NOT NULL DEFAULT 1')
            self.db.execute('INSERT INTO jobbie_writer(id, token) VALUES (1, ?)', (token,))
        except Exception:
            self._rollback()
            raise
        self._commit()
        self.token = token

    @_guard_driver_failure
    def save(self, state, revision):
        self._usable()
        if self.token is None:
            raise StateConflict('writer not acquired')
        payload = _wire(state)
        try:
            self.db.execute('BEGIN')
            owner = self.db.execute('SELECT token FROM jobbie_writer WHERE id=1').fetchone()
            old_state, current = self.load()
            if owner != (self.token,) or current != revision:
                raise StateConflict('writer or revision changed')
            snapshot_revision = self.db.execute('SELECT revision FROM jobbie_state WHERE id=1').fetchone()[0]
            self.db.execute('UPDATE jobbie_state SET revision=?, payload=?, digest=? '
                            'WHERE id=1 AND revision=? AND EXISTS '
                            '(SELECT 1 FROM jobbie_writer WHERE id=1 AND token=?)',
                            (revision + 1, payload, _digest(payload), snapshot_revision, self.token))
            changed = self.db.execute('SELECT revision, digest FROM jobbie_state WHERE id=1').fetchone()
            if changed != (revision + 1, _digest(payload)):
                raise StateConflict('conditional state update failed')
            old = old_state.get('alerted_urls', {})
            new = state.get('alerted_urls', {})
            if not isinstance(new, dict) or any(not isinstance(k, str) or not isinstance(v, dict) for k, v in new.items()):
                raise StateConflict('invalid identity map')
            for url in old.keys() - new.keys():
                self.db.execute('DELETE FROM jobbie_identity WHERE url=?', (url,))
            for url, value in new.items():
                if old.get(url) != value:
                    self.db.execute('INSERT INTO jobbie_identity(url, value) VALUES (?, ?) '
                                    'ON CONFLICT(url) DO UPDATE SET value=excluded.value', (url, _wire(value)))
            _write_safety(self.db, state)
            _advance_version(self.db, revision)
        except Exception:
            self._rollback()
            raise
        self._commit()
        return revision + 1

    @_guard_driver_failure
    def save_safety(self, state, revision):
        """Persist only rate-limit blockers, without touching the snapshot/index."""
        self._usable()
        if self.token is None:
            raise StateConflict('writer not acquired')
        try:
            self.db.execute('BEGIN')
            owner = self.db.execute('SELECT token FROM jobbie_writer WHERE id=1').fetchone()
            _, current = self.load()  # Validate both the snapshot and safety overlay.
            if owner != (self.token,) or current != revision:
                raise StateConflict('writer or revision changed')
            _write_safety(self.db, state)
            _advance_version(self.db, revision)
        except Exception:
            self._rollback()
            raise
        self._commit()
        return revision + 1

    @_guard_driver_failure
    def recovery_checkpoint(self):
        """Read a checkpoint for a stopped writer; includes safety overlays."""
        self._usable()
        row = self.db.execute('SELECT token FROM jobbie_writer WHERE id=1').fetchone()
        if row is None:
            raise StateConflict('no writer to recover')
        state, revision = self.load()
        return {'token': row[0], 'revision': revision, 'digest': _digest(_wire(state))}

    @_guard_driver_failure
    def recover_lock(self, token, revision, digest, *, writers_stopped=False):
        """Remove only the observed lock, never replace or reconcile delivery data.

        The caller must independently establish all previous writers are stopped.
        Unknown delivery and request outcomes remain blocked after recovery.
        """
        self._usable()
        if not writers_stopped or self.token is not None:
            raise StateConflict('verified writer stop required')
        try:
            self.db.execute('BEGIN')
            if self.recovery_checkpoint() != {'token': token, 'revision': revision, 'digest': digest}:
                raise StateConflict('recovery checkpoint changed')
            self.db.execute('DELETE FROM jobbie_writer WHERE id=1 AND token=?', (token,))
        except Exception:
            self._rollback()
            raise
        self._commit()

    @_guard_driver_failure
    def release(self):
        self._usable()
        if self.token is None:
            raise StateConflict('writer not acquired')
        try:
            self.db.execute('BEGIN')
            owner = self.db.execute('SELECT token FROM jobbie_writer WHERE id=1').fetchone()
            if owner != (self.token,):
                raise StateConflict('writer changed')
            self.db.execute('DELETE FROM jobbie_writer WHERE id=1 AND token=?', (self.token,))
        except Exception:
            self._rollback()
            raise
        self._commit()
        self.token = None
