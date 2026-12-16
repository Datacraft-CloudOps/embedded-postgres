"""Server lifecycle and the connection helpers built on it.

The public entry point is :func:`get_server`. It returns a :class:`PostgresServer`
that has already been initialised (``initdb``) and started, and that stops when
the last handle in the process tree is closed.
"""

from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Union
import atexit
import contextlib
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from urllib.parse import quote

import fasteners
import platformdirs
import psutil

from ._commands import (POSTGRES_BIN_PATH, initdb, pg_checksums, pg_ctl, pg_dump,
                        pg_dumpall, pg_restore, pg_upgrade)
from .build import package_version
from .extensions import get_extension_create_name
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
# An extension version as it appears after CREATE EXTENSION ... VERSION.
_EXTENSION_VERSION_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._+-]*$')

#: cleanup_mode sentinel: 'delete' for an ephemeral (no pgdata given) server,
#: 'stop' for one on a caller-supplied directory.
AUTO_CLEANUP = 'auto'

#: profile='durable': the settings whose absence becomes an outage on a long
#: timeline. Log rotation because an unbounded pgdata/log fills the disk;
#: fsync/full_page_writes/synchronous_commit because the defaults must not be
#: inherited from a preset; restart_after_crash because a dead backend should
#: not need a human.
DURABLE_PROFILE = {
    'logging_collector': 'on',
    # pg_ctl -l already owns pgdata/log as a file, so the collector needs its
    # own directory or the server refuses to start ("Not a directory").
    'log_directory': 'pg_log',
    'log_destination': 'stderr',
    'log_rotation_age': '1d',
    'log_rotation_size': '100MB',
    'log_truncate_on_rotation': 'on',
    'log_filename': 'postgresql-%Y-%m-%d.log',
    'fsync': 'on',
    'full_page_writes': 'on',
    'synchronous_commit': 'on',
    'restart_after_crash': 'on',
}

#: Written into pgdata at initdb: a wheel upgrade under a running server
#: replaces the binaries, and that is worth a warning when it is noticed.
_VERSION_STAMP = '.embedded-postgres-version'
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


def _quote_dsn_value(part : str) -> str:
    """Quote the value of one ``key=value`` libpq DSN element when needed."""
    key, _, value = part.partition('=')
    if value and any(character in value for character in ' \'\"'):
        value = "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"
    return f'{key}={value}'


def _preload_name(name : str) -> str:
    """Bundled extension name for a ``preload=`` argument.

    Aliases resolve (``pgvector`` -> ``vector``) for the extensions we ship;
    anything else is passed through, since preloading a library we do not
    bundle is the user's business.
    """
    try:
        return get_extension_create_name(name)
    except ValueError:
        return name.strip()


