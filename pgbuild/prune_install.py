#!/usr/bin/env python3
"""Drop the extension SQL files this wheel can never execute.

Every extension built here is pinned to one version in ``pgbuild/Makefile``,
and no pin has moved since the first release: the geo stack arrived with
PostGIS 3.6.4, pgRouting 3.8.0 and pg_partman 5.5.1 and has stayed there. So
migration scripts such as ``pgrouting--2.6.3--3.8.0.sql`` or the 7.8 MB
``postgis--ANY--3.6.4.sql`` describe upgrades from versions this package never
shipped, and can never run against a cluster it created.

What ``CREATE EXTENSION`` actually reads is the control file and
``<ext>--<default_version>.sql``. That is what is kept. Files that are not
versioned scripts -- ``uninstall_*.sql``, ``*.example``, comment files -- are
left alone, as are extensions with no control file.

The safety invariant: an extension is pruned only if its install script is
present, so a bad rule fails the build instead of producing a wheel whose
``CREATE EXTENSION`` cannot find its SQL.

Usage:
    python3 pgbuild/prune_install.py --root src/embedded_postgres/pginstall
    python3 pgbuild/prune_install.py --root ... --dry-run
"""

import argparse
import re
import sys
from pathlib import Path

# default_version = '3.6.4'
_CONTROL_VERSION_RE = re.compile(r"^\s*default_version\s*=\s*'([^']*)'", re.MULTILINE)
# <ext>--<rest>.sql: either the install script (rest == default_version) or a
# migration (rest == "<old>--<new>", or the postgis-style "<ANY>--<new>").
_VERSIONED_SQL_RE = re.compile(r'^(?P<ext>[A-Za-z0-9_]+)--(?P<rest>.+)\.sql$')


def default_versions(extension_dir):
    """Extension name -> default_version, from the control files."""
    versions = {}
    for control in sorted(extension_dir.glob('*.control')):
        match = _CONTROL_VERSION_RE.search(control.read_text(errors='replace'))
        if match:
            versions[control.stem] = match.group(1)
    return versions


def classify(extension_dir, mode='upgradable'):
    """Return (versions, keep, drop, skipped) for every versioned .sql in the tree.

    Only extensions that ship a direct ``<ext>--<default_version>.sql`` are
    prunable. PostgreSQL's contrib modules mostly do not: ``earthdistance``
    installs from ``earthdistance--1.1.sql`` and then applies
    ``1.1--1.2``, so their migration scripts are the *installation* path and
    must stay. Those extensions are reported as skipped, not failed.

    ``mode`` decides what an extension that *is* prunable keeps:

    ``minimal``     the install script only -- smallest wheel, but
                    ``ALTER EXTENSION ... UPDATE`` has no path.
    ``upgradable``  the install script plus every script that lands on the
                    current default version, including postgis's ``--ANY--``.
                    A cluster can still be moved into this version, which is
                    what a multi-year deployment needs.
    ``full``        everything upstream installed.
    """
    versions = default_versions(extension_dir)
    keep, drop, skipped = [], [], []
    for path in sorted(extension_dir.glob('*.sql')):
        match = _VERSIONED_SQL_RE.match(path.name)
        if match is None:
            continue  # not a versioned script: uninstall_*.sql, *.example, ...
        ext, rest = match.group('ext'), match.group('rest')
        want = versions.get(ext)
        if want is None:
            continue  # no control file: not an extension we can reason about
        if not (extension_dir / f'{ext}--{want}.sql').exists():
            skipped.append(path)  # installs through a migration chain
            continue
        reachable = rest == want
        if mode == 'full':
            reachable = True
        elif mode == 'upgradable' and (rest.startswith('ANY--') or rest.endswith('--' + want)):
            reachable = True
        (keep if reachable else drop).append(path)
    return versions, keep, drop, skipped


def check_invariant(versions, keep, drop):
    """Every pruned extension must retain its direct install script."""
    kept = {path.name for path in keep}
    touched = {path.name.split('--', 1)[0] for path in drop}
    return [ext for ext in sorted(touched)
            if ext in versions and f'{ext}--{versions[ext]}.sql' not in kept]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--root', default='src/embedded_postgres/pginstall',
                        help='installed tree (the directory holding share/)')
    parser.add_argument('--dry-run', action='store_true',
                        help='report what would go, remove nothing')
    parser.add_argument('--mode', choices=('minimal', 'upgradable', 'full'),
                        default='upgradable',
                        help='what an extension keeps: install only / every path into '
                             'this version (default) / everything')
    args = parser.parse_args(argv)

    extension_dir = Path(args.root) / 'share' / 'extension'
    if not extension_dir.is_dir():
        print(f'prune: {extension_dir} is missing; nothing to do', file=sys.stderr)
        return 0

    versions, keep, drop, skipped = classify(extension_dir, args.mode)
    broken = check_invariant(versions, keep, drop)
    if broken:
        print('prune: refusing to run, these extensions would lose their install '
              f'script: {", ".join(broken)}', file=sys.stderr)
        return 1

    freed = sum(path.stat().st_size for path in drop)
    per_ext = {}
    for path in drop:
        per_ext[path.name.split('--', 1)[0]] = per_ext.get(path.name.split('--', 1)[0], 0) + path.stat().st_size

    verb = 'would drop' if args.dry_run else 'dropped'
    skipped_exts = sorted({path.name.split('--', 1)[0] for path in skipped})
    print(f'prune: kept {len(keep)} install script(s) and '
          f'{len(list(extension_dir.glob("*.sql"))) - len(keep) - len(drop) - len(skipped)} other .sql file(s); '
          f'{verb} {len(drop)} migration script(s), {freed / 1e6:.1f} MB')
    if skipped_exts:
        print(f'  untouched (install through a migration chain): {", ".join(skipped_exts)}')
    for ext, size in sorted(per_ext.items(), key=lambda kv: -kv[1]):
        count = sum(1 for path in drop if path.name.startswith(ext + '--'))
        print(f'  {ext:<16} -{count:>3} file(s)  -{size / 1e6:5.1f} MB')

    if args.dry_run:
        return 0
    for path in drop:
        path.unlink()
    return 0


if __name__ == '__main__':
    sys.exit(main())
