# Affordances: what to add, and why

**Status:** proposal, 2026-12-16.
**Context:** `embedded-postgres` 18.6.3 — PostgreSQL 18.6, 57 bundled
extensions, six wheel targets, build matrix green, nothing tagged yet.

This is a plan, not a spec. Each item names the user job it serves, the
surface it would add, and what it costs. Items are ordered by
(value × frequency of need) ÷ effort, and the ones that change behaviour are
flagged as such because they need a version bump and a changelog line.

---

## Durability pass (2026-12-16)

Added for the "runs for a decade" case, which reorders the priorities:

| Item | Surface |
|---|---|
| D1, D2 | `upgrade(pgdata, old_bindir=…)`, `upgrade_check(…)` — copy mode, refuses live clusters, same major and a missing old bindir |
| D4 | `pg.backup(directory, retention=…)` (per-database dumps + globals + manifest), `pg.verify_backup(path)` that restores into a throwaway cluster, `pg.amcheck()` |
| F1 (partial) | `pg.health()` — liveness, uptime, connections, disk free/used percent, log size |
| A1 | `profile='durable'`: log rotation, explicit fsync, `restart_after_crash`, checksums, `locale='C'` |
| A1 | `checksums` is now tri-state; PostgreSQL 18 enables checksums by default, so `False` is the opt-out |
| G4 | the package version is stamped into `pgdata`, and a mismatch warns on the next start |
| — | `prune_install.py --mode {minimal,upgradable,full}`; the default is now `upgradable`, which keeps every path into the shipped version |

Two things this pass corrected in the plan:

- **The prune was hostile to upgrades.** `minimal` left `ALTER EXTENSION … UPDATE`
  with nowhere to go. `upgradable` costs 8.6 MB more than `minimal` and keeps
  the whole upgrade surface into the current version, including PostGIS's
  `--ANY--` script.
- **`logging_collector` collides with `pg_ctl -l`.** The collector's default
  `log_directory` is `pgdata/log`, which `pg_ctl` already owns as a *file*; the
  server refuses to start with "Not a directory". The durable profile points it
  at `pgdata/pg_log`, and `log_path`/`log_text`/`health()` follow the collector
  when it is on.

## Identity pass (2026-12-16)

`auth='scram-sha-256'` was unusable: initdb refuses password authentication
without a superuser password, so the parameter I added failed at cluster
creation. Fixed, and the rest of B1/B2 landed with it:

| Item | Surface |
|---|---|
| A1 | `get_server(auth=…, password=…)` — `--pwfile`, never the command line; ValueError instead of an initdb failure |
| B1 | `pg.create_user(name, password=…, superuser=…, createdb=…)`, `pg.set_password(name, pw)` — password as a psql variable, so quoting is PostgreSQL's |
| B2 | `pg.add_hba_entry(...)`, `pg.hba_lines()` — appends and reloads, rejects multi-line injection |
| B3 (partial) | listening beyond loopback with `auth=trust` logs the consequence: plaintext, no TLS, superuser for anyone who connects |
| E2 | `get_uri`/`get_dsn`/`env` carry the password, so drivers and shell tools work after scram is on |

Still open from B: a hard refusal for remote trust (currently a warning), and
TLS, which this build cannot offer.

## Status (2026-12-16)

Landed, tested:

| Item | Surface |
|---|---|
| A1 (params only) | `get_server(locale=, encoding=, checksums=, auth=)` — defaults unchanged, so the *decision* about a deterministic default locale is still open |
| A3 | `get_server(preload=['pg_cron'])` |
| A4 | `pg.create_extensions([...])` |
| A5 | `get_server(port=, host=)` with range and bind-conflict checks |
| A6 | `get_server(socket_dir=)` |
| C3, C4 | `--pg-extension`, `--pg-port`, `--pg-host` |
| D3 | `pg.reconfigure(max_connections=200)` |
| D4 (part) | `pg.dumpall()`; `basebackup()` and `verify()` still absent |
| D5 | `pg.dump_sql()`, `pg.load_sql()`, `pg.execute_file()` |
| D7 | `embedded_postgres.list_servers()` |
| E1 | `pg_config(name)`, `pgxs_env()` + README recipe |
| E2, E3 | `pg.get_dsn()`, `pg.env()`, `__main__ --env` |
| E4–E6 | `pg.installed_extensions()`, `build_info()`, `pg.info()` |
| F4 | `pg.log_path` |

