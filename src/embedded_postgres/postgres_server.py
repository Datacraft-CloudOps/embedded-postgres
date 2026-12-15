"""Server lifecycle and the connection helpers built on it.

The public entry point is :func:`get_server`. It returns a :class:`PostgresServer`
that has already been initialised (``initdb``) and started, and that stops when
the last handle in the process tree is closed.
"""

from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Union
import atexit
import contextlib
import hashlib
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

import fasteners
import platformdirs
import psutil

from ._commands import POSTGRES_BIN_PATH, initdb, pg_ctl, pg_dump, pg_restore
from .utils import (
    DiskList, PostmasterInfo, find_suitable_port, find_suitable_socket_dir,
    process_is_running,
)

if platform.system() != 'Windows':
    from .utils import ensure_user_exists, ensure_prefix_permissions, ensure_folder_permissions

_logger = logging.getLogger('embedded_postgres')

# Runtime directory for lock files and (when pgdata paths are too long for
# AF_UNIX) the domain sockets.
_RUNTIME_PATH = platformdirs.user_runtime_path('embedded-postgres')

# A GUC name: letters, digits, underscores, plus the dots of extension-defined
# settings (e.g. pg_stat_statements.max).
_GUC_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_.]*$')
# Characters that must not reach the postgres command line pg_ctl builds (it
# runs it through a shell). Config values are passed as ``-c key=value``.
_GUC_UNSAFE_VALUE_RE = re.compile(r"""[\\"'`$;&|<>()\n\r]""")

#: cleanup_mode sentinel: 'delete' for an ephemeral (no pgdata given) server,
#: 'stop' for one on a caller-supplied directory.
AUTO_CLEANUP = 'auto'
_CLEANUP_MODES = (None, 'stop', 'delete')

# PostGIS transforms coordinates through PROJ, which reads proj.db from a
# prefix baked in at build time -- one that does not survive a wheel install.
# The bundled proj.db lives under share/proj; point PROJ_DATA at it when it is
# there (see _server_env).
PROJ_DATA_PATH = POSTGRES_BIN_PATH.parent.parent / 'share' / 'proj'

_BUNDLED_PG_MAJOR : Optional[int] = None

# One inter-process lock per pgdata directory, so unrelated clusters can start
# concurrently. fasteners locks are not reentrant: never acquire this twice in
# one call chain.
_locks : Dict[Path, 'fasteners.InterProcessLock'] = {}
_locks_mutex = threading.Lock()


def _lock_for(pgdata : Path) -> 'fasteners.InterProcessLock':
    with _locks_mutex:
        lock = _locks.get(pgdata)
        if lock is None:
            _RUNTIME_PATH.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(str(pgdata).encode('utf-8')).hexdigest()[:16]
            lock = fasteners.InterProcessLock(_RUNTIME_PATH / f'.pgdata-{digest}.lock')
            _locks[pgdata] = lock
        return lock


def _new_ephemeral_pgdata() -> Path:
    """A fresh directory, outside any mkdtemp tree, for a throwaway cluster.

    ``os.mkdir`` rather than ``tempfile.mkdtemp``: since CPython 3.12.4
    mkdtemp() creates a protected ACL on Windows (CVE-2024-4030) that
    PostgreSQL's restricted token cannot traverse when running as
    Administrator.
    """
    root = Path(tempfile.gettempdir()) / 'embedded-postgres'
    root.mkdir(parents=True, exist_ok=True)
    path = root / uuid.uuid4().hex
    path.mkdir()
    return path


def _resolve_cleanup_mode(cleanup_mode : Optional[str], *, ephemeral : bool) -> Optional[str]:
    """Map the 'auto' sentinel onto the mode appropriate for the pgdata source."""
    if cleanup_mode == AUTO_CLEANUP:
        return 'delete' if ephemeral else 'stop'
    if cleanup_mode in _CLEANUP_MODES:
        return cleanup_mode
    raise ValueError(
        f"cleanup_mode must be one of 'auto', 'stop', 'delete' or None, got {cleanup_mode!r}")


