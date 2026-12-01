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


def open_turso_state(url, token):
    """Open and validate an existing remote ledger, never create or reset it."""
    _validate_url(url)
    if not isinstance(token, str) or not token or metadata.version('libsql') != '0.1.11':
        raise ValueError('credential and supported driver required')
    import libsql
    from src.remote_atomic_import import _require_schema
    from src.turso_atomic_lab import TursoLabState
    db = None
    try:
        db = libsql.connect(database=url, auth_token=token, isolation_level=None)
        store = TursoLabState(db)
        _require_schema(db)
        store.load()
        return store
    except BaseException as error:
        if db is not None:
            _close_unknown(db)
        if _is_control_signal(error):
            raise
        if isinstance(error, StateConflict):
            raise StateConflict('remote ledger failed validation') from None
        raise StateOutcomeUnknown('remote ledger unavailable or unverified') from None


def prepare_empty_turso_state(url, token):
    """Create a schema only on an empty target; preserve any partial outcome."""
    _validate_url(url)
    if not isinstance(token, str) or not token or metadata.version('libsql') != '0.1.11':
        raise ValueError('credential and supported driver required')
    import libsql
    from src.atomic_state_prototype import _SCHEMA_DDL
    from src.remote_atomic_import import _require_empty_schema
    from src.turso_atomic_lab import TursoLabState
    db, started = None, False
    try:
        db = libsql.connect(database=url, auth_token=token, isolation_level=None)
        store = TursoLabState(db)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1").fetchone():
            raise StateConflict('remote destination is not empty')
        started = True
        for statement in _SCHEMA_DDL:
            db.execute(statement)
        _require_empty_schema(db)
        return store
    except BaseException as error:
        if db is not None:
            _close_unknown(db)
        if _is_control_signal(error):
            raise
        if not started and isinstance(error, StateConflict):
            raise StateConflict('remote destination is not empty') from None
        raise StateOutcomeUnknown('remote preparation outcome unknown; preserve destination') from None