Already satisfied before this pass — recorded as gaps in the first draft by
mistake: **C1** transactional isolation (`pg_conn` already rolls back per test)
and **C2**'s primitive (`new_database(template=)` exists; only the plugin hook is
missing).

Still open, with the reason:

- **B1–B4** roles, HBA, listen guard — they change the trust posture, which is a
  product decision, not an implementation detail.
- **D1, D2** `upgrade()`, `upgrade_check()` — need two PostgreSQL majors in CI to
  be testable; shipping them untested would be worse than not shipping them.
- **D6, F1–F3** orphan reaping, `check()`, exception hierarchy, typed command
  stubs.
- **C2, C5** session template and dump-on-failure in the pytest plugin.
- **G1, G2, async** musllinux, split wheels, async facade — Wave 3 or decisions.

---

## How this list was built

Not from a wishlist. Each entry below is one of:

1. a gap found by reading `src/embedded_postgres/*.py` (`get_server`,
   `PostgresServer`, `pytest_plugin`, `__main__`, `utils`) against what people
   actually do with a database in a Python process;
2. a capability the wheel already ships but never exposes (the binaries in
   `pginstall/bin` are the richest source — `pg_upgrade`, `pg_dumpall`,
   `pg_basebackup`, `pgbench`, `pg_verifybackup`, `pg_amcheck` all ride along
   and are unreachable through the API);
3. something a competitor does — but only after checking that it *actually
   ships*, since `pgembed`'s README advertises four extension wheels that 404
   on PyPI and a `pg_duckdb` that is absent from its artifact;
4. a defect observed by running the code during this review (see Findings).

Effort scale: **XS** under 30 lines, **S** under 100, **M** roughly a day,
**L** needs build-system or CI work.

---

## Corrections to the first draft

Three claims did not survive contact with the code. They matter because two of
them were ranked near the top, and the ranking was wrong.

| Draft claim | What the code does | Consequence |
|---|---|---|
| "`get_server(port=...)` is the highest-value gap; `config={'port': ...}` half-works and fights port discovery." | `config={'port': '54339'}` pins the port cleanly — `postmaster.pid` reports 54339, the socket is `.s.PGSQL.54339`, the URI is right. | **Downgraded.** A `port=` parameter is ergonomic sugar and fail-fast validation (bind conflict, bad range), not a missing capability. Fix the README first. |
| "`check()` / doctor is M." | Binaries are cheap to probe; `list_extensions()` already parses the control tree; `pg_config --version` works. | **Upgraded to S.** Most of the diagnostic surface already exists as primitives. |
| "`pg_config()` makes PGXS builds work." | True, and better than expected — `pg_config` resolves its own location, verified from an extracted wheel. But `pgxs.mk` takes `PG_CONFIG` as a *variable* defaulting to `pg_config` on `PATH`, so a plain `make` picks the **system** PostgreSQL, not the wheel's. | The affordance is real **only** with `PG_CONFIG=<wheel>/pginstall/bin/pg_config` spelled out. Document the recipe, don't just expose a path. |
| "`dump`/`restore` exist but are 'path-only and format-implicit'." | `dump()` takes `format='custom'\|'plain'\|'tar'\|'directory'`, plus `extra_args`; `restore()` routes `.sql` to psql and everything else to `pg_restore --clean --if-exists`. One round trip is covered by `test_dump_and_restore`. | **Understated.** A working backup utility already ships; the gaps are cluster-wide and physical backups, restore atomicity, and string I/O — not basic capability. |

---

## Findings that reorder the list

### Finding 1. Cluster collation is inherited from the caller's environment (behaviour defect)

`ensure_pgdata_inited` calls:

```python
initdb(['--auth=trust', '--auth-local=trust', '--encoding=utf8',
        '-U', self.postgres_user], pgdata=self.pgdata, ...)
```

No `--locale`, so `initdb` takes the caller's `LANG`/`LC_*`. Observed on this
machine (`LANG=en_US.UTF-8`):

```
datcollate | datctype  | datlocprovider
en_US.UTF-8| en_US.UTF-8| c
```

