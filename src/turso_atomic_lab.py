"""Single-statement libSQL state adapter; live cutover requires verification."""
from importlib import metadata
import re

from src.atomic_state_prototype import AtomicState
from src.database_state import StateOutcomeUnknown


_SQL_TOKEN = re.compile(r"\s+|'(?:''|[^'])*'|[A-Za-z_][A-Za-z_0-9]*|[0-9]+|<>|!=|[(),.;=*+<>-]")


def _sql_tokens(sql):
    """Compare known schema SQL without changing string literal contents."""
    if not isinstance(sql, str) or len(sql) > 16384:
        raise ValueError('invalid schema SQL')
    tokens = []
    position = 0
    while position < len(sql):
        if sql.startswith('--', position) or sql.startswith('/*', position):
            raise ValueError('comments in schema SQL are unsupported')
        match = _SQL_TOKEN.match(sql, position)
        if match is None:
            raise ValueError('unsupported schema SQL')
        token = match.group()
        position = match.end()
        if token.isspace():
            continue
        tokens.append(token if token.startswith("'") else '<>' if token == '!=' else token.lower())
    return tuple(tokens)



class TursoLabState(AtomicState):
    def __init__(self, db):
        import libsql
        if (metadata.version('libsql') != '0.1.11' or not isinstance(db, libsql.Connection)
                or db.isolation_level is not None or db.in_transaction):
            raise ValueError('test adapter requires libsql 0.1.11 in autocommit mode')
        self.db, self.token, self.unknown = db, None, False

    def _change(self, sql, params):
        rows = super()._change(sql, params)
        if sql.startswith('UPDATE atomic_state SET owner=?'):
            expected = params[0]
        elif sql.startswith('UPDATE atomic_state SET revision=revision+1'):
            expected = params[-1] + 1
        elif sql.startswith('UPDATE atomic_state SET owner=NULL') or sql.startswith('INSERT INTO atomic_state'):
            expected = 1
        else:
            self.unknown = True
            raise StateOutcomeUnknown('unrecognized mutation; reopen and reconcile')
        if rows != [(expected,)] or type(rows[0][0]) is not type(expected):
            self.unknown = True
            raise StateOutcomeUnknown('mutation response uncertain; reopen and reconcile')
        return rows
