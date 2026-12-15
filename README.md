# embedded-postgres

PostgreSQL server binaries as a pip-installable wheel, plus a small Python
layer that runs `initdb`, starts and stops the server, and hands you a
connection URI. No system PostgreSQL, no root, no Docker.

```python
import embedded_postgres

with embedded_postgres.get_server() as pg:
    print(pg.get_uri())     # postgresql://postgres:@/postgres?host=/tmp/...
    pg.psql("create extension vector")
```

## Quick start

**A throwaway cluster** (created in the temp directory, deleted on exit):

```python
with embedded_postgres.get_server() as pg:
    ...
```

**A persistent one** (kept, stopped on exit):

```python
with embedded_postgres.get_server("/var/lib/app/pgdata") as pg:
    ...
```

`get_server()` returns a server that has already been initialised and started,
and that stops — or is deleted — when the last handle in every process is
closed. The directory passed in is created, if needed, and tightened to `0700`
on POSIX; a non-empty directory that is not a PostgreSQL data directory, or one
initialised by a different PostgreSQL major, raises instead of being touched.

`cleanup_mode` controls the ending: `'auto'` (default) means *delete* for a
throwaway server and *stop* when you named a directory, `'stop'` leaves the data
directory in place, `'delete'` removes it, `None` leaves the server running.

## pytest

Installing the package registers fixtures automatically — there is nothing to
import and no `conftest.py` to write:

```python
def test_orders(pg_conn):
    pg_conn.execute("create table orders (id int)")
    pg_conn.execute("insert into orders values (1)")
    assert pg_conn.execute("select count(*) from orders").fetchone() == (1,)
```

| fixture | scope | what it is |
|---|---|---|
| `pg` | session | the `PostgresServer` |
| `pg_uri` | session | connection URI for the default database |
| `pg_database` | function | a fresh database, dropped afterwards |
| `pg_conn` | function | a DBAPI connection to that database, rolled back and closed |

Each test gets its own database, cloned from `template0` in tens of
milliseconds, so tests stay isolated without paying for a cluster start. The
server itself is shared for the whole session, and still honours the
process-wide handle count.

Options:

```
--pgdata=PATH           use this cluster instead of a temporary one
--pg-cleanup-mode=...   auto (default), stop, delete, none
--pg-config=K=V         a PostgreSQL setting applied at start; repeatable
```

`pg_conn` needs a driver — `pip install 'embedded-postgres[connect]'` pulls in
psycopg 3; psycopg2 works too.

## Server settings

Anything in `postgresql.conf` can be set at start, which is what extensions with
a background worker or a preload requirement need:

```python
with embedded_postgres.get_server(
    config={
        "shared_preload_libraries": "pg_cron,pg_stat_kcache",
        "max_connections": "200",
        "fsync": "off",
    }
) as pg:
    ...
```

Settings take effect at start; asking for different ones on an already-open
server raises rather than being silently ignored. Use `pg.reload()` for
settings that do not need a restart, and `pg.restart()` when they do.

## Working with the server

```python
pg.get_uri()                       # postgresql://...
pg.get_uri(database="app")         # a specific database
pg.get_uri(driver="psycopg2")      # postgresql+psycopg2://..., for SQLAlchemy
pg.get_pid()
pg.start(); pg.stop(); pg.restart(); pg.reload()

pg.psql("select 1")                # SQL through the bundled psql
pg.psql("...", database="app", tuples_only=True, on_error_stop=True)

pg.connect()                       # DBAPI connection (psycopg 3, then psycopg2)
pg.create_database("app"); pg.drop_database("app")
pg.database_exists("app")
with pg.new_database() as db:      # Database: .name, .uri, .connect(), .psql()
    ...

pg.dump("app.dump", database="app")            # bundled pg_dump
pg.restore("app.dump", database="app")         # bundled pg_restore, or psql for .sql
pg.log_text(); pg.log_tail(50)                 # the server log
```

Identifier and value handling is not string interpolation: database names are
quoted (and percent-encoded into the URI) and settings are validated, so a name
containing quotes or a semicolon is a name, not SQL.

## Command line

```console
$ python -m embedded_postgres --print-uri
postgresql://postgres:@/postgres?host=/var/folders/...

$ python -m embedded_postgres ./pgdata --database app --json
{"uri": "...", "pgdata": "...", "pid": 12345, "database": "app", "version": "18.6"}
```

Without `--print-uri` it stays in the foreground until `SIGINT`/`SIGTERM`, then
shuts the server down — a service step for CI, or a local database with no
Docker in sight.

## What ships in the wheel

- PostgreSQL server, client tools and contrib (`world-bin`, no docs);
  `--without-readline --without-icu`, no OpenSSL — the server listens on
  localhost or a Unix socket only.
- **pgvector** 0.8.6, **Apache AGE** (openCypher graph), and a tier of
  standalone PGXS extensions: `pg_cron`, `hypopg`, `pg_qualstats`,
  `pg_stat_kcache`, `rum`, `ip4r`, `semver`, `pgtap`, `pg_partman`,
  `pg_uuidv7` (timestamp-ordered UUIDs).
  `pg_cron` and `pg_stat_kcache` need `shared_preload_libraries` — pass it
  through `config=` as above.