A developer laptop and a CI runner (`LANG=C` or `C.UTF-8`) therefore produce
clusters with **different sort orders**, and `ORDER BY` results, index
behaviour on text, and any test asserting row order diverge by machine. libc
collations in particular treat case and punctuation loosely in comparisons,
which is the classic source of "passes locally, fails in CI" and of unique
indexes that reject two strings that look different.

The build disables ICU (`pg_config --configure` → `--without-icu`), but
PostgreSQL 17+ has the **builtin** locale provider, which needs no ICU and is
deterministic. This is the single highest-value behavioural fix in the list
and it is currently invisible.

### Finding 2. Authentication is hardcoded to `trust`, including replication

Generated `pg_hba.conf`, observed:

```
local   all          all                        trust
host    all          all    127.0.0.1/32        trust
host    all          all    ::1/128             trust
local   replication  all                        trust
host    replication  all    127.0.0.1/32        trust
host    replication  all    ::1/128             trust
```

Loopback-only, so it is not an open relay — a widened `listen_addresses` gets
no matching HBA line and is refused. But there is no API to add a role with a
password, no way to move to `scram-sha-256`, and WAL streaming is trusted for
any local process. For a dev wheel that is defensible; for anyone who reaches
for `listen_addresses='*'` to test a mobile client it is a foot-gun, and the
build has **no TLS at all** (`--without-openssl`). Say so out loud.

### Finding 3. `pg_config` is relocatable — the wheel can build third-party extensions

Verified by unzipping the macOS arm64 wheel to a temp directory and running the
shipped `pg_config`:

```
bindir             .../pgc/embedded_postgres/pginstall/bin
pkglibdir          .../pgc/embedded_postgres/pginstall/lib
includedir-server  .../pgc/embedded_postgres/pginstall/include/server
pgxs               .../pgc/embedded_postgres/pginstall/lib/pgxs/src/makefiles/pgxs.mk
```

All four paths resolve under the extraction point, and `pgxs.mk` ships. So
`make -C my_extension USE_PGXS=1 PG_CONFIG=...` works against a pip-installed
wheel with no system PostgreSQL. Two caveats to document: `PG_CONFIG` must be
set explicitly (see Corrections), and `make install` writes into
`site-packages/.../pginstall/`, which is fine in a venv and requires `--user`
or a venv in a system install.

---

## The list

### A. Provisioning and configuration

| Item | Surface | Effort | Notes |
|---|---|---|---|
| **A1. `initdb` options** | `get_server(locale=, encoding=, checksums=, auth=)` | S | The highest-value behaviour change: `locale` closes **Finding 1**. `checksums=True` → `--data-checksums` (silent corruption detection, ~2–5% write cost, worth offering). `auth='trust'\|'scram-sha-256'` closes **Finding 2**. Must fail loudly when the pgdata already exists, rather than silently ignoring the request — same contract `config=` already has. |
| **A2. Deterministic test preset** | `get_server(preset='test')` | XS | `fsync=off`, `full_page_writes=off`, `synchronous_commit=off`, `shared_buffers=64MB`, `max_connections=100`, plus `initdb --no-sync`. Turns "my test suite is slow" into one argument. Must be opt-in and documented as crash-unsafe — it is a throwaway cluster, so that is the point. |
| **A3. `preload=[...]`** | `get_server(preload=['pg_cron', 'pg_stat_kcache'])` | XS | Merges into `shared_preload_libraries`, resolving aliases through the same layer `create_extension` uses. Closes the most common extension failure without requiring the user to know the GUC name. |
| **A4. `create_extensions([...])`** | `{requested: enabled}` | XS | Plural twin of `create_extension`, which now exists. One call to turn a fresh cluster into a working dev database. |
| **A5. `port=` / `host=` with validation** | parameters on `get_server` | XS | Sugar plus fail-fast: verify the port is free and in range, and say "port 5432 is in use by …" instead of relaying postgres's bind failure. `config={'port': ...}` already works (see Corrections); this is about the error message. |
| **A6. `socket_dir=`** | parameter | S | `find_suitable_socket_dir` already picks a fallback when the path exceeds `sun_path`. Expose the choice so a test can assert on it, and expose `server.socket_dir` as a property. |

### B. Identity and network posture

