import pytest
import embedded_postgres
import subprocess
import tempfile
from typing import Optional, Union
import multiprocessing as mp
import shutil
from pathlib import Path
import embedded_postgres.utils
import socket
from embedded_postgres.utils import find_suitable_port, process_is_running
import psutil
import platform
import sqlalchemy as sa
import datetime
from sqlalchemy_utils import database_exists, create_database
import logging
import os
from urllib.parse import quote

def _check_sqlalchemy_works(srv : embedded_postgres.PostgresServer):
    database_name = 'testdb'
    # get_uri() is a plain libpq URI on purpose; the driver is the test's choice. Name the one the
    # `test` extra installs: SQLAlchemy 2.1 maps a bare postgresql:// to psycopg (3), not psycopg2.
    uri = sa.engine.make_url(srv.get_uri(database_name)).set(drivername='postgresql+psycopg2')

    if not database_exists(uri):
        create_database(uri)

    engine = sa.create_engine(uri)
    conn = engine.connect()

    table_name = 'table_foo'
    with conn.begin():
        # if table exists already, drop it
        if engine.dialect.has_table(conn, table_name):
            conn.execute(sa.text(f"drop table {table_name};"))
        conn.execute(sa.text(f"create table {table_name} (id int);"))
        conn.execute(sa.text(f"insert into {table_name} values (1);"))
        cur = conn.execute(sa.text(f"select * from {table_name};"))
        result = cur.fetchone()
        assert result
        assert result[0] == 1

def _check_postmaster_info(pgdata : Path, postmaster_info : embedded_postgres.utils.PostmasterInfo):
    assert postmaster_info is not None
    assert postmaster_info.pgdata is not None
    assert postmaster_info.pgdata == pgdata

    assert postmaster_info.is_running()

    if postmaster_info.socket_dir is not None:
        assert postmaster_info.socket_dir.exists()
        assert postmaster_info.socket_path is not None
        assert postmaster_info.socket_path.exists()
        assert postmaster_info.socket_path.is_socket()


def _check_server(pg : embedded_postgres.PostgresServer) -> int:
    assert pg.pgdata.exists()
    postmaster_info = embedded_postgres.utils.PostmasterInfo.read_from_pgdata(pg.pgdata)
    assert postmaster_info is not None
    assert postmaster_info.pid is not None
    _check_postmaster_info(pg.pgdata, postmaster_info)

    ret = pg.psql("show data_directory;")
    # parse second row (first two are headers)
    ret_path = Path(ret.splitlines()[2].strip())
    assert pg.pgdata == ret_path
    _check_sqlalchemy_works(pg)
    return postmaster_info.pid

def _wait_pid_gone(pid : int, timeout : float = 10.0) -> bool:
    """ True once pid no longer exists.

        pg_ctl -w stop returns when the postmaster has exited, but the pid can
        linger as a zombie until its parent reaps it, and psutil.pid_exists
        counts zombies as running. Give the reaper a moment instead of
        asserting on a race.
    """
    import time
    deadline = time.time() + timeout
    while process_is_running(pid) and time.time() < deadline:
        time.sleep(0.1)
    return not process_is_running(pid)

def _kill_server(pid : Union[int,psutil.Process,None]) -> None:
    if pid is None:
        return
    elif isinstance(pid, psutil.Process):
        proc = pid
    else:
        try:
            proc = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return

    if proc.is_running():
        proc.terminate() # attempt cleaner shutdown
        try:
            proc.wait(3) # wait at most a few seconds
        except psutil.TimeoutExpired:
            pass

        if proc.is_running():
            proc.kill()

def test_get_port():
    address = '127.0.0.1'
    port = find_suitable_port(address)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    try:
        sock.bind((address, port))
    except OSError as err:
        if 'Address already in use' in str(err):
            raise RuntimeError(f"Port {port} is already in use.")
        raise err
    finally:
        sock.close()

def test_get_server():
    with tempfile.TemporaryDirectory() as tmpdir:
        pid = None
        try:
            # check case when initializing the pgdata dir
            with embedded_postgres.get_server(tmpdir) as pg:
                pid = _check_server(pg)

            assert _wait_pid_gone(pid)
            assert pg.pgdata.exists()

            # check case when pgdata dir is already initialized
            with embedded_postgres.get_server(tmpdir) as pg:
                pid = _check_server(pg)

            assert _wait_pid_gone(pid)
            assert pg.pgdata.exists()
        finally:
            _kill_server(pid)

def test_reentrant():
    with tempfile.TemporaryDirectory() as tmpdir:
        pid = None
        try:
            with embedded_postgres.get_server(tmpdir) as pg:
                pid = _check_server(pg)
                with embedded_postgres.get_server(tmpdir) as pg2:
                    assert pg2 is pg
                    _check_server(pg)

                _check_server(pg)

            assert _wait_pid_gone(pid)
            assert pg.pgdata.exists()
        finally:
            _kill_server(pid)

