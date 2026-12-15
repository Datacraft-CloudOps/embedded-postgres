"""pytest fixtures: one server per session, one database per test.

Registered automatically through the ``pytest11`` entry point, so installing
the package is enough::

    def test_something(pg_conn):
        assert pg_conn.execute("select 1").fetchone() == (1,)

Fixtures:

``pg``            session-scoped :class:`~embedded_postgres.PostgresServer`
``pg_uri``        session-scoped connection URI for the default database
``pg_database``   function-scoped fresh :class:`~embedded_postgres.Database`
``pg_conn``       function-scoped DBAPI connection to that database

Options:

``--pgdata=PATH``      use (or create) this cluster instead of a temporary one
``--pg-cleanup-mode``  auto (default), stop, delete or none
``--pg-config=K=V``    a PostgreSQL setting applied at start; repeatable
"""

from contextlib import suppress
from typing import Dict, Optional

import pytest

from .postgres_server import Database, PostgresServer, get_server

_CLEANUP_CHOICES = ('auto', 'stop', 'delete', 'none')


def pytest_addoption(parser) -> None:
    group = parser.getgroup('embedded-postgres')
    group.addoption(
        '--pgdata', dest='pgdata', default=None, metavar='PATH',
        help='cluster directory for the pg fixture (default: a temporary one, deleted afterwards)')
    group.addoption(
        '--pg-cleanup-mode', dest='pg_cleanup_mode', default='auto',
        choices=_CLEANUP_CHOICES,
        help='what to do with the cluster at session end (default: auto)')
    group.addoption(
        '--pg-config', dest='pg_config', action='append', default=[], metavar='KEY=VALUE',
        help='PostgreSQL setting applied at server start, e.g. fsync=off; repeatable')


def parse_config_items(items) -> Dict[str, str]:
    """Turn ``['a=1', 'b=2']`` into ``{'a': '1', 'b': '2'}``."""
    config = {}
    for item in items:
        key, sep, value = item.partition('=')
        key = key.strip()
        if not sep or not key:
            raise pytest.UsageError(f'--pg-config expects KEY=VALUE, got {item!r}')
        config[key] = value.strip()
    return config


def _cleanup_mode(config) -> Optional[str]:
    mode = config.getoption('pg_cleanup_mode')
    return None if mode == 'none' else mode


@pytest.fixture(scope='session')
def pg(request) -> PostgresServer:
    config = parse_config_items(request.config.getoption('pg_config'))
    with get_server(
        request.config.getoption('pgdata'),
        cleanup_mode=_cleanup_mode(request.config),
        config=config or None,
    ) as server:
        yield server


@pytest.fixture(scope='session')
def pg_uri(pg: PostgresServer) -> str:
    return pg.get_uri()


@pytest.fixture
def pg_database(pg: PostgresServer) -> Database:
    with pg.new_database() as database:
        yield database


@pytest.fixture
def pg_conn(pg_database: Database):
    connection = pg_database.connect()
    try:
        yield connection
    finally:
        with suppress(Exception):
            connection.rollback()
        with suppress(Exception):
            connection.close()