| Item | Surface | Effort | Notes |
|---|---|---|---|
| **B1. Role helpers** | `create_user(name, password=None, superuser=False)`, `set_password`, `drop_user` | S | Use `psql` variables with `:'password'` so quoting is PostgreSQL's job, not ours — never string-format a password into SQL. |
| **B2. HBA management** | `add_hba_entry(kind, database, user, address, method)`, `hba_lines()` | S | Appends and reloads. Without this, enabling `scram-sha-256` means hand-editing a file the library owns. |
| **B3. Listen guard** | refuse `listen_addresses` beyond loopback unless `allow_remote=True` | XS | Cheap insurance: the transport is plaintext (**no TLS** in this build) and there is no HBA line for remote hosts. Make the consequence explicit rather than surprising. |
| **B4. Document the trust posture** | README + `check()` output | XS | One paragraph: trust on loopback, replication included, no TLS, how to change it. |

### C. Testing (the differentiator — `pgembed` ships no plugin at all)

| Item | Surface | Effort | Notes |
|---|---|---|---|
| **C1. Transactional isolation** | `pg_conn` wrapped in a savepoint, rolled back per test | S | Standard pattern; 10–100× faster than the current database-per-test, and it makes "one test polluted the next" structurally impossible. Keep `pg_database` for tests that genuinely need DDL isolation. |
| **C2. Session template** | clone a prepared database per test | S | `new_database(template=...)` already exists; the plugin just never uses it. `CREATE DATABASE … TEMPLATE prepared` is a file copy — the way to give every test a migrated schema without re-running migrations. |
| **C3. `--pg-extension=`** | repeatable option, preloaded and created once per session | XS | Pairs with A3/A4. |
| **C4. `--pg-port` / `--pg-host`** | options | XS | Paired with A5; lets CI publish a stable DSN. |
| **C5. `--pg-dump-on-failure`** | `pg_dumpall` + log tail next to the report | S | Nobody asks for it; everybody needs it the first time a test fails only in CI. |
| **C6. Fixture docs** | README recipe | XS | Document the isolation semantics — the current docstring is good, the README says nothing. |

### D. Operation and upgrades

**Already ships.** `dump(path, *, database=None, format='custom', extra_args=None)`
supports `custom`, `plain`, `tar` and `directory`, and
`restore(path, *, database=None, clean=True, extra_args=None)` feeds a `.sql`
dump to `psql` and everything else to `pg_restore --clean --if-exists`.
`extra_args` is the escape hatch for anything not listed below. Only the
`custom` format has a test (`test_dump_and_restore`); the other three are
uncovered. The items below are about what it cannot do.

| Item | Surface | Effort | Notes |
|---|---|---|---|
| **D1. `upgrade(pgdata)`** | runs `pg_upgrade --check`, then `--link` into a new directory, or the `pg_dumpall`/`psql` path | M | The one gap with a hard deadline. `prepare_pgdata` already raises on major mismatch and *tells the user to use `pg_upgrade`* while exposing no way to do it. Because the package version tracks the PostgreSQL major, 18.x → 19.x walls every persistent cluster. Needs old-and-new binaries in CI to be trustworthy. |
| **D2. `upgrade_check(pgdata)`** | `pg_upgrade --check`, no cluster touched | S | Answers "will this hurt?" before doing it. |
| **D3. `reconfigure(**settings)` / `restart(config=...)`** | apply new settings to an open cluster | S | Today a different `config=` on an already-open pgdata is refused, so changing `shared_buffers` requires closing every handle. |
| **D4. Cluster-wide, physical, atomic** | `dumpall(path)`, `basebackup(path)`, `verify(path)`; on restore `single_transaction=`, `no_owner=`, `schema_only=`/`data_only=` | S | `pg_dumpall`, `pg_basebackup` and `pg_verifybackup` ship and are unreachable, so a whole cluster — roles included — cannot be backed up at all today. `dump()` is per-database and path-only. Restore is not atomic: a failure mid-`--clean` leaves the target half-wiped, which `--single-transaction` fixes. `--no-owner --no-privileges` is needed whenever the dump came from a different owner name, which is common because this package always connects as `postgres`. |
| **D5. `dump_sql()` / `load_sql()`** | string in/out | XS | Makes "just recreate it" a one-liner and unblocks tests that compare schema dumps. |
| **D6. Orphan handling** | `stale_servers()`, `reap()` | S | The machinery exists privately (`DiskList` of pids, stale `postmaster.pid` recovery). After a `SIGKILL`ed test run, users are left with a live postmaster and no sanctioned way to see or stop it. |
| **D7. `list_servers()`** | handles open in this process | XS | `PostgresServer._instances` is already there; making it public is nearly free. |

