"""Offline ledger import primitive; this does not switch delivery authority.

Call only with the legacy writer stopped. The supplied DB-API connection must
provide real transactions; the selected remote driver requires separate live
verification before use. JSON remains authoritative until a coordinated cutover.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import sys
import tempfile
from asyncio import CancelledError
from itertools import islice
from pathlib import Path

from src.storage import load_state


def connect_remote(engine, url, auth_token):
    """Open a direct remote connection after independent account verification.

    The caller must first verify the database identity, engine, free plan, and
    enforceable zero-cost settings. This helper does not verify those facts and
    is deliberately not wired into the production runtime.
    """
    if engine not in ('turso', 'libsql') or not url or not auth_token:
        raise ValueError('explicit engine, database URL and token are required')
    if engine == 'turso':
        return importlib.import_module('turso_serverless').connect(url, auth_token=auth_token)
    return importlib.import_module('libsql').connect(database=url, auth_token=auth_token)


class MigrationConflict(RuntimeError):
    """The destination or source differs from a previous import."""


class MigrationOutcomeUnknown(RuntimeError):
    """Close the connection and reconcile the frozen source on a new one."""


def _is_control_signal(error):
    return isinstance(error, (KeyboardInterrupt, SystemExit, GeneratorExit, CancelledError))


def _close_unknown(db):
    """Best effort only; a failed close does not resolve the server outcome."""
    original = sys.exc_info()[1]
    try:
        close = getattr(db, 'close', None)
        if callable(close):
            close()
    except BaseException as error:
        if _is_control_signal(error) and not _is_control_signal(original):
            raise


def _wire(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _reject_constant(_):
    raise ValueError('non-finite JSON value')


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _validate_source_shape(data):
    if (not isinstance(data, dict) or type(data.get('version')) is not int
            or data['version'] != 2 or not isinstance(data.get('companies'), dict)):
        raise ValueError('expected a version 2 legacy ledger with companies')
    if 'freshness_evidence' in data:
        freshness = data['freshness_evidence']
        if not isinstance(freshness, dict) or any(
            key not in freshness or not isinstance(freshness[key], dict)
            for key in ('sources', 'jobs')
        ):
            raise ValueError('invalid freshness evidence')
        if any(not isinstance(row, dict) for row in freshness['jobs'].values()):
            raise ValueError('invalid freshness job record')
        for row in freshness['sources'].values():
            if not isinstance(row, dict):
                raise ValueError('invalid freshness source record')
            if 'urls' in row and (not isinstance(row['urls'], list) or
                                  any(not isinstance(url, str) for url in row['urls'])):
                raise ValueError('invalid freshness source URLs')


def _read_source(path):
    raw = Path(path).read_bytes()
    data = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    _validate_source_shape(data)
    # Validate the exact snapshot with the existing delivery-ledger validator,
    # never allowing its migration code to write the original file.
    with tempfile.TemporaryDirectory(prefix='jobbie-import-') as directory:
        copy = Path(directory) / 'source.json'
        copy.write_bytes(raw)
        load_state(str(copy), raise_on_corrupt=True, persist_migration=False)
    return raw, data


def _records(value, path=()):
    # Empty dictionaries need their own record. Every key is encoded, never
    # normalized, so historical identities and unknown fields survive exactly.
    if isinstance(value, dict) and value:
        for key, child in sorted(value.items()):
            yield from _records(child, path + (key,))
    else:
        yield _wire(list(path)), _wire(value)


def _tables_exist(db):
    rows = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('jobbie_legacy_import', 'jobbie_legacy_records')").fetchall()
    names = {row[0] for row in rows}
    if names and len(names) != 2:
        raise MigrationConflict('incomplete import schema')
    return bool(names)


def read_migrated(db):
    if not _tables_exist(db):
        return None
    row = db.execute('SELECT source_hash, content_hash FROM jobbie_legacy_import WHERE id=1').fetchone()
    if row is None:
        if db.execute('SELECT 1 FROM jobbie_legacy_records LIMIT 1').fetchone():
            raise MigrationConflict('incomplete import records')
        return None
    result = {}
    for encoded_path, encoded_value in db.execute('SELECT path, value FROM jobbie_legacy_records ORDER BY path').fetchall():
        path, value = json.loads(encoded_path), json.loads(encoded_value)
        if not path:
            raise MigrationConflict('invalid import path')
        node = result
        for part in path[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise MigrationConflict('conflicting import paths')
        if path[-1] in node:
            raise MigrationConflict('duplicate import path')
        node[path[-1]] = value
    if hashlib.sha256(_wire(result).encode()).hexdigest() != row[1]:
        raise MigrationConflict('import content failed reconciliation')
    return result


def migrate(db, source_path):
    """Atomically import an immutable v2 JSON snapshot; never modify the source.

    An uncertain commit must be reconciled by reopening the DB and rerunning
    against the same frozen source. A changed source or destination fails closed.
    """
    source_path = Path(source_path)
    raw, data = _read_source(source_path)
    source_hash = hashlib.sha256(raw).hexdigest()
    content_hash = hashlib.sha256(_wire(data).encode()).hexdigest()
    try:
        if _tables_exist(db):
            existing = read_migrated(db)
            if existing is not None:
                row = db.execute('SELECT source_hash, content_hash FROM jobbie_legacy_import WHERE id=1').fetchone()
                if (row[0] == source_hash and row[1] == content_hash
                        and _wire(existing) == _wire(data)):
                    if source_path.read_bytes() != raw:
                        raise MigrationConflict('source changed during reconciliation')
                    return 'already_imported'
                raise MigrationConflict('source or destination differs from previous import')
    except BaseException as error:
        if isinstance(error, Exception):
            raise
        _close_unknown(db)
        if _is_control_signal(error):
            raise
        raise MigrationOutcomeUnknown('preflight driver failure; reopen and inspect') from None
    try:
        db.execute('BEGIN')
        db.execute('CREATE TABLE IF NOT EXISTS jobbie_legacy_import (id INTEGER PRIMARY KEY, source_hash TEXT NOT NULL, content_hash TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS jobbie_legacy_records (path TEXT PRIMARY KEY, value TEXT NOT NULL)')
        if db.execute('SELECT 1 FROM jobbie_legacy_import LIMIT 1').fetchone() or db.execute('SELECT 1 FROM jobbie_legacy_records LIMIT 1').fetchone():
            raise MigrationConflict('destination is not empty')
        records = iter(_records(data))
        while batch := list(islice(records, 100)):
            placeholders = ','.join(['(?, ?)'] * len(batch))
            params = tuple(item for pair in batch for item in pair)
            db.execute('INSERT INTO jobbie_legacy_records(path, value) VALUES ' + placeholders, params)
        if source_path.read_bytes() != raw:
            raise MigrationConflict('source changed during import')
        db.execute('INSERT INTO jobbie_legacy_import(id, source_hash, content_hash) VALUES (1, ?, ?)', (source_hash, content_hash))
        if _wire(read_migrated(db)) != _wire(data):
            raise MigrationConflict('import reconciliation failed')
    except BaseException as error:
        if not isinstance(error, Exception):
            _close_unknown(db)
            if _is_control_signal(error):
                raise
            raise MigrationOutcomeUnknown('driver outcome unknown; reopen and reconcile') from None
        try:
            db.rollback()
        except BaseException as rollback_error:
            _close_unknown(db)
            if _is_control_signal(rollback_error):
                raise
            raise MigrationOutcomeUnknown('rollback outcome unknown; reopen and reconcile') from None
        raise
    try:
        db.commit()
    except BaseException as error:
        # A missing commit response cannot establish whether the server applied
        # it. Never issue rollback on this connection or retry blindly.
        _close_unknown(db)
        if _is_control_signal(error):
            raise
        raise MigrationOutcomeUnknown('commit outcome unknown; reopen and reconcile') from None
    return 'imported'
