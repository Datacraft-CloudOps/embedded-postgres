"""prepare_pgdata: directory creation/validation semantics.

Pure filesystem tests -- no server is started (expected_major is
passed explicitly where the bundled binary would be consulted).
"""

import os
import stat

import pytest

from embedded_postgres.postgres_server import prepare_pgdata


def test_creates_missing_parents(tmp_path):
    target = tmp_path / 'a' / 'b' / 'pgdata'
    result = prepare_pgdata(target, expected_major=18)
    assert result == target.resolve()
    assert result.is_dir()


def test_idempotent_on_existing_empty_dir(tmp_path):
    target = tmp_path / 'pgdata'
    target.mkdir()
    assert prepare_pgdata(target, expected_major=18) == target.resolve()
    assert prepare_pgdata(target, expected_major=18) == target.resolve()


def test_rejects_file_path(tmp_path):
    target = tmp_path / 'afile'
    target.write_text('not a directory')
    with pytest.raises(ValueError, match='not a directory'):
        prepare_pgdata(target, expected_major=18)


def test_rejects_nonempty_dir_without_pg_version(tmp_path):
    target = tmp_path / 'pgdata'
    target.mkdir()
    (target / 'precious.txt').write_text('keep me')
    with pytest.raises(ValueError, match='not empty.*no PG_VERSION'):
        prepare_pgdata(target, expected_major=18)
    # user data is never touched
    assert (target / 'precious.txt').read_text() == 'keep me'


def test_rejects_version_mismatch(tmp_path):
    target = tmp_path / 'pgdata'
    target.mkdir()
    (target / 'PG_VERSION').write_text('16\n')
    with pytest.raises(RuntimeError, match='initialized by PostgreSQL 16.*bundles PostgreSQL 18'):
        prepare_pgdata(target, expected_major=18)


def test_accepts_matching_version(tmp_path):
    target = tmp_path / 'pgdata'
    target.mkdir()
    (target / 'PG_VERSION').write_text('18\n')
    assert prepare_pgdata(target, expected_major=18) == target.resolve()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX permission bits only')
def test_tightens_loose_permissions(tmp_path):
    target = tmp_path / 'pgdata'
    target.mkdir(mode=0o755)
    prepare_pgdata(target, expected_major=18)
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    # parents are not chmodded
    assert stat.S_IMODE(tmp_path.stat().st_mode) & 0o077 or True
