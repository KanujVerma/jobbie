"""Direct Turso store selection; it does not initialize or migrate a database."""
from importlib import metadata
import re
from urllib.parse import urlsplit

from src.database_state import StateConflict, StateOutcomeUnknown
from src.turso_migration import _close_unknown, _is_control_signal


def _validate_url(url):
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError('explicit Turso URL required')
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        valid = (parsed.scheme == 'libsql' and parsed.username is None and parsed.password is None
                 and parsed.port is None and parsed.path in ('', '/') and not parsed.query and not parsed.fragment
                 and parsed.netloc == host and host.endswith('.turso.io') and '..' not in host
                 and not host.startswith('jobbie-safety-lab-')
                 and re.fullmatch(r'[a-z0-9][a-z0-9.-]*[a-z0-9]', host) is not None)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError('invalid Turso URL')


def _validate_runtime_access(url, token, *, require_stopped=False, writers_stopped=True):
    _validate_url(url)
    if ((require_stopped and writers_stopped is not True)
            or not isinstance(token, str) or not token or metadata.version('libsql') != '0.1.11'):
        raise ValueError(
            'stopped writers, credential and supported driver required'
            if require_stopped
            else 'credential and supported driver required'
        )


def _with_turso_store(url, token, operation, *, conflict_message, unknown_message):
    import libsql
    from src.turso_atomic_lab import TursoLabState
    db = None
    started = [False]
    def mark_started():
        started[0] = True
    try:
        db = libsql.connect(database=url, auth_token=token, isolation_level=None)
        store = TursoLabState(db)
        operation(db, store, mark_started)
        return store
    except BaseException as error:
        if db is not None:
            _close_unknown(db)
        if _is_control_signal(error):
            raise
        if not started[0] and isinstance(error, StateConflict):
            raise StateConflict(conflict_message) from None
        raise StateOutcomeUnknown(unknown_message) from None


def open_turso_state(url, token):
    """Open and validate an existing remote ledger, never create or reset it."""
    _validate_runtime_access(url, token)
    from src.remote_atomic_import import _require_schema

    def _open(db, store, _mark_started):
        _require_schema(db)
        store.load()

    return _with_turso_store(
        url, token, _open,
        conflict_message='remote ledger failed validation',
        unknown_message='remote ledger unavailable or unverified',
    )


def prepare_empty_turso_state(url, token):
    """Create a schema only on an empty target; preserve any partial outcome."""
    _validate_runtime_access(url, token)
    from src.atomic_state_prototype import _SCHEMA_DDL
    from src.remote_atomic_import import _require_empty_schema

    def _prepare(db, _store, mark_started):
        if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1").fetchone():
            raise StateConflict('remote destination is not empty')
        mark_started()
        for statement in _SCHEMA_DDL:
            db.execute(statement)
        _require_empty_schema(db)

    return _with_turso_store(
        url, token, _prepare,
        conflict_message='remote destination is not empty',
        unknown_message='remote preparation outcome unknown; preserve destination',
    )


def _empty_preparation_prefix(db):
    """Accept only an exact, empty prefix of our creation sequence."""
    from src.atomic_state_prototype import _SCHEMA_DDL
    from src.remote_atomic_import import _SCHEMA_NAMES
    from src.turso_atomic_lab import _sql_tokens

    rows = db.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'").fetchall()
    n = len(rows)
    if n > len(_SCHEMA_NAMES):
        raise StateConflict('unexpected preparation schema')
    expected = dict(zip(_SCHEMA_NAMES[:n], _SCHEMA_DDL[:n]))
    tables = {'atomic_state', 'atomic_identity', 'atomic_history', 'atomic_delivery'}
    if (len(expected) != n or {row[1] for row in rows} != set(expected)
            or any(kind != ('table' if name in tables else 'trigger')
                   or _sql_tokens(sql) != _sql_tokens(expected[name]) for kind, name, sql in rows)):
        raise StateConflict('unexpected preparation schema')
    for name in tables & set(expected):
        if db.execute('SELECT 1 FROM ' + name + ' LIMIT 1').fetchone() is not None:
            raise StateConflict('preparation destination is not empty')
    return n


def resume_empty_turso_preparation(url, token, *, writers_stopped=False):
    """Resume only a verified empty schema prefix; never modify existing data.

    A caller must independently stop all destination and legacy writers. Any
    failure after a schema statement begins is uncertain; close and inspect
    again with a new connection. This does not migrate an existing ledger.
    """
    _validate_runtime_access(url, token, require_stopped=True, writers_stopped=writers_stopped)
    from src.atomic_state_prototype import _SCHEMA_DDL
    from src.remote_atomic_import import _require_empty_schema

    def _resume(db, _store, mark_started):
        index = _empty_preparation_prefix(db)
        while index < len(_SCHEMA_DDL):
            if _empty_preparation_prefix(db) != index:
                raise StateConflict('preparation schema changed')
            mark_started()
            db.execute(_SCHEMA_DDL[index])
            index += 1
        _require_empty_schema(db)
        if _empty_preparation_prefix(db) != len(_SCHEMA_DDL):
            raise StateConflict('preparation schema changed')

    return _with_turso_store(
        url, token, _resume,
        conflict_message='destination is not a verified empty preparation',
        unknown_message='preparation outcome unknown; preserve destination',
    )
