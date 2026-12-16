"""The extensions bundled in ``pginstall``, and what PostgreSQL calls them.

Membership is a property of the wheel, not of a running server, so everything
here works without PostgreSQL: it reads the same ``.control`` files the server
reads. The name ``CREATE EXTENSION`` takes is the control filename, which is
not always the name the project is known by -- pgvector installs ``vector``,
the h3-pg project installs ``h3`` -- so those aliases are resolved here, before
any SQL is written.

    >>> import embedded_postgres as ep
    >>> ep.has_extension('pgvector')          # the project name
    True
    >>> ep.get_extension_create_name('pgvector')
    'vector'
    >>> ep.list_extensions()['postgis']
    '3.6.4'

Enabling one is :meth:`PostgresServer.create_extension`, which accepts either
name::

    with ep.get_server() as pg:
        pg.create_extension('pgvector')
"""

from pathlib import Path
from typing import Dict, List, Optional
import difflib
import logging
import re

_logger = logging.getLogger('embedded_postgres')

# The control files the server itself reads at CREATE EXTENSION time.
EXTENSION_DIR = Path(__file__).parent / 'pginstall' / 'share' / 'extension'

# Project name -> the name CREATE EXTENSION wants, for the extensions whose
# project name is not the control filename. Keys go through _normalize().
_ALIASES = {
    'pgvector': 'vector',
    'pg_vector': 'vector',
    'h3_pg': 'h3',
    'h3_pgvector': 'h3',
}

_VERSION_RE = re.compile(r"^\s*default_version\s*=\s*'([^']*)'", re.MULTILINE)


def _normalize(name : str) -> str:
    """Fold a user-supplied extension or project name to a lookup key."""
    if not isinstance(name, str):
        raise TypeError(f'extension name must be a string, got {type(name).__name__}')
    key = name.strip().lower()
    if key.endswith('.control'):
        key = key[:-len('.control')]
    return re.sub(r'[\s-]+', '_', key).strip('_')


def _control_files(directory : Optional[Path] = None) -> Dict[str, Path]:
    """Extension name -> its base control file. Empty when the tree is unbuilt.

    ``postgis.control`` and the per-version ``postgis--3.6.4.control`` name the
    same extension, so the versioned files collapse onto the base name.
    """
    base = EXTENSION_DIR if directory is None else Path(directory)
    if not base.is_dir():
        _logger.debug('%s is missing; no extensions are reported', base)
        return {}
    found : Dict[str, Path] = {}
    for entry in sorted(base.glob('*.control')):
        name = Path(entry.name.split('--', 1)[0]).stem
        # The base file is authoritative: '--' sorts before '.', so the
        # per-version files are visited first and must not win.
        existing = found.get(name)
        if existing is None or '--' in existing.name:
            found[name] = entry
    return found


def _default_version(control : Path) -> str:
    """``default_version`` from a control file, '' when unreadable."""
    try:
        match = _VERSION_RE.search(control.read_text(encoding='utf-8', errors='replace'))
    except OSError:
        return ''
    return match.group(1) if match else ''


def _resolve(name : str, names : Dict[str, Path]) -> Optional[str]:
    """Canonical extension name for ``name``, or None when it is not bundled."""
    key = _normalize(name)
    for candidate in (key, _ALIASES.get(key)):
        if candidate and candidate in names:
            return candidate
    return None


def list_extensions() -> Dict[str, str]:
    """Bundled extension name -> default version, sorted by name.

    Reads ``pginstall/share/extension``, so it needs neither a running server
    nor an initialised data directory. Returns an empty dict when the package
    was installed from a source checkout that has not been built.
    """
    names = _control_files()
    return {name: _default_version(path) for name, path in sorted(names.items())}


def has_extension(name : str) -> bool:
    """Whether this wheel bundles ``name``.

    Accepts the project name as well as the extension name, in any case:
    ``'pgvector'``, ``'PGVector'`` and ``'vector'`` all answer True.
    """
    return _resolve(name, _control_files()) is not None


def get_extension_path(name : str) -> Optional[Path]:
    """The control file for ``name``, or None when it is not bundled."""
    names = _control_files()
    resolved = _resolve(name, names)
    return None if resolved is None else names[resolved]


def get_extension_create_name(name : str) -> str:
    """The name ``CREATE EXTENSION`` expects for ``name``.

    ``'pgvector'`` becomes ``'vector'``, ``'h3-pg'`` becomes ``'h3'``. Raises
    ValueError, with a suggestion, when the extension is not bundled -- which
    is cheaper to debug than the raw ``ERROR: extension "pgvector" is not
    available`` from psql.
    """
    names = _control_files()
    if not names:
        raise ValueError(
            f'no extension directory at {EXTENSION_DIR}: this checkout has not '
            'been built. Run `make` at the repository root, or install the '
            'prebuilt wheel with `pip install embedded-postgres`.')
    resolved = _resolve(name, names)
    if resolved is not None:
        return resolved
    known = sorted(set(names) | set(_ALIASES))
    close = difflib.get_close_matches(_normalize(name), known, n=2, cutoff=0.6)
    hint = f' Did you mean {" or ".join(repr(c) for c in close)}?' if close else ''
    raise ValueError(
        f'{name!r} is not bundled in this wheel.{hint} '
        f'{len(names)} extension(s) ship; see embedded_postgres.list_extensions().')
