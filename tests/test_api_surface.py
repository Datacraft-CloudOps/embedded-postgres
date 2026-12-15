"""Pure-logic tests: no PostgreSQL binaries, no server started.

These cover the pieces that used to be reachable only through a live server:
setting rendering, cleanup-mode resolution, identifier quoting, the PID list,
and the pytest plugin's option parsing.
"""

import json

import pytest

import embedded_postgres
from embedded_postgres.postgres_server import (
    _quote_ident,
    _resolve_cleanup_mode,
    render_postgres_opts,
)
from embedded_postgres.pytest_plugin import parse_config_items
from embedded_postgres.utils import DiskList


# -- settings rendering ------------------------------------------------------

def test_render_single_setting():
    assert render_postgres_opts({'max_connections': '50'}) == ['-c max_connections=50']


def test_render_preserves_order_and_dotted_names():
    opts = render_postgres_opts({'shared_preload_libraries': 'pg_cron,pg_stat_kcache',
                                 'pg_stat_statements.max': '10000'})
    assert opts == ['-c shared_preload_libraries=pg_cron,pg_stat_kcache',
                    '-c pg_stat_statements.max=10000']


def test_render_quotes_value_with_whitespace():
    assert render_postgres_opts({'log_line_prefix': '%m [%p] '}) == ['-c log_line_prefix="%m [%p] "']
    assert render_postgres_opts({'search_path': 'a, b'}) == ['-c search_path="a, b"']


def test_render_accepts_empty_and_numeric_values():
    assert render_postgres_opts({'fsync': 'off', 'max_connections': 200}) == [
        '-c fsync=off', '-c max_connections=200']


@pytest.mark.parametrize('bad_key', ['bad name', '1abc', 'a-b', '', 'a b'])
def test_render_rejects_bad_setting_names(bad_key):
    with pytest.raises(ValueError, match='invalid PostgreSQL setting name'):
        render_postgres_opts({bad_key: '1'})


@pytest.mark.parametrize('bad_value', ['x; rm -rf /', 'a|b', '$(whoami)', 'a`b`', 'a"b', 'a\nb', 'a&b'])
def test_render_rejects_shell_metacharacters(bad_value):
    with pytest.raises(ValueError, match='not safe'):
        render_postgres_opts({'search_path': bad_value})


# -- cleanup mode ------------------------------------------------------------

def test_auto_is_delete_for_ephemeral():
    assert _resolve_cleanup_mode('auto', ephemeral=True) == 'delete'


def test_auto_is_stop_for_supplied_pgdata():
    assert _resolve_cleanup_mode('auto', ephemeral=False) == 'stop'


@pytest.mark.parametrize('mode,expected', [('stop', 'stop'), ('delete', 'delete'), (None, None)])
def test_explicit_modes_pass_through(mode, expected):
    assert _resolve_cleanup_mode(mode, ephemeral=False) == expected


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError, match='cleanup_mode must be'):
        _resolve_cleanup_mode('destroy', ephemeral=False)


# -- identifiers -------------------------------------------------------------

def test_quote_ident_plain():
    assert _quote_ident('mydb') == '"mydb"'


def test_quote_ident_doubles_quotes_instead_of_breaking_out():
    assert _quote_ident('a"; drop database postgres; --') == '"a""; drop database postgres; --"'
    assert _quote_ident('with space') == '"with space"'


@pytest.mark.parametrize('bad', ['', None, 'a\x00b', 'a\nb'])
def test_quote_ident_rejects_unusable_names(bad):
    with pytest.raises(ValueError):
        _quote_ident(bad)


# -- PID list ----------------------------------------------------------------

def test_disklist_without_live_check_keeps_everything(tmp_path):
    path = tmp_path / 'pids.json'
    path.write_text('[1, 2, 3]')
    assert DiskList(path).get() == [1, 2, 3]


def test_disklist_drops_dead_pids_and_rewrites_the_file(tmp_path):
    path = tmp_path / 'pids.json'
    path.write_text('[1, 2, 3]')
    disk = DiskList(path, live_check=lambda pid: pid != 2)
    assert disk.get() == [1, 3]
    assert json.loads(path.read_text()) == [1, 3]


def test_disklist_add_and_remove(tmp_path):
    disk = DiskList(tmp_path / 'pids.json')
    assert disk.get_and_add(7) == []
    assert disk.get_and_add(8) == [7]
    assert disk.get_and_remove(7) == [7, 8]
    assert disk.get() == [8]


# -- pytest plugin -----------------------------------------------------------

def test_parse_config_items():
    assert parse_config_items(['fsync=off', 'shared_buffers=64MB']) == {
        'fsync': 'off', 'shared_buffers': '64MB'}


def test_parse_config_items_keeps_equals_in_value():
    assert parse_config_items(['a=b=c']) == {'a': 'b=c'}


@pytest.mark.parametrize('bad', ['fsync', '=off', ''])
def test_parse_config_items_rejects_malformed(bad):
    with pytest.raises(pytest.UsageError):
        parse_config_items([bad])


# -- command surface ---------------------------------------------------------

@pytest.mark.parametrize('name', ['initdb', 'pg_ctl', 'psql', 'pg_dump', 'pg_restore'])
def test_command_names_exist(name):
    """Present even when the binaries are not built, so imports keep working."""
    assert hasattr(embedded_postgres, name)
