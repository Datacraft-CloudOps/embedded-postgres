"""``python -m embedded_postgres``: start a server, print its URI, block.

Useful as a CI service step or a local demo::

    python -m embedded_postgres --print-uri
    python -m embedded_postgres /var/lib/app --database app --json

Without ``--print-uri`` the process stays in the foreground until SIGINT or
SIGTERM, then stops the server (and deletes the cluster if it created one).
"""

import argparse
import json
import shlex
import signal
import sys
import threading

import embedded_postgres


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m embedded_postgres',
        description='Start a PostgreSQL server and print its connection URI.')
    parser.add_argument('pgdata', nargs='?', default=None,
                        help='cluster directory (default: a temporary one, deleted on exit)')
    parser.add_argument('--config', action='append', default=[], metavar='KEY=VALUE',
                        help='PostgreSQL setting applied at start; repeatable')
    parser.add_argument('--cleanup-mode', default='auto',
                        choices=('auto', 'stop', 'delete', 'none'),
                        help='what to do with the cluster on exit (default: auto)')
    parser.add_argument('--database', default=None,
                        help='create this database if missing and print its URI')
    parser.add_argument('--json', action='store_true',
                        help='print one JSON object on stdout')
    parser.add_argument('--env', action='store_true',
                        help='print PG* exports for shell tools, then keep running')
    parser.add_argument('--extension', action='append', default=[], metavar='NAME',
                        help='enable this extension; repeatable')
    parser.add_argument('--port', type=int, default=None, metavar='PORT',
                        help='TCP port')
    parser.add_argument('--host', default=None, metavar='HOST',
                        help='listen on HOST instead of a Unix socket')
    parser.add_argument('--print-uri', action='store_true',
                        help='print the URI and exit instead of staying in the foreground')
    return parser


def _parse_config(items) -> dict:
    config = {}
    for item in items:
        key, sep, value = item.partition('=')
        if not sep or not key.strip():
            raise SystemExit(f'--config expects KEY=VALUE, got {item!r}')
        config[key.strip()] = value.strip()
    return config


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    cleanup_mode = None if args.cleanup_mode == 'none' else args.cleanup_mode

    with embedded_postgres.get_server(
        args.pgdata, cleanup_mode=cleanup_mode, config=_parse_config(args.config) or None,
        preload=args.extension or None, port=args.port, host=args.host,
    ) as server:
        database = args.database
        if database is not None:
            server.create_database(database, if_not_exists=True)
        if args.extension:
            server.create_extensions(args.extension, database=database)
        uri = server.get_uri(database=database)
        details = {
            'uri': uri,
            'pgdata': str(server.pgdata),
            'pid': server.get_pid(),
            'database': database or 'postgres',
            'version': server.psql('show server_version;', tuples_only=True).strip(),
        }

        if args.env:
            for key, value in server.env(database).items():
                print(f'export {key}={shlex.quote(value)}', flush=True)
        elif args.json:
            print(json.dumps(details), flush=True)
        else:
            print(uri, flush=True)
            print(f"pgdata={details['pgdata']} pid={details['pid']} "
                  f"version={details['version']}", file=sys.stderr, flush=True)

        if args.print_uri:
            return 0

        stop = threading.Event()

        def _handle(signum, frame):
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle)
            except (ValueError, OSError):  # non-main thread, or unsupported on this platform
                pass

        try:
            while not stop.wait(1):
                pass
        except KeyboardInterrupt:
            pass
        return 0


if __name__ == '__main__':
    sys.exit(main())
