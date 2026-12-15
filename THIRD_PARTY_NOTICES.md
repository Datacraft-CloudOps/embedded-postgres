# Third-party notices

## pgserver

The build system, packaging layout and the Python server-management layer of
this project are derived from **pgserver** by Oscar Moll,
<https://github.com/orm011/pgserver>, licensed under the Apache License,
Version 2.0 (see `LICENSE`). The files inherited from pgserver have been
modified in this project, as required by Section 4(b) of that license.

## PostgreSQL

The wheels produced by this project contain binaries of the PostgreSQL
Database Management System, built from the official source tarballs published
at <https://www.postgresql.org/ftp/source/>.

```
PostgreSQL Database Management System
(formerly known as Postgres, then as Postgres95)

Portions Copyright (c) 1996-2026, PostgreSQL Global Development Group

Portions Copyright (c) 1994, The Regents of the University of California

Permission to use, copy, modify, and distribute this software and its
documentation for any purpose, without fee, and without a written agreement
is hereby granted, provided that the above copyright notice and this
paragraph and the following two paragraphs appear in all copies.

IN NO EVENT SHALL THE UNIVERSITY OF CALIFORNIA BE LIABLE TO ANY PARTY FOR
DIRECT, INDIRECT, SPECIAL, INCIDENTAL, OR CONSEQUENTIAL DAMAGES, INCLUDING
LOST PROFITS, ARISING OUT OF THE USE OF THIS SOFTWARE AND ITS DOCUMENTATION,
EVEN IF THE UNIVERSITY OF CALIFORNIA HAS BEEN ADVISED OF THE POSSIBILITY OF
SUCH DAMAGE.

THE UNIVERSITY OF CALIFORNIA SPECIFICALLY DISCLAIMS ANY WARRANTIES,
INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY
AND FITNESS FOR A PARTICULAR PURPOSE. THE SOFTWARE PROVIDED HEREUNDER IS ON
AN "AS IS" BASIS, AND THE UNIVERSITY OF CALIFORNIA HAS NO OBLIGATIONS TO
PROVIDE MAINTENANCE, SUPPORT, UPDATES, ENHANCEMENTS, OR MODIFICATIONS.
```

## pgvector

The wheels contain the **pgvector** extension, <https://github.com/pgvector/pgvector>,
Copyright (c) 2021-2026 Andrew Kane, distributed under the PostgreSQL License
(same terms as above).

## PostGIS and pgRouting (GPL)

The wheels contain **PostGIS** 3.6.4 (<https://postgis.net>) and **pgRouting**
3.8.0 (<https://pgrouting.org>), both distributed under the GNU General Public
License, version 2 or later. They are unmodified builds of the upstream
release tarballs named in `pgbuild/Makefile`; the corresponding source is
available from those upstream locations and can be rebuilt with `make` in
`pgbuild/`.

PostGIS and pgRouting are the only GPL components here. This project's own
code stays under Apache-2.0, and the GPL libraries are loaded by the server as
separate shared objects, but if a GPL component is not acceptable to you,
build without the geo targets: `make postgres pgvector age pgxs-exts`.

## GEOS, PROJ, libxml2 and SQLite

PostGIS links **GEOS** 3.14.1 (<https://libgeos.org>, GNU LGPL version 2.1 or
later), **PROJ** 9.6.0 (<https://proj.org>, MIT/X11) with its `proj.db`
coordinate-system database, and a statically linked copy of **libxml2**
2.15.4 (<https://gitlab.gnome.org/GNOME/libxml2>, MIT) and a statically linked\n**json-c** 0.19 (<https://github.com/json-c/json-c>, MIT) for GeoJSON. The wheels carry
`libgeos`/`libgeos_c` and `libproj` beside the PostgreSQL binaries, plus
`share/proj/proj.db`; the multi-hundred-megabyte PROJ grid files are not
shipped. PROJ itself is built against the **SQLite** 3.50.2 amalgamation
(<https://sqlite.org>, public domain), linked statically.

## h3 and pg_uuidv7

The wheels contain **h3-pg** 4.5.0 (<https://github.com/postgis/h3-pg>) with
the **H3** core library it downloads at build time (<https://h3geo.org>), both
Apache License 2.0, and **pg_uuidv7** 1.8.0
(<https://github.com/fboulnois/pg_uuidv7>), Mozilla Public License 2.0.

## Apache AGE and PGXS extensions

The wheels contain the **Apache AGE** graph extension
(<https://github.com/apache/age>, Apache License 2.0) and standalone
PGXS extensions built from their upstream sources: **pg_cron**
(citusdata/pg_cron), **hypopg** (hypopg/hypopg), **pg_qualstats** and
**pg_stat_kcache** (powa-team), **rum** (postgrespro/rum), **ip4r**
(petere/ip4r, with a downstream PostgreSQL-18 TRUE/FALSE compat patch
applied at build time), **semver** (theory/pg-semver), **pgtap**
(theory/pgtap), and **pg_partman** (pgpartman/pg_partman). Each keeps
its upstream license (see the LICENSE file in each source tree; most
are the PostgreSQL License, MIT, or Apache-2.0).

## System libraries

Linux wheels may carry copies of shared libraries the PostgreSQL binaries link
against (for example zlib, <https://zlib.net/>, zlib License), placed there by
the manylinux wheel repair step. Each such library keeps its own license.

## MinGW-w64 runtime (Windows wheel)

The Windows wheel carries the runtime libraries of the MinGW-w64 toolchain
that built PostgreSQL, placed next to the executables in `bin/`:
`libwinpthread-1.dll` (MIT / BSD-style licence of the winpthreads project),
and, when the toolchain links them, `libgcc_s_seh-1.dll` and `libstdc++-6.dll`
(GNU GPL v3 with the GCC Runtime Library Exception, which permits this
redistribution) and `zlib1.dll` (zlib License). They are unmodified copies from
<https://www.mingw-w64.org/>.
