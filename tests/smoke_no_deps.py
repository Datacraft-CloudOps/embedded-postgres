"""Dependency-free smoke test of an installed wheel.

Used where the full pytest suite cannot run because its extras
(psycopg2-binary, SQLAlchemy, greenlet) have no wheels for the platform —
today that is manylinux armv7l inside cibuildwheel. Starts a server through
the package's own API, queries it through the bundled psql, loads pgvector,
and stops it. Exits non-zero on any failure.
"""

import os
import struct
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
        # Extension discovery is pure control-file reading, and on the 32-bit
        # target this smoke test is the only coverage there is: exercise it
        # before psql has to guess what is installed.
        bundled = embedded_postgres.list_extensions()
        if len(bundled) < 40 or not embedded_postgres.has_extension("pgvector"):
            print(f"extension discovery looks wrong: {len(bundled)} bundled", file=sys.stderr)
            return 1
        print("extensions discovered:", len(bundled))
        if server.create_extension("pgvector") != "vector":
            print("create_extension('pgvector') did not resolve to 'vector'", file=sys.stderr)
            return 1
        vector = server.psql("select extversion from pg_extension where extname = 'vector';")
        print(vector.strip())
        if "0.8" not in vector:
            print("pgvector did not load", file=sys.stderr)
            return 1
        print(server.psql("create extension if not exists pg_stat_statements;", on_error_stop=True).strip())
        # Bundled tier-A extensions must at least create cleanly. pg_cron and
        # pg_stat_kcache additionally require shared_preload_libraries at
        # runtime, so for those we only assert the extension files shipped.
        for ext in ("hypopg", "pg_qualstats", "rum", "ip4r", "semver", "pgtap", "pg_partman"):
            out = server.psql(
                f"create extension if not exists {ext};"
                f" select extversion from pg_extension where extname = '{ext}';",
                on_error_stop=True,
            )
            print(ext, out.strip().splitlines()[-1] if out.strip() else out)
            if "ERROR" in out:
                print(f"{ext} did not load", file=sys.stderr)
                return 1
        from embedded_postgres._commands import POSTGRES_BIN_PATH

        ext_dir = POSTGRES_BIN_PATH.parent / "share" / "extension"
        for ext in ("pg_cron", "pg_stat_kcache"):
            if not (ext_dir / f"{ext}.control").exists():
                print(f"{ext} extension files missing from wheel", file=sys.stderr)
                return 1
        print("pg_cron/pg_stat_kcache files present (preload required at runtime)")
        # Apache AGE: graph creation + one Cypher round-trip. Stepwise so a
        # failure names the statement (and dumps the server log tail) instead
        # of surfacing as an opaque psql exit in CI.
        import subprocess

        # One psql session for the whole sequence: AGE's cypher() hook only
        # handles the call in the session that parsed the surrounding setup.
        age_sql = (
            "set search_path = ag_catalog, \"$user\", public;"
            " create extension if not exists age;"
            " select create_graph('smoke_graph');"
            " select * from cypher('smoke_graph', $$ CREATE (:Smoke {name: 'age'}) $$) as (a agtype);"
            " select * from cypher('smoke_graph', $$ MATCH (n:Smoke) RETURN n.name $$) as (name agtype);"
        )
        # AGE declares graphid as an 8-byte PASSEDBYVALUE type, which 32-bit
        # PostgreSQL rejects (Datum is 4 bytes there) -- 32-bit ARM cannot
        # create the extension at all. It still compiles, so skip the check.
        if struct.calcsize("P") != 8:
            print("AGE skipped: 32-bit build (graphid is a passed-by-value 8-byte type)")
        else:
            try:
                age = server.psql(age_sql, on_error_stop=True)
            except subprocess.CalledProcessError as exc:
                print(f"AGE failed\n{exc.stderr}", file=sys.stderr)
                try:
                    print("--- server log (tail) ---\n" + "\n".join(server.log.read_text().splitlines()[-40:]), file=sys.stderr)
                except OSError:
                    pass
                return 1
            print(age.strip())
            if "age" not in age:
                print("AGE cypher round-trip failed", file=sys.stderr)
                return 1
        # Geo/utility extensions: CREATE EXTENSION plus one live query each.
        # ST_Transform is the PROJ check -- proj.db has to ship, or it fails
        # with "Cannot find proj.db"; pgr_dijkstra walks a two-node graph;
        # h3 and pg_uuidv7 are pure function calls.
        checks = [
            (
                "postgis",
                "select ST_AsText(ST_Transform(ST_SetSRID(ST_Point(0, 0), 4326), 3857));",
                "POINT(0 0)",
            ),
            (
                "pgrouting",
                "create temp table smoke_edges (id serial, source int, target int, cost float);"
                " insert into smoke_edges (source, target, cost) values (1, 2, 1);"
                " select string_agg(node::text, ',' order by seq)"
                " from pgr_dijkstra('select id, source, target, cost from smoke_edges', 1, 2, false);",
                "1,2",
            ),
            (
                "h3",
                "select h3_lat_lng_to_cell(point(-122.41795063018799, 37.775938728915946), 9);",
                "8928308280fffff",
            ),
            (
                "pg_uuidv7",
                "select substring(uuid_generate_v7()::text, 15, 1);",
                "7",
            ),
        ]
        for ext, sql, expected in checks:
            out = server.psql(f"create extension if not exists {ext};" + sql, on_error_stop=True)
            print(ext, out.strip().splitlines()[-1] if out.strip() else out)
            if expected not in out:
                print(f"{ext} query failed: expected {expected!r} in {out!r}", file=sys.stderr)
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