- **PostGIS** 3.6 (vector core) with **pgRouting** 3.8, **h3** 4.5, GEOS 3.14
  and PROJ 9.6. Raster, topology, SFCGAL, the address standardizer and the
  tiger geocoder are not built; `ST_Transform` works because the wheel carries
  `proj.db`, and GeoJSON works through a bundled json-c.

```python
with embedded_postgres.get_server() as pg:
    pg.psql("create extension postgis; create extension pgrouting;")
    pg.psql("create extension h3; create extension pg_uuidv7;")
    pg.psql("select ST_AsText(ST_Transform(ST_Point(13.4, 52.5), 4326, 3857));")
```

PostGIS and pgRouting are GPL-2.0+: see `THIRD_PARTY_NOTICES.md` if that
matters for what you ship. The macOS arm64 wheel is about 22 MB with all of
the above (binaries stripped, PROJ grids excluded); CI prints the size of
every platform's wheel.

## Status

Early. This project started on 2026-09-07 as a fork of
[pgserver](https://github.com/orm011/pgserver), which had stopped at
PostgreSQL 16.2 in mid-2024. The goals that justify a separate project:

- **current PostgreSQL** (18.6 today), with minor releases picked up as they ship;
- **Linux aarch64 and armv7l** wheels next to x86_64, macOS and Windows;
- **one wheel per platform** (`py3-none-<platform>`) instead of one per Python version;
- **contrib** modules such as `pg_stat_statements` shipped alongside `pgvector`,
  **Apache AGE** (openCypher graph), and the PGXS tier above.

Current state (2026-09-07): PostgreSQL 18.6 + pgvector 0.8.6 build and pass
the test suite on six targets — `manylinux_2_28` x86_64 and aarch64,
`manylinux_2_31` armv7l (32-bit Raspberry Pi OS bullseye or newer; runs the
dependency-free smoke test instead of the full suite), `macosx_11_0` arm64 and
x86_64, `win_amd64` — 11–17 MB per wheel. Releases go to GitHub Releases and
PyPI: `pip install embedded-postgres`.

## Windows and Administrator accounts

PostgreSQL's tools refuse to run with Administrator rights: `initdb`,
`pg_ctl` and `postgres` re-launch themselves with a *restricted token* in which
the Administrators group is deny-only. Any directory that is reachable only
through that group is then invisible to them — including the binaries
themselves. Since CPython 3.12.4, `tempfile.mkdtemp()` on Windows creates
exactly such directories (SYSTEM, Administrators and the owner; for an
administrator the owner *is* Administrators). Symptom:

```
invalid binary "...\embedded_postgres\pginstall\initdb.exe": Permission denied
initdb: error: program "postgres" is needed by initdb but was not found in the same directory as "initdb"
```

If you run as Administrator, keep the package and the data directory out of
`mkdtemp()`-created trees, or grant your user an explicit ACE
(`icacls <dir> /grant "%USERNAME%:(OI)(CI)F" /T`). Regular user accounts and
directories created with `os.mkdir()` / `python -m venv` are unaffected —
which is why an ephemeral `get_server()` creates its directory with `mkdir`.

## Versioning

The package version mirrors the bundled PostgreSQL release: `MAJOR.MINOR` are
PostgreSQL's, the third number counts this package's own revisions for that
PostgreSQL version. `18.6.0` is the first packaging of PostgreSQL 18.6.

## How it is built

`pgbuild/Makefile` downloads the sources (PostgreSQL, pgvector, AGE, the PGXS
extensions, and for the geo stack SQLite, libxml2, json-c, GEOS, PROJ, PostGIS,
Boost headers, pgRouting and h3), builds them with `configure`/`make` or CMake,
and installs the result into `src/embedded_postgres/pginstall/`. `cibuildwheel`
runs that build once per platform in CI and packages the tree into a wheel.
Nothing is compiled on the user's machine.

Build-time dependencies live in `pgbuild/deps/`, which never ships: only the
shared objects PostGIS loads at run time (`libgeos`, `libgeos_c`, `libproj`)
and `share/proj/proj.db` are copied into the shipped tree, and on macOS their
install names are rewritten to `@rpath` so the tree stays relocatable. PROJ's
grid files (~775 MB) are deliberately not shipped — without them `ST_Transform`
still handles every coordinate system defined analytically, but grid-shift
based transformations fall back to the plain ellipsoid.

PostGIS's configure flags keep the wheel to the vector core:
`--without-raster --without-topology --without-sfcgal
--without-address-standardizer --without-tiger --without-protobuf`.

Configure flags: `--without-readline --without-icu`. No OpenSSL — the server
is meant to listen on localhost or a Unix socket.

## License

Apache License 2.0 for this project's own code. The bundled PostgreSQL and
pgvector binaries are distributed under the PostgreSQL License. See `NOTICE`
and `THIRD_PARTY_NOTICES.md`.