### E. Integration and introspection

| Item | Surface | Effort | Notes |
|---|---|---|---|
| **E1. `pg_config(name)` / `pgxs_env()`** | wraps the shipped binary; returns `{PG_CONFIG, PGXS, PATH, ...}` | S | Closes **Finding 3**. Ship a README section: build a third-party extension against the wheel. No competitor can do this. |
| **E2. `get_dsn()` and `env()`** | libpq `key=value` form; `{PGHOST, PGPORT, PGUSER, PGDATABASE, ...}` | XS | `get_uri()` covers Python. Shell tools (`pg_dump`, `psql`, `alembic`, `django-admin`) need env vars. |
| **E3. `--env` on the CLI** | `eval "$(python -m embedded_postgres --env)"` | XS | The natural companion to E2, and how CI service steps are wired. |
| **E4. `installed_extensions()`** | `{name: version}` from `pg_extension` | XS | Pairs with `list_extensions()` to answer bundled vs enabled. |
| **E5. `build_info()`** | PG version, extension map, platform, wheel version | XS | Turns every bug report into a reproducible one; cheap to compute lazily. |
| **E6. `info()`** | one dict: version, port, socket, pid, pgdata, databases, extensions | XS | Replaces the four-call dance people write by hand; the CLI's `--json` is already 80% of it. |
| **E7. `execute_file(path)`** | `psql -f` | XS | Seeds and migrations without shelling out. |
| **E8. Framework recipes** | FastAPI, Django `DATABASES`, SQLAlchemy, Alembic | S | `get_uri(driver='psycopg2')` gets most of the way; docs are the deliverable. |

### F. Diagnostics and error taxonomy

| Item | Surface | Effort | Notes |
|---|---|---|---|
| **F1. `check()` / `--doctor`** | probes binaries, shared libraries, tzdata, socket length, control files, port | S | Every failure it checks is a bug already shipped in 18.6.0–18.6.3: a missing `libwinpthread-1.dll`, a missing timezone database, a too-long socket path, DLL resolution from a bare `PATH`. A doctor makes the *next* one a one-command report. |
| **F2. Exception hierarchy** | `EmbeddedPostgresError` base; `NotBuiltError`, `UpgradeRequiredError`, `ExtensionNotBundledError`, `AlreadyRunningError` | S | Callers currently catch `ValueError`/`RuntimeError`/`CalledProcessError` and parse messages. Subclass the existing builtins so nothing breaks. |
| **F3. Typed command surface** | `.pyi` or `TYPE_CHECKING` overloads for the ~45 generated commands | S | `_commands` builds callables at import time, so `py.typed` ships but checkers see nothing. This repo's own workflow (`pyrefly check`) is the first victim. |
| **F4. Log affordances** | `log_path` property, `log_tail(lines)` already exists | XS | Add the path; scripts want to `tail -f` it. |

### G. Distribution and platform

| Item | Decision | Effort | Notes |
|---|---|---|---|
| **G1. musllinux** | commit, or document the glibc workaround | L | A second toolchain for GEOS/PROJ/AGE, not a flag flip. `pgembed`'s 12.6 MB musl wheel dodges this by dropping every extension. Decide it as a project. |
| **G2. Split extension wheels** | defer until size complaints | L | Sound idea (a 33 MB Windows wheel), but packaging, not affordance. |
| **G3. Windows long paths** | document `pgdata` under `MAX_PATH`, antivirus interference | XS | We support Windows properly; the operational notes are missing. |
| **G4. Version policy** | document when the PG major moves | XS | Sets expectations for D1 and for anyone pinning the wheel. |

---

## Priority

**Wave 1 — this week, cheap and behaviour-defining**

1. A1 `initdb` options, with `locale` defaulting to a deterministic builtin
   locale (**Finding 1**) — the only item here that changes results on existing
   machines, so it wants a minor bump and a changelog line.
2. A3 `preload=`, A4 `create_extensions()`, C3 `--pg-extension` — one coherent
   story about extensions, finishing what `create_extension` started.