def _bundled_pg_major() -> int:
    """Major version of the bundled postgres binary (cached)."""
    global _BUNDLED_PG_MAJOR
    if _BUNDLED_PG_MAJOR is None:
        out = subprocess.check_output([str(POSTGRES_BIN_PATH / 'postgres'), '-V'], text=True)
        # "postgres (PostgreSQL) 18.6" -- the parenthesis sits between the name
        # and the number, so allow it.
        m = re.search(r'PostgreSQL\)?\s+(\d+)', out)
        if not m:
            raise RuntimeError(f'could not parse bundled postgres version from: {out.strip()!r}')
        _BUNDLED_PG_MAJOR = int(m.group(1))
    return _BUNDLED_PG_MAJOR


def _server_env() -> Optional[Dict[str, str]]:
    """Environment for the postmaster, or None to inherit the current one.

    Only set PROJ_DATA when PostGIS is actually bundled: PostGIS finds proj.db
    through PROJ's compiled-in prefix otherwise, and ST_Transform fails with
    "Cannot find proj.db" once the wheel is installed somewhere else.
    """
    if not PROJ_DATA_PATH.is_dir():
        return None
    return {**os.environ, 'PROJ_DATA': str(PROJ_DATA_PATH)}


def render_postgres_opts(config : Mapping[str, str]) -> List[str]:
    """Render a ``{setting: value}`` mapping as postgres ``-c`` options.

    Values are validated rather than escaped: they end up on the command line
    pg_ctl hands to postgres through a shell, so whitespace-free shell-safe
    values only. A value containing whitespace is double-quoted.
    """
    opts = []
    for key, value in config.items():
        key = str(key)
        if not _GUC_NAME_RE.match(key):
            raise ValueError(f'invalid PostgreSQL setting name: {key!r}')
        text = str(value)
        if _GUC_UNSAFE_VALUE_RE.search(text):
            raise ValueError(
                f'value for {key} contains a character that is not safe to pass '
                f'on the postgres command line: {text!r}')
        if any(char.isspace() for char in text):
            text = f'"{text}"'
        opts.append(f'-c {key}={text}')
    return opts


def prepare_pgdata(pgdata : Union[Path, str], expected_major : Optional[int] = None) -> Path:
    """Create and validate a pgdata directory. Idempotent and race-safe
    across processes (mkdir exist_ok).

    - Missing parents and the leaf are created automatically.
    - On POSIX the leaf is tightened to 0o700 when it has group/world
      access (PostgreSQL refuses data dirs more permissive than 0750).
      Only the leaf is chmodded, never parents.
    - A path that exists as a non-directory, a non-empty directory
      without PG_VERSION, or a pgdata initialized by a different
      PostgreSQL major raises a clear error instead of a cryptic
      initdb/server failure. User data is never deleted here.
    """
    pgdata = Path(pgdata).expanduser().resolve()
    if pgdata.exists() and not pgdata.is_dir():
        raise ValueError(f'pgdata path exists and is not a directory: {pgdata}')
    pgdata.mkdir(parents=True, exist_ok=True)
    if platform.system() != 'Windows' and pgdata.stat().st_mode & 0o077:
        pgdata.chmod(0o700)
    version_file = pgdata / 'PG_VERSION'
    if version_file.exists():
        found = version_file.read_text().strip()
        expected = str(expected_major if expected_major is not None else _bundled_pg_major())
        if found.split('.')[0] != expected:
            raise RuntimeError(
                f'pgdata at {pgdata} was initialized by PostgreSQL {found}, but this '
                f'embedded-postgres bundles PostgreSQL {expected}. Move the old pgdata '
                f'aside (or delete it) and retry, or upgrade with pg_upgrade.')
    else:
        entries = sorted(p.name for p in pgdata.iterdir())
        if entries:
            shown = ', '.join(entries[:5]) + (f', ... (+{len(entries) - 5} more)' if len(entries) > 5 else '')
            raise ValueError(
                f'pgdata directory {pgdata} exists, is not empty, and has no PG_VERSION '
                f'file, so it is not a PostgreSQL data directory (contains: {shown}). '
                f'Point pgdata at a new or empty directory.')
    return pgdata


def _quote_ident(name : str) -> str:
    """Quote an SQL identifier, doubling embedded double quotes."""
    if not isinstance(name, str) or not name:
        raise ValueError(f'identifier must be a non-empty string, got {name!r}')
    if '\x00' in name or '\n' in name or '\r' in name:
        raise ValueError(f'identifier contains a character that is not allowed: {name!r}')
    return '"' + name.replace('"', '""') + '"'


