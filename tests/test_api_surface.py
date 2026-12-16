"""Pure-logic tests: no PostgreSQL binaries, no server started.

These cover the pieces that used to be reachable only through a live server:
setting rendering, cleanup-mode resolution, identifier quoting, the PID list,
extension discovery, and the pytest plugin's option parsing.
"""

import json
import sys
from pathlib import Path

import pytest

import embedded_postgres
from embedded_postgres import extensions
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


# -- extension discovery -----------------------------------------------------
#
# The install tree is patched to a temporary directory so these stay pure: the
# logic is "read the control files PostgreSQL reads", which needs no build.

def _write_control(directory, name, version='1.0'):
    (directory / f'{name}.control').write_text(
        f"comment = '{name}'\ndefault_version = '{version}'\n")


@pytest.fixture
def fake_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(extensions, 'EXTENSION_DIR', tmp_path)
    return tmp_path


def test_list_extensions_reports_the_default_version(fake_tree):
    _write_control(fake_tree, 'vector', '0.8.6')
    _write_control(fake_tree, 'postgis', '3.6.4')
    assert extensions.list_extensions() == {'postgis': '3.6.4', 'vector': '0.8.6'}


def test_versioned_control_files_are_one_extension(fake_tree):
    """postgis--3.6.4.control and postgis.control name the same extension."""
    _write_control(fake_tree, 'postgis', '3.6.4')
    (fake_tree / 'postgis--3.5.0.control').write_text("default_version = '3.5.0'\n")
    assert extensions.list_extensions() == {'postgis': '3.6.4'}


def test_has_extension_accepts_the_project_name_and_any_case(fake_tree):
    _write_control(fake_tree, 'vector')
    for name in ('vector', 'pgvector', 'PGVector', 'vector.control', ' pgvector '):
        assert extensions.has_extension(name), name


def test_has_extension_is_false_for_anything_unbundled(fake_tree):
    _write_control(fake_tree, 'vector')
    assert not extensions.has_extension('timescaledb')


@pytest.mark.parametrize('given,expected', [
    ('pgvector', 'vector'),
    ('pg_vector', 'vector'),
    ('vector', 'vector'),
    ('h3-pg', 'h3'),
    ('h3_pg', 'h3'),
    ('PostGIS', 'postgis'),
])
def test_get_extension_create_name_resolves_aliases(fake_tree, given, expected):
    _write_control(fake_tree, 'vector')
    _write_control(fake_tree, 'h3')
    _write_control(fake_tree, 'postgis')
    assert extensions.get_extension_create_name(given) == expected


def test_get_extension_path_points_at_the_control_file(fake_tree):
    _write_control(fake_tree, 'vector')
    assert extensions.get_extension_path('pgvector') == fake_tree / 'vector.control'
    assert extensions.get_extension_path('nope') is None


def test_unknown_extension_suggests_the_close_name(fake_tree):
    _write_control(fake_tree, 'vector')
    with pytest.raises(ValueError, match='Did you mean'):
        extensions.get_extension_create_name('vectors')


def test_unbuilt_checkout_says_how_to_build_it(tmp_path, monkeypatch):
    monkeypatch.setattr(extensions, 'EXTENSION_DIR', tmp_path / 'missing')
    assert extensions.list_extensions() == {}
    assert not extensions.has_extension('vector')
    with pytest.raises(ValueError, match='make'):
        extensions.get_extension_create_name('vector')


@pytest.mark.skipif(not extensions.EXTENSION_DIR.is_dir(),
                    reason='extension tree not built in this checkout')
def test_the_shipped_wheel_bundles_what_the_readme_claims():
    names = extensions.list_extensions()
    assert len(names) > 40
    for expected in ('age', 'h3', 'ip4r', 'pg_cron', 'pg_partman', 'pgrouting',
                     'postgis', 'rum', 'vector'):
        assert expected in names, expected
    assert extensions.get_extension_create_name('pgvector') == 'vector'


# -- build and integration introspection -------------------------------------

def test_build_info_describes_the_wheel_without_a_server():
    info = embedded_postgres.build_info()
    assert info['postgres_version'] == '18.6'
    assert info['platform'] == sys.platform
    assert isinstance(info['extensions'], dict) and len(info['extensions']) > 40


def test_pg_config_reads_the_bundled_binary():
    libdir = embedded_postgres.pg_config('pkglibdir')
    assert libdir.endswith('lib')
    assert embedded_postgres.pg_config('pgxs').endswith('pgxs.mk')


def test_pgxs_env_points_make_at_this_wheel():
    env = embedded_postgres.pgxs_env({'PATH': '/usr/bin'})
    assert env['PG_CONFIG'].endswith('pg_config')
    assert env['PATH'].startswith(str(Path(env['PG_CONFIG']).parent))
    assert '/usr/bin' in env['PATH']


def test_pgxs_env_does_not_mutate_the_base_mapping():
    base = {'PATH': '/usr/bin'}
    embedded_postgres.pgxs_env(base)
    assert base == {'PATH': '/usr/bin'}


def test_list_servers_is_empty_before_anything_starts():
    assert embedded_postgres.list_servers() == []


def test_dsn_quoting_survives_awkward_passwords():
    from embedded_postgres.postgres_server import _quote_dsn_value
    assert _quote_dsn_value('password=plain') == 'password=plain'
    assert _quote_dsn_value("password=a b") == "password='a b'"
    assert _quote_dsn_value("password=it's") == "password='it\\'s'"
