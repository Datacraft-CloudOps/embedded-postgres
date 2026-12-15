"""Dependency-free smoke test of an installed wheel.

Used where the full pytest suite cannot run because its extras
(psycopg2-binary, SQLAlchemy, greenlet) have no wheels for the platform —
today that is manylinux armv7l inside cibuildwheel. Starts a server through
the package's own API, queries it through the bundled psql, loads pgvector,
and stops it. Exits non-zero on any failure.
"""

import os
import sys
import tempfile

import embedded_postgres


def main() -> int:
    if os.name == "nt":
        # Every executable must start with a bare PATH (MinGW runtime DLLs ship in bin/).
        import subprocess

        import embedded_postgres._commands as commands

        bare = {"PATH": os.path.join(os.environ["SYSTEMROOT"], "System32"), "SYSTEMROOT": os.environ["SYSTEMROOT"]}
        for exe in ("postgres.exe", "initdb.exe", "pg_ctl.exe"):
            r = subprocess.run([os.path.join(commands.POSTGRES_BIN_PATH, exe), "--version"], env=bare, capture_output=True)
            if r.returncode != 0:
                print(f"{exe} does not start with a bare PATH: {r.returncode:#x}", file=sys.stderr)
                return 1
        print("bare-PATH start: OK")
    pgdata = tempfile.mkdtemp(prefix="embedded-postgres-smoke-")
    with embedded_postgres.get_server(pgdata) as server:
        version = server.psql("select version();")
        print(version.strip())
        if "PostgreSQL 18." not in version:
            print("unexpected server version", file=sys.stderr)
            return 1
        vector = server.psql(
            "create extension if not exists vector;"
            " select extversion from pg_extension where extname = 'vector';"
        )
        print(vector.strip())
        if "0.8" not in vector:
            print("pgvector did not load", file=sys.stderr)
            return 1
        print(server.psql("create extension if not exists pg_stat_statements;").strip())
        # Bundled tier-A extensions must at least create cleanly. pg_cron and
        # pg_stat_kcache additionally require shared_preload_libraries at
        # runtime, so for those we only assert the extension files shipped.
        for ext in ("hypopg", "pg_qualstats", "rum", "ip4r", "semver", "pgtap", "pg_partman"):
            out = server.psql(
                f"create extension if not exists {ext};"
                f" select extversion from pg_extension where extname = '{ext}';"
            )
            print(ext, out.strip().splitlines()[-1] if out.strip() else out)
            if "ERROR" in out:
                print(f"{ext} did not load", file=sys.stderr)
                return 1
        from embedded_postgres._commands import POSTGRES_BIN_PATH

        ext_dir = POSTGRES_BIN_PATH.parent.parent / "share" / "extension"
        for ext in ("pg_cron", "pg_stat_kcache"):
            if not (ext_dir / f"{ext}.control").exists():
                print(f"{ext} extension files missing from wheel", file=sys.stderr)
                return 1
        print("pg_cron/pg_stat_kcache files present (preload required at runtime)")
        # Apache AGE: graph creation + one Cypher round-trip.
        age = server.psql(
            "set search_path = ag_catalog, \"$user\", public;"
            " create extension if not exists age;"
            " select create_graph('smoke_graph');"
            " select * from cypher('smoke_graph', $$ CREATE (:Smoke {name: 'age'}) $$) as (a agtype);"
            " select * from cypher('smoke_graph', $$ MATCH (n:Smoke) RETURN n.name $$) as (name agtype);"
        )
        print(age.strip())
        if "age" not in age:
            print("AGE cypher round-trip failed", file=sys.stderr)
            return 1
        # The timezone database must be in the wheel: without it the server
        # knows only GMT and refuses "timezone = 'UTC'" (18.6.0/18.6.1 on Windows).
        kyiv = server.psql("set timezone to 'Europe/Kyiv'; select now() at time zone 'UTC' is not null;")
        print("timezone database:", kyiv.strip())
        if "t" not in kyiv:
            print("timezone database missing", file=sys.stderr)
            return 1
    print("smoke OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