3. C1 transactional isolation, C2 session template — makes the test story
   strictly better than any competitor's, not merely present.
4. E1 `pg_config()`/`pgxs_env()` + the recipe — free capability already in the
   wheel (**Finding 3**).

**Wave 2 — the operational surface**

5. D1/D2 `upgrade()` and `upgrade_check()` — longest shadow; not urgent today,
   urgent the day PostgreSQL 19 lands.
6. B1/B2 role and HBA helpers, B3 listen guard (**Finding 2**).
7. F1 `check()`, F2 exception hierarchy.
8. E2/E3 `env()` and `--env`.

**Wave 3 — polish and reach**

9. D3–D7 reconfigure, backup breadth, orphans.
10. E4–E8 introspection, files, framework recipes.
11. F3 typed surface, G1/G2 distribution decisions.

---

## Non-goals

Recorded so they do not creep back in as "obviously useful":

- **Connection pooling.** SQLAlchemy's `QueuePool` and psycopg's pool do this
  with knobs users already understand. Wrapping them hides tuning.
- **An ORM/DSN abstraction beyond `get_uri(driver=...)`.** That is the right
  amount of help.
- **TLS.** The build is `--without-openssl`. The honest move is to state the
  limit and refuse remote listening by default (B3), not to simulate a secure
  transport.
- **In-process embedding.** PostgreSQL cannot run inside the Python process;
  the "embedded" in the name means "self-contained wheel", not "SQLite". Say
  it in the README.
- **Replication topology management.** `pg_basebackup`/`pg_createsubscriber`
  ship, and exposing them as thin pass-throughs (D4) is enough.
- **A downloader mode** (fetch binaries at install time). That is a different
  product with different failure modes; the whole point here is that the wheel
  already contains the binaries.
- **Windows service registration.** Supervisors exist.

---

## Decisions needed

1. **Change the default locale?** Deterministic builtin locale is correct for a
   test-focused wheel but alters sort order for existing users — minor version
   bump, or opt-in parameter only?
2. **Authentication default:** keep `trust` and document, or default to
   `scram-sha-256` with a generated password and break every existing
   `pg.get_uri()` consumer that assumes trust?
3. **musllinux:** commit to the toolchain, or document "use a glibc image"?
4. **Async facade:** worth a second API surface, or explicitly out of scope
   until someone asks with a use case?
5. **Split wheels:** only on evidence of size complaints, or never?

---

## Evidence appendix

Commands run during this review, so the claims above are checkable:

| Claim | How verified |
|---|---|
| collation inherited from environment | started a server, `select datcollate, datctype, datlocprovider from pg_database where datname='postgres'` → `en_US.UTF-8 \| en_US.UTF-8 \| c`; host `LANG=en_US.UTF-8`; `initdb` call has no `--locale` |
| trust auth incl. replication | printed non-comment lines of the generated `pgdata/pg_hba.conf` |
| `config={'port': ...}` works | `get_server(config={'port': '54339'})` → `postmaster.pid` port 54339, URI on the matching socket |
| `pg_config` is relocatable | unzipped the published macOS arm64 wheel to `/tmp`, ran `pg_config --bindir --pkglibdir --includedir-server --pgxs` — all under the extraction point |
| `pgxs.mk` needs `PG_CONFIG` | `grep PG_CONFIG pgxs.mk` → `PG_CONFIG = pg_config` default (line 13) |
| no ICU, no readline, no OpenSSL | `pg_config --configure` |
| upgrade binaries ship but are unexposed | `ls pginstall/bin` → `pg_upgrade`, `pg_dumpall`, `pg_basebackup`, `pg_rewind`, `pg_checksums`, `pg_verifybackup`, `pg_combinebackup`, `pg_createsubscriber`, `pgbench`, `pg_amcheck`; none appear in `PostgresServer` or `__init__` |
| no async anywhere | `grep -rn async src/embedded_postgres/*.py` → no matches |
| pytest plugin surface | read `pytest_plugin.py`: `pg`, `pg_uri`, `pg_database`, `pg_conn`; options `--pgdata`, `--pg-cleanup-mode`, `--pg-config` |
| competitors advertise what they do not ship | `pypi.org/simple/pgembed-pgvector/` etc. → 404; `duckdb` file count in `pgembed-0.2.0` manylinux wheel → 0 |