def _port_is_free(host : str, port : int) -> bool:
    """Whether a TCP port can be bound on this host right now."""
    probe = '127.0.0.1' if host in ('*', '0.0.0.0', '::', 'localhost') else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((probe, port))
        except OSError:
            return False
    return True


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
                 startup_timeout : float = 30.0,
                 initdb_args : Optional[List[str]] = None,
                 password : Optional[str] = None,
                 host : Optional[str] = None,
                 port : Optional[int] = None,
                 socket_dir : Optional[Union[Path, str]] = None):
        """ Initializes the postgresql server instance.
            Constructor is intended to be called directly, use get_server() instead.
        """
        assert cleanup_mode in _CLEANUP_MODES
        assert startup_timeout > 0

        self.pgdata = pgdata
        self.log = self.pgdata / 'log'
        self.config = dict(config or {})
        # Applied only when this creates the cluster; ignored on an existing one.
        self.initdb_args = list(initdb_args or [])
        # Superuser password, needed whenever auth is not 'trust'.
        self.password = password
        # Transport. host=None keeps the POSIX default (Unix socket only) and
        # the Windows default (127.0.0.1); setting it asks for TCP.
        self.requested_host = host
        self.requested_port = port
        self.socket_dir_override = Path(socket_dir) if socket_dir is not None else None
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
        database_part = quote(database or 'postgres', safe='')
        credentials = 'postgres' + (f':{quote(self.password, safe="")}' if self.password else ':')
        if self.requested_host is not None and info.port is not None:
            # The caller asked for TCP, so do not hand back the socket URI the
            # postmaster also advertises.
            host = self.requested_host
            if host in ('*', '0.0.0.0', '::', 'localhost'):
                host = '127.0.0.1'
            uri = f"postgresql://{credentials}@{host}:{info.port}/{database_part}"
        elif info.socket_dir is not None:
            uri = (f"postgresql://{credentials}@/{database_part}"
                   f"?host={quote(str(info.socket_dir), safe='/')}")
        elif info.hostname is not None and info.port is not None:
            uri = f"postgresql://{credentials}@{info.hostname}:{info.port}/{database_part}"
        else:
            uri = info.get_uri(database=database)
        if driver is not None:
            if not re.match(r'^[A-Za-z0-9_]+$', driver):
                raise ValueError(f'invalid driver name: {driver!r}')
            uri = uri.replace('postgresql://', f'postgresql+{driver}://', 1)
        return uri

    def get_dsn(self, database : Optional[str] = None) -> str:
        """libpq ``key=value`` connection string.

        For the tools that take neither a URI nor a flag: ``psql`` reads it from
        ``PGDSN``-less environments, and many libraries pass it straight to
        ``PQconnectdb``.
        """
        info = self._transport_info()
        parts = []
        if self.requested_host is not None and info.port is not None:
            host = self.requested_host
            if host in ('*', '0.0.0.0', '::', 'localhost'):
                host = '127.0.0.1'
            parts.extend([f'host={host}', f'port={info.port}'])
        elif info.socket_dir is not None:
            parts.append(f'host={info.socket_dir}')
            if info.port is not None:
                parts.append(f'port={info.port}')
        elif info.hostname is not None:
            parts.append(f'host={info.hostname}')
            if info.port is not None:
                parts.append(f'port={info.port}')
        parts.extend(['user=postgres', f'dbname={database or "postgres"}'])
        if self.password is not None:
            parts.append(f'password={self.password}')
        return ' '.join(_quote_dsn_value(part) for part in parts)

    def env(self, database : Optional[str] = None) -> Dict[str, str]:
        """Environment variables that point shell tools at this server.

        ``psql``, ``pg_dump``, ``alembic``, ``django-admin`` all read these::

            for key, value in pg.env().items():
                os.environ[key] = value
        """
        info = self._transport_info()
        env = {'PGUSER': 'postgres', 'PGDATABASE': database or 'postgres'}
        if self.password is not None:
            env['PGPASSWORD'] = self.password
        if self.requested_host is not None and info.port is not None:
            host = self.requested_host
            if host in ('*', '0.0.0.0', '::', 'localhost'):
                host = '127.0.0.1'
            env['PGHOST'] = host
        elif info.socket_dir is not None:
            env['PGHOST'] = str(info.socket_dir)
        elif info.hostname is not None:
            env['PGHOST'] = info.hostname
        if info.port is not None:
            env['PGPORT'] = str(info.port)
        return env

    def info(self) -> Dict[str, object]:
        """One dict describing the running server.

        What a bug report needs: version, where it listens, the databases, and
        the extensions enabled in the default database.
        """
        info = self.get_postmaster_info()
        databases = self.psql(
            'select datname from pg_database where not datistemplate order by datname;',
            tuples_only=True).split()
        return {
            'version': self.psql('show server_version;', tuples_only=True).strip(),
            'uri': self.get_uri(),
            'port': info.port,
            'socket_dir': None if info.socket_dir is None else str(info.socket_dir),
            'pid': info.pid,
            'pgdata': str(self.pgdata),
            'databases': databases,
            'extensions': self.installed_extensions(),
        }

    def _transport_info(self) -> PostmasterInfo:
        """Postmaster info, falling back to the last known one after a stop."""
        try:
            return self.get_postmaster_info()
        except RuntimeError:
            if self._last_postmaster_info is None:
                raise
            return self._last_postmaster_info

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

    def reconfigure(self, **settings) -> None:
        """Change settings and restart, e.g. ``pg.reconfigure(max_connections=200)``.

        Unlike ``config=`` on :func:`get_server` -- which refuses to differ from
        an already-open server -- this applies to the running one.
        """
        merged = {**self.config, **{key: str(value) for key, value in settings.items()}}
        render_postgres_opts(merged)  # validate before touching the server
        self.config = merged
        self.restart()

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

            initdb_args = list(self.initdb_args)
            pwfile = None
            if self.password is not None:
                handle, pwfile = tempfile.mkstemp(prefix='embedded-postgres-pw-', suffix='.pw')
                os.write(handle, (self.password + '\n').encode())
                os.close(handle)
                initdb_args.append(f'--pwfile={pwfile}')
            try:
                initdb([*initdb_args, '-U', self.postgres_user], pgdata=self.pgdata,
                       user=self.system_user)
            finally:
                if pwfile is not None:
                    Path(pwfile).unlink(missing_ok=True)
            version = package_version()
            if version is not None:
                (self.pgdata / _VERSION_STAMP).write_text(version + '\n')
        else:
            _logger.info('PG_VERSION file found, skipping initdb')
            stamped = self.pgdata / _VERSION_STAMP
            if stamped.exists():
                was = stamped.read_text().strip()
                now = package_version()
                if now is not None and was != now:
                    _logger.warning(
                        'this cluster was created by embedded-postgres %s and is being '
                        'opened by %s: a wheel upgrade replaced the binaries under it',
                        was, now)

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
            # sockets by default: no port to collide with, nothing on the network
            socket_dir = (self.socket_dir_override
                          or find_suitable_socket_dir(self.pgdata, _RUNTIME_PATH))
            socket_dir.mkdir(parents=True, exist_ok=True)

            if self.system_user is not None and socket_dir != self.pgdata:
                ensure_prefix_permissions(socket_dir)
                socket_dir.chmod(0o777)

            # -h "" keeps the server off the network; host= turns TCP on.
            listen = f'-h "{self.requested_host}"' if self.requested_host else '-h ""'
            opts = [listen,
                    f'-k {socket_dir}']  # socket option (forwarded to postgres exec) see man postgres for -k
            if self.requested_port is not None:
                opts.append(f'-p {self.requested_port}')
        else:  # Windows,
            # socket.AF_UNIX is undefined when running on Windows, so default to a port
            host = self.requested_host or '127.0.0.1'
            port = (self.requested_port if self.requested_port is not None
                    else find_suitable_port(host))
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

    def create_extension(self, name : str, *, database : Optional[str] = None,
                         schema : Optional[str] = None, version : Optional[str] = None,
                         if_not_exists : bool = True, cascade : bool = False) -> str:
        """Enable a bundled extension. Returns the name PostgreSQL knows it by.

        Accepts the project name or the extension name, so
        ``create_extension('pgvector')`` and ``create_extension('vector')`` are
        the same call; see :mod:`embedded_postgres.extensions` for the bundled
        set. Idempotent by default.

        Extensions that must be preloaded (pg_cron, pg_stat_statements,
        pg_stat_kcache, pg_qualstats) raise ValueError naming the setting,
        because it has to be passed to :func:`get_server` as
        ``config={'shared_preload_libraries': ...}`` and cannot be applied to a
        server that is already running.

        Args:
            database: database to enable it in; defaults to the postgres database.
            schema: install the extension's objects into this schema.
            version: a specific version; defaults to the control file's
                ``default_version``.
            if_not_exists: skip the call when the extension is already enabled.
            cascade: also install the extensions it ``requires``.
        """
        extension = get_extension_create_name(name)
        if version is not None and not _EXTENSION_VERSION_RE.match(version):
            raise ValueError(f'not a usable extension version: {version!r}')

        sql = 'CREATE EXTENSION '
        if if_not_exists:
            sql += 'IF NOT EXISTS '
        sql += _quote_ident(extension)
        if schema is not None:
            sql += f' SCHEMA {_quote_ident(schema)}'
        if version is not None:
            sql += f" VERSION '{version}'"
        if cascade:
            sql += ' CASCADE'

        try:
            self.psql(sql + ';', database=database, on_error_stop=True)
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or '')
            # pg_cron reports a missing GUC ("unrecognized configuration
            # parameter"), the statistics extensions say it outright. Both mean
            # the same thing: shared_preload_libraries, at start, not now.
            if 'shared_preload_libraries' in stderr or 'unrecognized configuration parameter' in stderr:
                raise ValueError(
                    f'{extension!r} must be loaded before it can be enabled. Pass '
                    f"config={{'shared_preload_libraries': {extension!r}}} to "
                    'embedded_postgres.get_server(); it cannot be set on a running server. '
                    f'psql said: {stderr.strip()}') from exc
            raise
        return extension

    def create_extensions(self, names : Iterable[str], **kwargs) -> Dict[str, str]:
        """Enable several bundled extensions at once.

        Returns ``{name as given: name created}``. Keyword arguments go to
        :meth:`create_extension` (``database``, ``schema``, ``cascade``, ...).

        >>> pg.create_extensions(['pgvector', 'h3-pg'])
        {'pgvector': 'vector', 'h3-pg': 'h3'}
        """
        return {name: self.create_extension(name, **kwargs) for name in names}

    def installed_extensions(self, *, database : Optional[str] = None) -> Dict[str, str]:
        """Extension name -> installed version, for the extensions enabled here.

        The counterpart of :func:`embedded_postgres.list_extensions`, which
        reports what the wheel *ships*.
        """
        out = self.psql(
            "select extname || '|' || extversion from pg_extension order by extname;",
            database=database, tuples_only=True)
        pairs = (line.split('|', 1) for line in out.splitlines() if '|' in line)
        return {name: version for name, version in pairs}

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

    # -- identity ------------------------------------------------------------

    def create_user(self, name : str, *, password : Optional[str] = None,
                    superuser : bool = False, createdb : bool = False,
                    login : bool = True) -> str:
        """Create a role. Returns its name.

        The password is handed to psql as a variable, so quoting is
        PostgreSQL's job and a password can contain anything.
        """
        statement = f'CREATE ROLE {_quote_ident(name)} ' + ('LOGIN' if login else 'NOLOGIN')
        if superuser:
            statement += ' SUPERUSER'
        if createdb:
            statement += ' CREATEDB'
        self.psql(statement + ';', on_error_stop=True)
        if password is not None:
            self.set_password(name, password)
        return name

    def set_password(self, name : str, password : str) -> None:
        """Set a role's password. ``ALTER ROLE <name> PASSWORD :'password'``."""
        self.psql(f"ALTER ROLE {_quote_ident(name)} PASSWORD :'password';",
                  variables={'password': password}, on_error_stop=True)

    def hba_lines(self) -> List[str]:
        """The effective lines of ``pg_hba.conf`` (comments and blanks removed)."""
        text = (self.pgdata / 'pg_hba.conf').read_text()
        return [line.strip() for line in text.splitlines()
                if line.strip() and not line.lstrip().startswith('#')]

    def add_hba_entry(self, *, kind : str = 'host', database : str = 'all',
                      user : str = 'all', address : str = '127.0.0.1/32',
                      method : str = 'scram-sha-256') -> str:
        """Append one ``pg_hba.conf`` rule and reload. Returns the line written.

        The default is the one people need when they start a server with
        ``auth='scram-sha-256'`` but want a non-superuser role over TCP.
        """
        if kind not in ('local', 'host', 'hostssl', 'hostnossl'):
            raise ValueError(f'kind must be local, host, hostssl or hostnossl, got {kind!r}')
        for field, value in (('database', database), ('user', user),
                             ('address', address), ('method', method)):
            if not value or any(character in value for character in '\n\r'):
                raise ValueError(f'{field} must be a non-empty single-line value')
        line = (f'local {database} {user} {method}' if kind == 'local'
                else f'{kind} {database} {user} {address} {method}')
        with (self.pgdata / 'pg_hba.conf').open('a') as handle:
            handle.write(f'\n# added by embedded-postgres\n{line}\n')
        self.reload()
        return line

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

    def dump_sql(self, *, database : Optional[str] = None, schema_only : bool = False,
                 data_only : bool = False) -> str:
        """A plain-SQL dump as a string, rather than a file on disk.

        The inverse of :meth:`load_sql`; useful for snapshots in a test, or for
        diffing two schemas.
        """
        args = ['-F', 'p', '-d', self.get_uri(database=database)]
        if schema_only:
            args.append('--schema-only')
        if data_only:
            args.append('--data-only')
        return pg_dump(args)

    def load_sql(self, sql : str, *, database : Optional[str] = None) -> None:
        """Run a SQL script: a :meth:`dump_sql` string, a migration, a seed."""
        self.psql(sql, database=database, on_error_stop=True)

    def execute_file(self, path : Union[Path, str], *, database : Optional[str] = None) -> None:
        """Run a ``.sql`` file against this server."""
        self.load_sql(Path(path).read_text(encoding='utf-8'), database=database)

    def dumpall(self, path : Union[Path, str]) -> Path:
        """Dump the whole cluster -- every database plus roles -- with pg_dumpall.

        :meth:`dump` is one database; this is the backup that survives losing
        the whole server.
        """
        target = Path(path)
        pg_dumpall(['-f', str(target), '-d', self.get_uri()])
        return target

    # -- logs ---------------------------------------------------------------

    def _collector_dir(self) -> Optional[Path]:
        """Directory the logging collector writes to, or None when it is off."""
        if str(self.config.get('logging_collector', '')).lower() not in ('on', 'true', '1'):
            return None
        return self.pgdata / self.config.get('log_directory', 'log')

    @property
    def log_path(self) -> Path:
        """Newest server log file (pg_ctl's own file until the collector runs)."""
        collector = self._collector_dir()
        if collector is not None and collector.is_dir():
            files = sorted(collector.glob('*.log'))
            if files:
                return files[-1]
        return self.log

    def log_text(self) -> str:
        """The server log, or an empty string if it has not been written yet."""
        try:
            return self.log_path.read_text(errors='replace')
        except FileNotFoundError:
            return ''

    def log_tail(self, lines : int = 40) -> str:
        """The last ``lines`` lines of the server log."""
        return '\n'.join(self.log_text().splitlines()[-lines:])

    # -- durability ----------------------------------------------------------

    def health(self) -> Dict[str, object]:
        """Liveness and the numbers that predict an outage.

        Cheap enough to call on a timer: it reads ``postmaster.pid`` and the
        filesystem, and runs one short query when the server is up. Watch
        ``disk_used_percent`` and ``log_size_mb`` -- an overfull disk is the
        ordinary way a long-lived embedded server dies.
        """
        usage = shutil.disk_usage(self.pgdata)
        collector = self._collector_dir()
        if collector is not None and collector.is_dir():
            log_size = sum(entry.stat().st_size for entry in collector.glob('*.log'))
        else:
            log_size = self.log.stat().st_size if self.log.exists() else 0
        state : Dict[str, object] = {
            'running': False,
            'ready': False,
            'pid': None,
            'port': None,
            'version': None,
            'uptime_seconds': None,
            'connections': None,
            'disk_free_mb': usage.free // (1024 * 1024),
            'disk_used_percent': round(100 * (usage.total - usage.free) / usage.total, 1),
            'log_size_mb': round(log_size / 1e6, 1),
        }
        try:
            info = self.get_postmaster_info()
        except RuntimeError:
            return state
        state.update(running=info.is_running(), pid=info.pid, port=info.port)
        if not info.is_running():
            return state
        try:
            row = self.psql(
                "select current_setting('server_version') || '|' ||"
                " coalesce(extract(epoch from now() - pg_postmaster_start_time())::bigint, 0)"
                " || '|' || (select count(*) from pg_stat_activity);",
                tuples_only=True).strip()
            version, uptime, connections = row.split('|')
            state.update(ready=True, version=version,
                         uptime_seconds=int(float(uptime)), connections=int(connections))
        except (subprocess.CalledProcessError, ValueError):
            pass  # running but not answering: that is itself the signal
        return state

    def amcheck(self, *, database : Optional[str] = None, timeout : float = 3600.0) -> str:
        """Verify table and index structure with the bundled ``pg_amcheck``.

        Slow and I/O heavy; run it on a schedule, not per request. The
        ``amcheck`` extension is created in the target database if it is not
        already there, since pg_amcheck refuses to run without it.
        """
        target = database or 'postgres'
        self.psql('create extension if not exists amcheck;', database=target)
        result = subprocess.run(
            [str(POSTGRES_BIN_PATH / 'pg_amcheck'),
             f'--database={target}'],
            env={**os.environ, **self.env(database)},
            text=True, capture_output=True, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(
                f'pg_amcheck reported corruption or errors: '
                f'{(result.stderr or result.stdout).strip()}')
        return result.stdout or 'ok'

    def backup(self, directory : Union[Path, str], *, retention : int = 7) -> Path:
        """Write a restorable backup set and prune older ones.

        One custom-format dump per database plus ``globals.sql`` (roles) and a
        ``manifest.json``. ``retention`` keeps the newest N sets in
        ``directory``; 0 keeps everything.
        """
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        target = root / time.strftime('backup-%Y%m%dT%H%M%SZ', time.gmtime())
        target.mkdir(parents=True, exist_ok=True)

        pg_dumpall(['--globals-only', '-f', str(target / 'globals.sql'),
                    '-d', self.get_uri()])
        databases = self.psql(
            'select datname from pg_database where not datistemplate order by datname;',
            tuples_only=True).split()
        for database in databases:
            self.dump(target / f'{database}.dump', database=database)
        (target / 'manifest.json').write_text(json.dumps(self.info(), indent=2))

        if retention:
            existing = sorted(entry for entry in root.glob('backup-*') if entry.is_dir())
            for stale in existing[:-retention]:
                shutil.rmtree(stale, ignore_errors=True)
        return target

    def verify_backup(self, path : Union[Path, str], *,
                      timeout : float = 1800.0) -> Dict[str, int]:
        """Restore a :meth:`backup` directory into a throwaway cluster.

        The only proof a backup is worth anything. Returns
        ``{database: tables restored}``.
        """
        source = Path(path)
        dumps = sorted(source.glob('*.dump'))
        if not dumps:
            raise ValueError(f'{source} holds no .dump files; is it a backup() directory?')
        restored : Dict[str, int] = {}
        with get_server(cleanup_mode='delete') as fresh:
            for dump in dumps:
                name = dump.stem
                fresh.create_database(name, if_not_exists=True)
                fresh.restore(dump, database=name)
                restored[name] = int(fresh.psql(
                    "select count(*) from pg_class where relkind = 'r' and relnamespace not in "
                    "(select oid from pg_namespace where nspname like 'pg\\_%' "
                    "or nspname = 'information_schema');",
                    database=name, tuples_only=True).strip())
        return restored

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


def checksums_enabled(pgdata : Union[Path, str]) -> bool:
    """Whether data page checksums are on for this cluster (read from pg_controldata)."""
    output = subprocess.check_output(
        [str(POSTGRES_BIN_PATH / 'pg_controldata'), '-D', str(Path(pgdata))],
        text=True, stderr=subprocess.STDOUT)
    for line in output.splitlines():
        if 'checksum version' in line:
            return line.rsplit(':', 1)[-1].strip() not in ('', '0')
    raise RuntimeError(f'could not read the checksum state from {pgdata}')


def enable_checksums(pgdata : Union[Path, str]) -> bool:
    """Turn on data page checksums for a stopped cluster.

    Checksums can only be added offline, so the server must not be running.
    Returns True when it enabled them, False when they were already on.
    """
    path = Path(pgdata)
    if not (path / 'PG_VERSION').exists():
        raise ValueError(f'{path} is not a PostgreSQL data directory')
    info = PostmasterInfo.read_from_pgdata(path)
    if info is not None and info.is_running():
        raise RuntimeError(
            f'the server at {path} is running; stop it before enabling checksums')
    if checksums_enabled(path):
        return False
    pg_checksums(['--enable', '-D', str(path)])
    return True


def _upgrade_paths(pgdata, old_bindir, to):
    """Validate an upgrade request and return (old datadir, old bindir, new datadir)."""
    old_path = Path(pgdata).expanduser().resolve()
    if not (old_path / 'PG_VERSION').exists():
        raise ValueError(f'{old_path} is not a PostgreSQL data directory')

    old_bin = Path(old_bindir).expanduser().resolve()
    if not old_bin.is_dir():
        raise ValueError(f'old_bindir {old_bin} does not exist')
    if not (old_bin / 'pg_upgrade').exists() and not (old_bin / 'pg_upgrade.exe').exists():
        raise ValueError(f'{old_bin} does not look like a PostgreSQL bin directory')

    info = PostmasterInfo.read_from_pgdata(old_path)
    if info is not None and info.is_running():
        raise RuntimeError(f'the server at {old_path} is running; stop it before upgrading')

    old_major = int((old_path / 'PG_VERSION').read_text().strip().split('.')[0])
    new_major = _bundled_pg_major()
    if old_major == new_major:
        raise RuntimeError(
            f'{old_path} is already PostgreSQL {old_major}, the major this wheel ships: '
            'pg_upgrade only moves between majors. Use dumpall() + restore to rebuild it.')
    if old_major > new_major:
        raise RuntimeError(
            f'{old_path} is PostgreSQL {old_major}, newer than this wheel ({new_major})')

    new_path = (Path(to).expanduser().resolve() if to is not None
                else old_path.with_name(f'{old_path.name}-pg{new_major}'))
    return old_path, old_bin, new_path


def _init_new_cluster(path : Path) -> None:
    """Create the empty target cluster pg_upgrade requires."""
    path.mkdir(parents=True, exist_ok=True)
    if any(path.iterdir()):
        if not (path / 'PG_VERSION').exists():
            raise ValueError(f'{path} is not empty and is not a PostgreSQL data directory')
        return
    initdb(['--auth=trust', '--auth-local=trust', '--encoding=utf8', '-U', 'postgres'],
           pgdata=path)


def upgrade_check(pgdata : Union[Path, str], *, old_bindir : Union[Path, str],
                  to : Optional[Union[Path, str]] = None) -> str:
    """Run ``pg_upgrade --check``: will this cluster move to this wheel's major?

    Touches neither cluster; the target directory is created (empty) because
    pg_upgrade requires one.
    """
    old_path, old_bin, new_path = _upgrade_paths(pgdata, old_bindir, to)
    _init_new_cluster(new_path)
    result = subprocess.run(
        [str(POSTGRES_BIN_PATH / 'pg_upgrade'), '--check',
         '--old-bindir', str(old_bin), '--new-bindir', str(POSTGRES_BIN_PATH),
         '--old-datadir', str(old_path), '--new-datadir', str(new_path)],
        text=True, capture_output=True, cwd=str(new_path.parent))
    output = f'{result.stdout}{result.stderr}'.strip()
    if result.returncode != 0:
        raise RuntimeError(f'pg_upgrade --check found problems:\n{output}')
    return output or 'ok'


def upgrade(pgdata : Union[Path, str], *, old_bindir : Union[Path, str],
            to : Optional[Union[Path, str]] = None, analyze : bool = False) -> Path:
    """Move a stopped cluster from an older PostgreSQL major into this wheel's.

    Needs the *old* wheel's binaries: pg_upgrade drives both clusters, and this
    wheel carries one. Keep the previous wheel installed somewhere::

        embedded_postgres.upgrade(
            '/srv/app/pgdata',
            old_bindir='/opt/embedded-postgres-18/pginstall/bin')

    The old cluster is copied, not moved -- pg_upgrade's default, so it stays
    readable if the upgrade is abandoned. Returns the new data directory.
    """
    old_path, old_bin, new_path = _upgrade_paths(pgdata, old_bindir, to)
    _init_new_cluster(new_path)
    args = [str(POSTGRES_BIN_PATH / 'pg_upgrade'),
            '--old-bindir', str(old_bin), '--new-bindir', str(POSTGRES_BIN_PATH),
            '--old-datadir', str(old_path), '--new-datadir', str(new_path)]
    if analyze:
        args.append('--analyze')
    result = subprocess.run(args, text=True, capture_output=True,
                            cwd=str(new_path.parent))
    if result.returncode != 0:
        raise RuntimeError(
            f'pg_upgrade failed:\n{f"{result.stdout}{result.stderr}".strip()}\n'
            f'the old cluster at {old_path} is untouched')
    return new_path


def list_servers() -> List['PostgresServer']:
    """Servers currently open in this process (not other processes)."""
    return list(PostgresServer._instances.values())


def get_server(pgdata : Optional[Union[Path, str]] = None,
               cleanup_mode : Optional[str] = AUTO_CLEANUP,
               *,
               config : Optional[Mapping[str, str]] = None,
               startup_timeout : float = 30.0,
               profile : Optional[str] = None,
               preload : Optional[Iterable[str]] = None,
               port : Optional[int] = None,
               host : Optional[str] = None,
               socket_dir : Optional[Union[Path, str]] = None,
               locale : Optional[str] = None,
               encoding : Optional[str] = None,
               checksums : Optional[bool] = None,
               auth : Optional[str] = None,
               password : Optional[str] = None) -> PostgresServer:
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
        profile: ``'durable'`` turns on what a long-lived deployment needs and
            a test does not: log rotation, explicit fsync/full_page_writes/
            synchronous_commit, restart_after_crash, data checksums and a
            deterministic ``locale='C'`` (see below). Explicit arguments win.
        preload: extensions to add to ``shared_preload_libraries``, so
            ``preload=['pg_cron']`` is enough instead of knowing the setting.
        port: TCP port to use. On POSIX the server listens on a Unix socket
            unless ``host`` is given, but the port still names the socket file.
        host: listen on TCP as well, e.g. ``'127.0.0.1'``. Omitted keeps the
            POSIX default (socket only) and the Windows default (loopback).
        socket_dir: directory for the Unix socket, instead of the pgdata
            directory or the runtime fallback.
        locale, encoding, checksums, auth: ``initdb`` options, applied only when
            this call creates the cluster. ``locale`` is inherited from the
            caller's environment when omitted, which makes sort order depend on
            it; pass ``locale='C'`` for reproducible ordering. ``checksums`` is
            tri-state: None keeps initdb's default (on since PostgreSQL 18),
            True forces ``--data-checksums``, False forces
            ``--no-data-checksums``. ``auth`` defaults to ``'trust'``;
            anything else needs ``password``, because initdb refuses to set up
            password authentication without a superuser password.

    Typical uses::

        with embedded_postgres.get_server() as pg:      # throwaway
            print(pg.get_uri())

        with embedded_postgres.get_server('/var/lib/app') as pg:  # persistent
            ...

        with embedded_postgres.get_server(preload=['pg_cron'],
                                          port=5433, host='127.0.0.1') as pg:
            pg.create_extension('pg_cron')
    """
    settings = dict(config or {})
    if profile is not None:
        if profile != 'durable':
            raise ValueError(f"profile must be 'durable' or None, got {profile!r}")
        # Defaults, so an explicit config= still wins.
        settings = {**DURABLE_PROFILE, **settings}
        # Only meaningful at initdb, and only worth having from day one.
        checksums = True
        if locale is None:
            locale = 'C'
    if preload:
        wanted = [_preload_name(name) for name in preload]
        current = [part.strip() for part in
                   settings.get('shared_preload_libraries', '').split(',') if part.strip()]
        settings['shared_preload_libraries'] = ','.join(dict.fromkeys([*current, *wanted]))
    settings = settings or None

    if host is not None and host not in ('127.0.0.1', 'localhost', '::1') and (auth or 'trust') == 'trust':
        _logger.warning(
            'listening on %s with auth=trust: anything that can reach this port '
            'connects as superuser, and this build has no TLS', host)

    if port is not None:
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError(f'port must be between 1 and 65535, got {port}')
        if host is not None and not _port_is_free(host, port):
            raise ValueError(f'port {port} is already in use on {host}; pick another one')

    if auth not in (None, 'trust') and password is None:
        raise ValueError(
            f"auth={auth!r} needs a superuser password: pass password='...', "
            'otherwise initdb refuses and the cluster could not be opened')

    initdb_args = [f'--auth={auth or "trust"}', f'--auth-local={auth or "trust"}',
                   f'--encoding={encoding or "utf8"}']
    if locale is not None:
        initdb_args.append(f'--locale={locale}')
    if checksums is not None:
        initdb_args.append('--data-checksums' if checksums else '--no-data-checksums')

    ephemeral = pgdata is None
    if ephemeral:
        pgdata = _new_ephemeral_pgdata()
    resolved = prepare_pgdata(pgdata)
    mode = _resolve_cleanup_mode(cleanup_mode, ephemeral=ephemeral)

    existing = PostgresServer._instances.get(resolved)
    if existing is not None:
        if settings is not None and dict(settings) != existing.config:
            raise ValueError(
                f'the server at {resolved} is already open with settings {existing.config}; '
                f'different settings ({dict(settings)}) need a restart of every handle')
        if cleanup_mode != AUTO_CLEANUP and mode != existing.cleanup_mode:
            raise ValueError(
                f'the server at {resolved} is already open with cleanup_mode='
                f'{existing.cleanup_mode!r}; close all handles before asking for {mode!r}')
        if host is not None or port is not None or socket_dir is not None:
            _logger.warning(
                'the server at %s is already running; host/port/socket_dir are ignored '
                'until every handle is closed', resolved)
        return existing

    return PostgresServer(resolved, cleanup_mode=mode, config=settings,
                          startup_timeout=startup_timeout, initdb_args=initdb_args,
                          password=password, host=host, port=port, socket_dir=socket_dir)