def _start_server_in_separate_process(pgdata, queue_in : Optional[mp.Queue], queue_out : mp.Queue, cleanup_mode : Optional[str]):
    with embedded_postgres.get_server(pgdata, cleanup_mode=cleanup_mode) as pg:
        pid = _check_server(pg)
        queue_out.put(pid)

        if queue_in is not None:
            _ = queue_in.get() # wait for signal
            return

def test_unix_domain_socket():
    if platform.system() == 'Windows':
        pytest.skip("This test is for unix domain sockets, which are not available on Windows.")

    long_prefix = '_'.join(['long'] + ['1234567890']*12)
    assert len(long_prefix) > 120
    prefixes = ['short', long_prefix]

    for prefix in prefixes:
        with tempfile.TemporaryDirectory(dir='/tmp/', prefix=prefix) as tmpdir:
            pid = None
            try:
                with embedded_postgres.get_server(tmpdir) as pg:
                    pid = _check_server(pg)

                assert _wait_pid_gone(pid)
                assert pg.pgdata.exists()
                if len(prefix) > 120:
                    assert str(tmpdir) not in pg.get_uri()
                else:
                    assert str(tmpdir) in pg.get_uri()
            finally:
                _kill_server(pid)

def test_pg_ctl():
    if platform.system() != 'Windows' and os.geteuid() == 0:
        # on Linux root, this test would fail.
        # we'd need to create a user etc to run the command, which is not worth it
        # embedded_postgres does this internally, but not worth it for this test
        pytest.skip("This test is not run as root on Linux.")

    with tempfile.TemporaryDirectory() as tmpdir:
        pid = None
        try:
            with embedded_postgres.get_server(tmpdir) as pg:
                output = embedded_postgres.pg_ctl(['status'], str(pg.pgdata))
                assert 'server is running' in output.splitlines()[0]

        finally:
            _kill_server(pid)

def test_stale_postmaster():
    """  To simulate a stale postmaster.pid file, we create a postmaster.pid file by starting a server,
        back the file up, then restore the backup to the original location after killing the server.
        ( our method to kill the server is graceful to avoid running out of shmem, but this seems to also
            remove the postmaster.pid file, so we need to go to these lengths to simulate a stale postmaster.pid file )
    """
    if platform.system() != 'Windows' and os.geteuid() == 0:
        # on Linux as root, this test fails bc of permissions for the postmaster.pid file
        # we simply skip it in this case, as in practice, the permissions issue would not occur
        pytest.skip("This test is not run as root on Linux.")

    with tempfile.TemporaryDirectory() as tmpdir:
        pid = None
        pid2 = None

        try:
            with embedded_postgres.get_server(tmpdir, cleanup_mode='stop') as pg:
                pid = _check_server(pg)
                pgdata = pg.pgdata
                postmaster_pid = pgdata / 'postmaster.pid'

                ## make a backup of the postmaster.pid file
                shutil.copy2(str(postmaster_pid), str(postmaster_pid) + '.bak')

            # restore the backup to gurantee a stale postmaster.pid file
            shutil.copy2(str(postmaster_pid) + '.bak', str(postmaster_pid))
            with embedded_postgres.get_server(tmpdir) as pg:
                pid2 = _check_server(pg)
        finally:
            _kill_server(pid)
            _kill_server(pid2)


def test_cleanup_delete():
    with tempfile.TemporaryDirectory() as tmpdir:
        pid = None
        try:
            with embedded_postgres.get_server(tmpdir, cleanup_mode='delete') as pg:
                pid = _check_server(pg)

            assert _wait_pid_gone(pid)
            assert not pg.pgdata.exists()
        finally:
            _kill_server(pid)

def test_cleanup_none():
    with tempfile.TemporaryDirectory() as tmpdir:
        pid = None
        try:
            with embedded_postgres.get_server(tmpdir, cleanup_mode=None) as pg:
                pid = _check_server(pg)

            assert process_is_running(pid)
            assert pg.pgdata.exists()
        finally:
            _kill_server(pid)

@pytest.fixture
def tmp_postgres():
    tmp_pg_data = tempfile.mkdtemp()
    with embedded_postgres.get_server(tmp_pg_data, cleanup_mode='delete') as pg:
        yield pg