class Database:
    """A database on a :class:`PostgresServer`, from :meth:`PostgresServer.new_database`.

    ``str(db)`` is the database name, so it can be passed anywhere a name is
    expected.
    """

    def __init__(self, server : 'PostgresServer', name : str):
        self.server = server
        self.name = name

    @property
    def uri(self) -> str:
        """Connection URI for this database."""
        return self.server.get_uri(database=self.name)

    def connect(self, **kwargs):
        """Open a DBAPI connection to this database. See :meth:`PostgresServer.connect`."""
        return self.server.connect(database=self.name, **kwargs)

    def psql(self, command : str, **kwargs) -> str:
        """Run SQL against this database. See :meth:`PostgresServer.psql`."""
        return self.server.psql(command, database=self.name, **kwargs)

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f'Database({self.name!r})'


class PostgresServer:
    """ Provides a common interface for interacting with a server.
    """

    _instances : Dict[Path, 'PostgresServer'] = {}

    runtime_path : Path = _RUNTIME_PATH

    def __init__(self, pgdata : Path, *, cleanup_mode : Optional[str] = 'stop',
                 config : Optional[Mapping[str, str]] = None,
                 startup_timeout : float = 30.0):
        """ Initializes the postgresql server instance.
            Constructor is intended to be called directly, use get_server() instead.
        """
        assert cleanup_mode in _CLEANUP_MODES
        assert startup_timeout > 0

        self.pgdata = pgdata
        self.log = self.pgdata / 'log'
        self.config = dict(config or {})
        # Fail before initdb rather than at pg_ctl start.
        render_postgres_opts(self.config)
        self.startup_timeout = float(startup_timeout)
        self._lock = _lock_for(self.pgdata)

        # postgres user name, NB not the same as system user name
        self.system_user = None

        # note os.geteuid() is not available on windows, so must go after
        if platform.system() != 'Windows' and os.geteuid() == 0:
            # running as root
            # need a different system user to run as
            self.system_user = 'embedded_postgres'
            ensure_user_exists(self.system_user)

        self.postgres_user = "postgres"
        list_path = self.pgdata / '.handle_pids.json'
        # psutil.pid_exists: a killed holder must not pin the server forever.
        self.global_process_id_list = DiskList(list_path, live_check=psutil.pid_exists)
        self.cleanup_mode = cleanup_mode
        self._postmaster_info : Optional[PostmasterInfo] = None
        # Last info seen while running, kept after stop() so get_uri() still
        # returns the address the server had (pre-Task-1 behaviour; callers
        # and tests read the URI after the context manager exits).
        self._last_postmaster_info : Optional[PostmasterInfo] = None
        self._count = 0

        atexit.register(self._cleanup)
        with self._lock:
            self._instances[self.pgdata] = self
            self.ensure_pgdata_inited()
            self.ensure_postgres_running()
            self.global_process_id_list.get_and_add(os.getpid())

    def get_postmaster_info(self) -> PostmasterInfo:
        if self._postmaster_info is None:
            # stopped by us, or never started -- re-read once before failing
            self._postmaster_info = PostmasterInfo.read_from_pgdata(self.pgdata)
        if self._postmaster_info is None:
            raise RuntimeError(f'no postmaster.pid in {self.pgdata}: the server is not running')
        self._last_postmaster_info = self._postmaster_info
        return self._postmaster_info

    def get_pid(self) -> Optional[int]:
        """ Returns the pid of the postgresql server process.
            (First line of postmaster.pid file).
            If the server is not running, returns None.
        """
        try:
            return self.get_postmaster_info().pid
        except RuntimeError:
            return None

    def get_uri(self, database : Optional[str] = None, *, driver : Optional[str] = None) -> str:
        """ Returns a connection string for the postgresql server.

        ``driver`` produces a SQLAlchemy-style URL: ``get_uri(driver='psycopg2')``
        gives ``postgresql+psycopg2://...``.
        """
        try:
            info = self.get_postmaster_info()
        except RuntimeError:
            if self._last_postmaster_info is None:
                raise
            info = self._last_postmaster_info
        uri = info.get_uri(database=database)
        if driver is not None:
            if not re.match(r'^[A-Za-z0-9_]+$', driver):
                raise ValueError(f'invalid driver name: {driver!r}')
            uri = uri.replace('postgresql://', f'postgresql+{driver}://', 1)
        return uri

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Ensure the server is running, starting it if needed."""
        with self._lock:
            self.ensure_postgres_running()

    def stop(self) -> None:
        """Stop the server. The pgdata directory is left in place.

        Affects every process sharing this server; use :meth:`cleanup` to also
        release this handle.
        """
        with self._lock:
            self._stop_locked()

    def restart(self) -> None:
        """Stop and start the server, picking up settings that need a restart."""
        self.stop()
        self.start()

    def reload(self) -> None:
        """Reload configuration (SIGHUP) without restarting."""
        pg_ctl(['reload'], pgdata=self.pgdata, user=self.system_user)

    def _stop_locked(self) -> None:
        info = self._postmaster_info
        if info is not None and info.process is not None and info.process.is_running():
            try:
                pg_ctl(['-w', 'stop'], pgdata=self.pgdata, user=self.system_user)
            except subprocess.CalledProcessError:
                # somehow the server is already stopped.
                _logger.warning("pg_ctl stop failed, killing pid %s instead", info.pid)
                info.process.terminate()
                try:
                    info.process.wait(2)
                except psutil.TimeoutExpired:
                    pass
                if info.process.is_running():
                    info.process.kill()
        if info is not None:
            self._last_postmaster_info = info
        self._postmaster_info = None

    def ensure_pgdata_inited(self) -> None:
        """ Initializes the pgdata directory if it is not already initialized.
        """
        if platform.system() != 'Windows' and os.geteuid() == 0:
            import pwd
            import stat
            assert self.system_user is not None
            ensure_prefix_permissions(self.pgdata)
            ensure_prefix_permissions(POSTGRES_BIN_PATH)

            read_perm = stat.S_IRGRP | stat.S_IROTH
            execute_perm = stat.S_IXGRP | stat.S_IXOTH
            # for envs like cibuildwheel docker, where the user is has no permission otherwise
            ensure_folder_permissions(POSTGRES_BIN_PATH, execute_perm | read_perm)
            ensure_folder_permissions(POSTGRES_BIN_PATH.parent / 'lib', read_perm)

            os.chown(self.pgdata, pwd.getpwnam(self.system_user).pw_uid,
                        pwd.getpwnam(self.system_user).pw_gid)

        if not (self.pgdata / 'PG_VERSION').exists(): # making a new PGDATA
            # First ensure there are no left-over servers on a previous version of the same pgdata path,
            # which does happen on Mac/Linux if the previous pgdata was deleted without stopping the server process
            # (the old server continues running for some time, sometimes indefinitely)
            #
            # It is likely the old server could also corrupt the data beyond the socket file, so it is best to kill it.
            # This must be done before initdb to ensure no race conditions with the old server.
            #
            # Since we do not know PID information of the old server, we stop all servers with the same pgdata path.
            # way to test this: python -c 'import pixeltable as pxt; pxt.Client()'; rm -rf ~/.pixeltable/; python -c 'import pixeltable as pxt; pxt.Client()'
            _logger.info(f'no PG_VERSION file found within {self.pgdata}. Initializing pgdata')
            for proc in psutil.process_iter(attrs=['name', 'cmdline']):
                if proc.info['name'] == 'postgres':
                    if proc.info['cmdline'] is not None and str(self.pgdata) in proc.info['cmdline']:
                        _logger.info(f"Found a running postgres server with same pgdata: {proc.as_dict(attrs=['name', 'pid', 'cmdline'])=}.\
                                            Assuming it is a leftover from a previous run on a different version of the same pgdata path, killing it.")
                        proc.terminate()
                        try:
                            proc.wait(2) # wait at most a second
                        except psutil.TimeoutExpired:
                            pass
                        if proc.is_running():
                            proc.kill()
                        assert not proc.is_running()

            initdb(['--auth=trust', '--auth-local=trust', '--encoding=utf8', '-U', self.postgres_user], pgdata=self.pgdata,
                    user=self.system_user)
        else:
            _logger.info('PG_VERSION file found, skipping initdb')

    def ensure_postgres_running(self) -> None:
        """ pre condition: pgdata is initialized, being run with lock.
            post condition: self._postmaster_info is set.
        """
        postmaster_info = PostmasterInfo.read_from_pgdata(self.pgdata)
        if postmaster_info is not None and postmaster_info.is_running():
            _logger.info(f"a postgres server is already running: {postmaster_info=} {postmaster_info.process=}")
            self._postmaster_info = postmaster_info
            if postmaster_info.status != 'ready':
                self._wait_until_ready()
        else:
            if postmaster_info is not None and not postmaster_info.is_running():
                _logger.info(f"found a postmaster.pid file, but the server is not running: {postmaster_info=}")
            if postmaster_info is None:
                _logger.info(f"no postmaster.pid file found in {self.pgdata}")
            self._start()

        _logger.info(f"Now asserting server is running {self._postmaster_info=}")
        assert self._postmaster_info is not None
        assert self._postmaster_info.is_running()
        assert self._postmaster_info.status == 'ready'

    def _start(self) -> None:
        """Start the server with pg_ctl. pre condition: lock held, no server running."""
        if platform.system() != 'Windows':
            # use sockets to avoid any future conflict with port numbers
            socket_dir = find_suitable_socket_dir(self.pgdata, _RUNTIME_PATH)

            if self.system_user is not None and socket_dir != self.pgdata:
                ensure_prefix_permissions(socket_dir)
                socket_dir.chmod(0o777)

            opts = ['-h ""',  # no listening on any IP addresses (forwarded to postgres exec) see man postgres for -hj
                    f'-k {socket_dir}']  # socket option (forwarded to postgres exec) see man postgres for -k
        else:  # Windows,
            # socket.AF_UNIX is undefined when running on Windows, so default to a port
            host = "127.0.0.1"
            port = find_suitable_port(host)
            opts = [f'-h "{host}"', f'-p {port}']

        # Settings from config=, as -c key=value (forwarded to postgres exec).
        opts.extend(render_postgres_opts(self.config))

        # One -o, joined: pg_ctl passes it to the postmaster through a shell,
        # and this avoids relying on how repeated -o options combine.
        pg_ctl_args = ['-w',  # wait for server to start
                '-o', ' '.join(opts),
                '-l', str(self.log), # log location: set to pgdata dir also
                'start' # action
        ]

        try:
            _logger.info(f"running pg_ctl... {pg_ctl_args=}")
            pg_ctl(pg_ctl_args, pgdata=self.pgdata, user=self.system_user, timeout=self.startup_timeout,
                   env=_server_env())
        except subprocess.CalledProcessError as err:
            _logger.error(f"Failed to start server.\nShowing contents of postgres server log ({self.log.absolute()}) below:\n{self.log_text()}")
            raise err
        except subprocess.TimeoutExpired as err:
            _logger.error(f"Timeout starting server.\nShowing contents of postgres server log ({self.log.absolute()}) below:\n{self.log_text()}")
            raise err

        self._wait_until_ready()

    def _wait_until_ready(self) -> None:
        """Poll postmaster.pid until the server reports ready, or give up."""
        deadline = time.monotonic() + self.startup_timeout
        while True:
            # in Windows, when there is a postmaster.pid,  init_ctl seems to return
            # but the file is not immediately updated, here we wait until the file shows
            # a new running server. see test_stale_postmaster
            pinfo = PostmasterInfo.read_from_pgdata(self.pgdata)
            if pinfo is not None and pinfo.is_running() and pinfo.status == 'ready':
                self._postmaster_info = pinfo
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f'postgres in {self.pgdata} did not become ready within '
                    f'{self.startup_timeout:g}s. Server log tail:\n{self.log_tail()}')
            _logger.info(f'not ready yet... waiting a bit more... {pinfo=}')
            time.sleep(0.1)

    def _cleanup(self) -> None:
        with self._lock:
            pids = self.global_process_id_list.get_and_remove(os.getpid())
            _logger.info(f"exiting {os.getpid()} remaining {pids=}")
            if pids != [os.getpid()]: # includes case where already cleaned up
                return

            _logger.info(f"cleaning last handle for server: {self.pgdata}")
            # last handle is being removed
            self._instances.pop(self.pgdata, None)
            try:
                if self.cleanup_mode is None: # done
                    return

                assert self.cleanup_mode in ['stop', 'delete']
                self._stop_locked()

                if self.cleanup_mode == 'delete':
                    shutil.rmtree(str(self.pgdata))
            finally:
                atexit.unregister(self._cleanup)

    # -- SQL ----------------------------------------------------------------

    def psql(self, command : str, *, database : Optional[str] = None, check : bool = True,
             on_error_stop : bool = False, tuples_only : bool = False,
             variables : Optional[Mapping[str, str]] = None,
             timeout : Optional[float] = None) -> str:
        """ Run a psql command on this server. The command is passed to psql via stdin.

        Args:
            database: database to connect to; defaults to the postgres database.
            check: raise subprocess.CalledProcessError on a non-zero exit.
            on_error_stop: stop at the first SQL error and exit non-zero (psql
                otherwise reports the error and carries on).
            tuples_only: -tA, i.e. values only, no headers or row counts.
            variables: psql -v variables, referenced in SQL as :'name'.
            timeout: seconds.

        Returns stdout. SQL errors go to psql's stderr and, unless
        ``on_error_stop`` is set, do not change the exit status.
        """
        executable = POSTGRES_BIN_PATH / 'psql'
        args = [str(executable), '-X', '-d', self.get_uri(database=database)]
        if tuples_only:
            args.append('-tA')
        if on_error_stop:
            args.extend(['-v', 'ON_ERROR_STOP=1'])
        for key, value in (variables or {}).items():
            args.extend(['-v', f'{key}={value}'])

        result = subprocess.run(args, input=command, text=True, capture_output=True,
                                check=check, timeout=timeout)
        return result.stdout

    def connect(self, database : Optional[str] = None, *, driver : Optional[str] = None, **kwargs):
        """Open a DBAPI connection to this server.

        Uses psycopg (3) when installed, otherwise psycopg2; ``driver`` forces
        one of them. Extra keyword arguments go to the driver's ``connect``.
        """
        dsn = self.get_uri(database=database)
        errors = []
        for candidate in ([driver] if driver else ['psycopg', 'psycopg2']):
            module = _load_driver(candidate, errors)
            if module is None:
                continue
            kwargs.setdefault('autocommit', False)
            return module.connect(dsn, **kwargs)
        raise ImportError(
            'connecting needs a PostgreSQL driver. Install one, e.g. '
            "`pip install 'embedded-postgres[connect]'` (psycopg 3) or psycopg2-binary. "
            f'Tried: {", ".join(errors)}')

    def create_database(self, name : str, *, template : Optional[str] = 'template0',
                        owner : Optional[str] = None, if_not_exists : bool = False) -> str:
        """Create a database. Returns its name."""
        if if_not_exists and self.database_exists(name):
            return name
        sql = f'CREATE DATABASE {_quote_ident(name)}'
        if owner is not None:
            sql += f' OWNER {_quote_ident(owner)}'
        if template is not None:
            sql += f' TEMPLATE {_quote_ident(template)}'
        self.psql(sql + ';', on_error_stop=True)
        return name

    def database_exists(self, name : str) -> bool:
        """Whether a database with this name exists."""
        out = self.psql("select 1 from pg_database where datname = :'name';",
                        variables={'name': name}, tuples_only=True)
        return out.strip() == '1'

    def drop_database(self, name : str, *, if_exists : bool = True, force : bool = True) -> None:
        """Drop a database, terminating its connections when ``force``."""
        sql = 'DROP DATABASE '
        if if_exists:
            sql += 'IF EXISTS '
        sql += _quote_ident(name)
        if force:
            sql += ' WITH (FORCE)'  # PostgreSQL 13+
        self.psql(sql + ';', on_error_stop=True)

    @contextlib.contextmanager
    def new_database(self, *, template : str = 'template0', prefix : str = 'test') -> Iterator[Database]:
        """Create a uniquely named database and drop it on exit.

        Cloning template0 takes tens of milliseconds, so this is the cheap way
        to give each test its own isolation without restarting the server.
        """
        name = f'{prefix}_{uuid.uuid4().hex[:12]}'
        self.create_database(name, template=template)
        try:
            yield Database(self, name)
        finally:
            try:
                self.drop_database(name, if_exists=True, force=True)
            except subprocess.CalledProcessError as err:
                _logger.warning(f'could not drop database {name}: {err}')

    # -- backup -------------------------------------------------------------

    def dump(self, path : Union[Path, str], *, database : Optional[str] = None,
             format : str = 'custom', extra_args : Optional[List[str]] = None) -> Path:
        """Dump a database with the bundled pg_dump. Returns the written path."""
        formats = {'custom': 'c', 'plain': 'p', 'directory': 'd', 'tar': 't'}
        if format not in formats:
            raise ValueError(f"format must be one of {sorted(formats)}, got {format!r}")
        target = Path(path)
        args = ['-F', formats[format], '-f', str(target), '-d', self.get_uri(database=database)]
        args.extend(extra_args or [])
        pg_dump(args)
        return target

    def restore(self, path : Union[Path, str], *, database : Optional[str] = None,
                clean : bool = True, extra_args : Optional[List[str]] = None) -> None:
        """Restore a dump made by :meth:`dump`.

        ``.sql`` files (a plain-text dump) are fed to psql; anything else goes
        through pg_restore.
        """
        source = Path(path)
        if source.suffix == '.sql':
            self.psql(source.read_text(), database=database, on_error_stop=True)
            return
        args = ['-d', self.get_uri(database=database)]
        if clean:
            args.extend(['--clean', '--if-exists'])
        args.extend(extra_args or [])
        args.append(str(source))
        pg_restore(args)

    # -- logs ---------------------------------------------------------------

    def log_text(self) -> str:
        """The server log, or an empty string if it has not been written yet."""
        try:
            return self.log.read_text(errors='replace')
        except FileNotFoundError:
            return ''

    def log_tail(self, lines : int = 40) -> str:
        """The last ``lines`` lines of the server log."""
        return '\n'.join(self.log_text().splitlines()[-lines:])

    # -- handle lifetime ----------------------------------------------------

    def __enter__(self):
        self._count += 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._count -= 1
        if self._count <= 0:
            self._cleanup()

    def cleanup(self) -> None:
        """ Release this handle: stop the server (and delete pgdata if asked)
        once no other handle in any process is left.
        """
        self._cleanup()


def _load_driver(name : str, errors : List[str]):
    try:
        return __import__(name)
    except ImportError as err:
        errors.append(f'{name}: {err}')
        return None


def get_server(pgdata : Optional[Union[Path, str]] = None,
               cleanup_mode : Optional[str] = AUTO_CLEANUP,
               *,
               config : Optional[Mapping[str, str]] = None,
               startup_timeout : float = 30.0) -> PostgresServer:
    """ Returns handle to postgresql server instance for the given pgdata directory.

    Args:
        pgdata: pgdata directory. If omitted, a fresh directory under the
            system temporary directory is created and deleted when the last
            handle is closed.
        cleanup_mode: what happens when the last handle in every process is
            closed. ``'auto'`` (default) means ``'delete'`` for an ephemeral
            server and ``'stop'`` when pgdata was supplied. ``'stop'`` leaves
            the data directory in place, ``'delete'`` removes it, ``None``
            leaves the server running.
        config: PostgreSQL settings applied at start, e.g.
            ``{'shared_preload_libraries': 'pg_cron,pg_stat_kcache'}``. These
            need a restart to change; asking for different settings on an
            already-open server raises.
        startup_timeout: seconds to wait for the server to report ready.

    Typical uses::

        with embedded_postgres.get_server() as pg:      # throwaway
            print(pg.get_uri())

        with embedded_postgres.get_server('/var/lib/app') as pg:  # persistent
            ...
    """
    ephemeral = pgdata is None
    if ephemeral:
        pgdata = _new_ephemeral_pgdata()
    resolved = prepare_pgdata(pgdata)
    mode = _resolve_cleanup_mode(cleanup_mode, ephemeral=ephemeral)

    existing = PostgresServer._instances.get(resolved)
    if existing is not None:
        if config is not None and dict(config) != existing.config:
            raise ValueError(
                f'the server at {resolved} is already open with settings {existing.config}; '
                f'different settings ({dict(config)}) need a restart of every handle')
        if cleanup_mode != AUTO_CLEANUP and mode != existing.cleanup_mode:
            raise ValueError(
                f'the server at {resolved} is already open with cleanup_mode='
                f'{existing.cleanup_mode!r}; close all handles before asking for {mode!r}')
        return existing

    return PostgresServer(resolved, cleanup_mode=mode, config=config,
                          startup_timeout=startup_timeout)