@pytest.mark.skipif(platform.system() != "Windows", reason="Windows DLL resolution")
def test_windows_binaries_need_nothing_from_path():
    """Every shipped executable must start with a bare PATH: the MinGW runtime
    DLLs travel in bin/ (18.6.0–18.6.2 lacked libwinpthread-1.dll and died
    with 0xC0000135 outside Git Bash)."""
    import embedded_postgres._commands as commands

    bin_dir = Path(commands.POSTGRES_BIN_PATH)
    bare = {"PATH": str(Path(os.environ["SYSTEMROOT"]) / "System32"), "SYSTEMROOT": os.environ["SYSTEMROOT"]}
    for exe in ("postgres.exe", "initdb.exe", "pg_ctl.exe", "psql.exe", "pg_isready.exe", "createdb.exe"):
        result = subprocess.run([str(bin_dir / exe), "--version"], env=bare, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, f"{exe}: exit {result.returncode:#x}, stderr={result.stderr!r}"


def test_timezone_database(tmp_postgres):
    """share/timezone ships in the wheel: a named zone is accepted, UTC too.

    The 18.6.0/18.6.1 Windows wheels had no timezone database — the server
    knew only GMT and refused ``timezone = 'UTC'`` outright.
    """
    out = tmp_postgres.psql("set timezone to 'Europe/Kyiv'; show timezone;")
    assert "Europe/Kyiv" in out
    out = tmp_postgres.psql("set timezone to 'UTC'; show timezone;")
    assert "UTC" in out


def test_pgvector(tmp_postgres):
    ret = tmp_postgres.psql("CREATE EXTENSION vector;")
    assert ret.strip() == "CREATE EXTENSION"

def test_start_failure_log(caplog):
    """ Test server log contents are shown in python log when failures
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        with embedded_postgres.get_server(tmpdir) as _:
            pass

        ## now delete some files to make it fail
        for f in Path(tmpdir).glob('**/postgresql.conf'):
            f.unlink()

        with pytest.raises(subprocess.CalledProcessError):
            with embedded_postgres.get_server(tmpdir) as _:
                pass

        assert 'postgres: could not access the server configuration file' in caplog.text


def test_no_conflict():
    """ test we can start two servers on two different datadirs with no conflict (eg port conflict)
    """
    pid1 = None
    pid2 = None
    try:
        with tempfile.TemporaryDirectory() as tmpdir1, tempfile.TemporaryDirectory() as tmpdir2:
            with embedded_postgres.get_server(tmpdir1) as pg1, embedded_postgres.get_server(tmpdir2) as pg2:
                pid1 = _check_server(pg1)
                pid2 = _check_server(pg2)
    finally:
        _kill_server(pid1)
        _kill_server(pid2)


def _reuse_deleted_datadir(prefix: str):
    """ test common scenario where we repeatedly delete the datadir and start a new server on it """
    """ NB: currently this test is not reproducing the problem """
    # one can reproduce the problem by running the following in a loop:
    # python -c 'import pixeltable as pxt; pxt.Client()'; rm -rf ~/.pixeltable/; python -c 'import pixeltable as pxt; pxt.Client()'
    # which creates a database with more contents etc
    tmpdir = tempfile.mkdtemp(prefix=prefix)
    pgdata = Path(tmpdir) / 'pgdata'
    server_processes = []
    shmem_ids = []

    num_tries = 3
    try:
        for _ in range(num_tries):
            assert not pgdata.exists()

            queue_from_child = mp.Queue()
            child = mp.Process(target=_start_server_in_separate_process, args=(pgdata, None, queue_from_child, None))
            child.start()
            # wait for child to start server
            curr_pid = queue_from_child.get()
            child.join()
            server_proc = psutil.Process(curr_pid)
            assert server_proc.is_running()
            server_processes.append(server_proc)
            postmaster = embedded_postgres.utils.PostmasterInfo.read_from_pgdata(pgdata)

            if postmaster.shmget_id is not None:
                shmem_ids.append(postmaster.shmget_id)

            if platform.system() == 'Windows':
                # windows will not allow deletion of the directory while the server is running
                _kill_server(server_proc)

            shutil.rmtree(pgdata)
    finally:
        if platform.system() != 'Windows':
            # if sysv_ipc is installed (eg locally), remove the shared memory segment
            # done this way because of CI/CD issues with sysv_ipc
            # this avoids having to restart the machine to clear the shared memory
            try:
                import sysv_ipc
                do_shmem_cleanup = True
            except ImportError:
                do_shmem_cleanup = False
                logging.warning("sysv_ipc not installed, skipping shared memory cleanup...")

            if do_shmem_cleanup:
                for shmid in shmem_ids:
                    try:
                        sysv_ipc.remove_shared_memory(shmid)
                    except sysv_ipc.ExistentialError as e:
                        logging.info(f"shared memory already removed: {e}")

        for proc in server_processes:
            _kill_server(proc)

    shutil.rmtree(tmpdir)

def test_reuse_deleted_datadir_short():
    """ test that new server starts normally on same datadir after datadir is deleted
    """
    _reuse_deleted_datadir('short_prefix')

def test_reuse_deleted_datadir_long():
    """ test that new server starts normally on same datadir after datadir is deleted
    """
    long_prefix = '_'.join(['long_prefix'] + ['1234567890']*12)
    assert len(long_prefix) > 120
    _reuse_deleted_datadir(long_prefix)

def test_multiprocess_shared():
    """ Test that multiple processes can share the same server.

        1. get server in a child process,
        2. then, get server in the parent process
        3. then, exiting the child process
        4. checking the parent can still use the server.
    """
    pid = None
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_to_child = mp.Queue()
            queue_from_child = mp.Queue()
            child = mp.Process(target=_start_server_in_separate_process, args=(tmpdir,queue_to_child,queue_from_child, 'stop'))
            child.start()
            # wait for child to start server
            server_pid_child = queue_from_child.get()

            with embedded_postgres.get_server(tmpdir) as pg:
                server_pid_parent = _check_server(pg)
                assert server_pid_child == server_pid_parent

                # tell child to continue
                queue_to_child.put(None)
                child.join()

                # check server still works
                _check_server(pg)

            assert _wait_pid_gone(server_pid_parent)
    finally:
        _kill_server(pid)


# -- API added on top of the original surface --------------------------------

def test_ephemeral_server():
    """get_server() with no arguments: a temporary cluster, deleted on exit."""
    with embedded_postgres.get_server() as pg:
        pgdata = pg.pgdata
        _check_server(pg)
        assert pgdata.exists()
    assert not pgdata.exists()


def test_config_applied(tmp_path):
    with embedded_postgres.get_server(tmp_path / 'pgdata',
                                      config={'max_connections': '37', 'fsync': 'off'}) as pg:
        assert pg.psql('show max_connections;', tuples_only=True).strip() == '37'
        assert pg.psql('show fsync;', tuples_only=True).strip() == 'off'


def test_config_conflict_raises(tmp_path):
    pgdata = tmp_path / 'pgdata'
    first = embedded_postgres.get_server(pgdata, config={'max_connections': '40'})
    try:
        with pytest.raises(ValueError, match='already open with settings'):
            embedded_postgres.get_server(pgdata, config={'max_connections': '41'})
    finally:
        first.cleanup()


def test_cleanup_mode_conflict_raises(tmp_path):
    pgdata = tmp_path / 'pgdata'
    first = embedded_postgres.get_server(pgdata, cleanup_mode='stop')
    try:
        with pytest.raises(ValueError, match='already open with cleanup_mode'):
            embedded_postgres.get_server(pgdata, cleanup_mode='delete')
    finally:
        first.cleanup()


def test_get_uri_driver(tmp_path):
    with embedded_postgres.get_server(tmp_path / 'pgdata') as pg:
        assert pg.get_uri(driver='psycopg2').startswith('postgresql+psycopg2://')
        with pytest.raises(ValueError):
            pg.get_uri(driver='psycopg2; rm -rf /')


def test_new_database(tmp_path):
    with embedded_postgres.get_server(tmp_path / 'pgdata') as pg:
        with pg.new_database() as db:
            assert str(db) == db.name
            assert db.name in pg.psql('select datname from pg_database;')
            assert quote(db.name, safe='') in db.uri
            assert db.psql('select 1;', tuples_only=True).strip() == '1'
        assert not pg.database_exists(db.name)


def test_odd_database_name(tmp_path):
    """Database names with quotes, spaces and semicolons go through quoting,
    not string interpolation."""
    name = 'odd"; drop database postgres; -- name'
    with embedded_postgres.get_server(tmp_path / 'pgdata') as pg:
        pg.create_database(name)
        try:
            assert pg.database_exists(name)
            assert pg.psql('select 1;', database=name, tuples_only=True).strip() == '1'
        finally:
            pg.drop_database(name)


def test_dump_and_restore(tmp_path):
    with embedded_postgres.get_server(tmp_path / 'pgdata') as pg:
        pg.create_database('src')
        pg.psql('create table t (id int); insert into t values (7);', database='src')
        dump = pg.dump(tmp_path / 'src.dump', database='src')
        assert dump.exists() and dump.stat().st_size > 0

        pg.create_database('dst')
        pg.restore(dump, database='dst')
        assert pg.psql('select id from t;', database='dst', tuples_only=True).strip() == '7'


def test_restart_and_reload(tmp_path):
    with embedded_postgres.get_server(tmp_path / 'pgdata') as pg:
        first_pid = pg.get_pid()
        pg.restart()
        assert pg.get_pid() != first_pid
        pg.reload()
        assert pg.psql('select 1;', tuples_only=True).strip() == '1'


def test_psql_return_code_and_error_text(tmp_path):
    with embedded_postgres.get_server(tmp_path / 'pgdata') as pg:
        with pytest.raises(subprocess.CalledProcessError):
            pg.psql('select * from no_such_table;', on_error_stop=True)
        # without on_error_stop psql reports the error and exits 0
        assert pg.psql('select * from no_such_table;') == ''