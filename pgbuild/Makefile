SHELL := /bin/bash
# Parallel jobs for the PostgreSQL build. A bare `make -j` (unlimited) exhausts
# the process limit on the macOS runners once world-bin is built:
# "clang: error: unable to execute command: posix_spawn failed: Resource
# temporarily unavailable". nproc on Linux, sysctl on macOS, 4 elsewhere.
JOBS := $(shell nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)
# On Windows (Git Bash) `pwd` is a POSIX path such as /d/a/...; PostgreSQL's own
# recipes hand the prefix to native tools — zic among them — which read it as a
# drive-relative path and wrote the timezone database beside the tree, so the
# 18.6.0/18.6.1 Windows wheels shipped without share/timezone. Use the native
# form (D:/a/...) wherever cygpath exists; autoconf accepts a drive-letter prefix.
PWD_NATIVE := $(shell cygpath -m "$$(pwd)" 2>/dev/null || pwd)
INSTALL_PREFIX := $(PWD_NATIVE)/../src/embedded_postgres/pginstall/
BUILD := $(shell pwd)/pgbuild/

# True on Git Bash and on a plain MSYS prompt: both drive MinGW tools.
IS_MSYS := $(if $(filter Msys,$(shell uname -o 2>/dev/null)),1,$(if $(filter MINGW%,$(shell uname -s | cut -c1-5)),1,))

# Every CMake dependency has to use the same generator: on Windows CMake would
# otherwise default to Visual Studio, whose MSVC-built DLLs cannot be loaded by
# the MinGW postgres.exe. The MinGW Makefiles generator looks for
# `mingw32-make` by name, which Git Bash does not ship; point it at the make
# that is there instead.
ifeq ($(IS_MSYS),1)
CMAKE_GENERATOR := -G "MinGW Makefiles" -DCMAKE_MAKE_PROGRAM=$(shell command -v make)
else
CMAKE_GENERATOR :=
endif

comma := ,
# macOS: clang needs the SDK that belongs to the selected Xcode. An inherited
# SDKROOT can be stale (pointing at an SDK a later Xcode removed) or unset in
# a bare shell, and either way clang then fails on the most basic headers.
# xcrun knows the right directory (it follows xcode-select), so use it
# whenever SDKROOT does not point at a real SDK.
ifeq ($(shell uname -s),Darwin)
# xcrun echoes back whatever SDKROOT says, even when it does not exist, so it
# has to be unset for xcrun to report the SDK of the selected Xcode.
SDKROOT := $(if $(wildcard $(SDKROOT)),$(SDKROOT),$(shell env -u SDKROOT xcrun --show-sdk-path 2>/dev/null))
export SDKROOT
endif

# Debug symbols are a large share of what the build produces (postgres alone
# carries ~1 MB of DWARF), and nothing in the wheel is meant to be debugged.
# `strip -x` drops locals and debug info but keeps the external symbols
# PostgreSQL resolves extension entry points through; --strip-unneeded is the
# ELF equivalent. Strip rewrites the file, which invalidates the ad-hoc
# signature arm64 requires, so sign again afterwards.
define strip_binaries
	if command -v strip >/dev/null 2>&1; then \
		if [ "$$(uname -s)" = Darwin ]; then \
			flags=-x; \
		else \
			flags=--strip-unneeded; \
		fi; \
		for f in $(INSTALL_PREFIX)/bin/* $(INSTALL_PREFIX)/lib/*.dylib $(INSTALL_PREFIX)/lib/*.so; do \
			[ -f "$$f" ] || continue; \
			strip $$flags "$$f" 2>/dev/null || true; \
			if [ "$$(uname -s)" = Darwin ]; then \
				codesign --force --sign - "$$f" 2>/dev/null || true; \
			fi; \
		done; \
	fi
endef

# Linux: PostgreSQL embeds an absolute build-tree RUNPATH (its libdir) in
# every binary, and PostGIS's -lgeos_c/-lproj/-llibxml2 lookups leave more of
# the same. None of those paths exist on a user's machine, so once the wheel
# is unpacked into site-packages psql cannot find libpq and CREATE EXTENSION
# postgis cannot find libgeos_c. Rewrite to $ORIGIN-relative runpaths:
# bin/* find ../lib, lib/*.so* find their own directory. patchelf ships in
# the manylinux images; without it this is a no-op (the wheel then only
# works from the build tree's absolute path).
define linux_relink
	if [ "$$(uname -s)" = Linux ] && command -v patchelf >/dev/null 2>&1; then \
		for f in $(INSTALL_PREFIX)/bin/*; do \
			[ -f "$$f" ] || continue; \
			patchelf --set-rpath '$$ORIGIN/../lib' "$$f" 2>/dev/null || true; \
		done; \
		for d in $(INSTALL_PREFIX)/lib; do \
			for f in $$d/*.so $$d/*.so.*; do \
				[ -f "$$f" ] || continue; \
				patchelf --set-rpath '$$ORIGIN' "$$f" 2>/dev/null || true; \
			done; \
		done; \
	fi
endef

# minimal = smallest wheel (no upgrade paths); upgradable = every path into
# the version we ship; full = everything upstream installed.
PRUNE_MODE ?= upgradable

.PHONY: all
all: postgres pgvector age pgxs-exts postgis pgrouting h3 pg_uuidv7
	# Migration scripts for versions this package never shipped cannot run
	# against a cluster it created; they are a third of share/extension.
	$(or $(PYTHON),python3) $(CURDIR)/prune_install.py --root $(INSTALL_PREFIX) --mode $(PRUNE_MODE)
	$(call strip_binaries)
	$(call linux_relink)

### postgres
POSTGRES_VERSION := 18.6
POSTGRES_URL := https://ftp.postgresql.org/pub/source/v$(POSTGRES_VERSION)/postgresql-$(POSTGRES_VERSION).tar.gz
POSTGRES_SRC := postgresql-$(POSTGRES_VERSION)
POSTGRES_BLD := $(POSTGRES_SRC)

$(POSTGRES_SRC).tar.gz:
	curl -L -O $(POSTGRES_URL)

## extract
$(POSTGRES_SRC)/configure: $(POSTGRES_SRC).tar.gz
	# Extract only once: a cached tree already has the sources, and
	# re-extracting over it is slow (and once hung under Windows tar).
	test -f $@ || tar xzf $(POSTGRES_SRC).tar.gz
	touch $@

## configure
$(POSTGRES_BLD)/config.status: $(POSTGRES_SRC)/configure
	mkdir -p $(POSTGRES_BLD)
	cd $(POSTGRES_BLD) && ../$(POSTGRES_SRC)/configure --prefix=$(INSTALL_PREFIX) --without-readline --without-icu

## build
# https://stackoverflow.com/questions/68379786/
# for explanation of unsetting make env variables prior to calling postgres' own make
$(POSTGRES_BLD)/src/bin/initdb/initdb: $(POSTGRES_BLD)/config.status
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS && $(MAKE) -C $(POSTGRES_BLD) -j$(JOBS) world-bin

## install to INSTALL_PREFIX
# The installed server binary, as a prerequisite for everything below. On
# Windows it is postgres.exe, and a literal `postgres` never exists -- which
# made every extension look out of date on the next make.
PG_BIN := $(INSTALL_PREFIX)/bin/$(if $(IS_MSYS),postgres.exe,postgres)

$(PG_BIN): $(POSTGRES_BLD)/config.status
	mkdir -p $(INSTALL_PREFIX)
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS && $(MAKE) -C $(POSTGRES_BLD) -j$(JOBS) install-world-bin
	@test -f '$(INSTALL_PREFIX)/share/timezone/UTC' || { echo 'timezone database missing from $(INSTALL_PREFIX)/share — zic wrote elsewhere'; exit 1; }
	# Windows (MinGW): postgres.exe imports libwinpthread-1.dll from the compiler's
	# runtime, which no user has on PATH (18.6.0–18.6.2 died with 0xC0000135,
	# STATUS_DLL_NOT_FOUND, the moment initdb ran "postgres -V" outside Git Bash).
	# Ship every MinGW runtime DLL the binaries could need next to them.
	@if [ "$$(uname -o 2>/dev/null)" = "Msys" ] || [ "$$(uname -s | cut -c1-5)" = "MINGW" ]; then 		gccdir=$$(dirname "$$(command -v gcc)"); 		for dll in libwinpthread-1.dll libgcc_s_seh-1.dll libstdc++-6.dll zlib1.dll; do 			[ -f "$$gccdir/$$dll" ] && cp -v "$$gccdir/$$dll" '$(INSTALL_PREFIX)/bin/'; 		done; true; 	fi

.PHONY: postgres
postgres: $(PG_BIN)

### pgvector
PGVECTOR_TAG := v0.8.6
PGVECTOR_URL := https://github.com/pgvector/pgvector/archive/refs/tags/$(PGVECTOR_TAG).tar.gz
PGVECTOR_DIR := pgvector-$(PGVECTOR_TAG)

$(PGVECTOR_DIR).tar.gz:
	curl -L -o $(PGVECTOR_DIR).tar.gz $(PGVECTOR_URL)

$(PGVECTOR_DIR)/Makefile: $(PGVECTOR_DIR).tar.gz
	# tar extract into pgvector-$(PGVECTOR_TAG)
	mkdir -p $(PGVECTOR_DIR)
	test -f $(PGVECTOR_DIR)/Makefile || tar xzf $(PGVECTOR_DIR).tar.gz -C $(PGVECTOR_DIR) --strip-components=1
	touch $(PGVECTOR_DIR)/Makefile

$(INSTALL_PREFIX)/lib/vector.so: $(PGVECTOR_DIR)/Makefile $(PG_BIN)
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS \
		&& export PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config \
		&& $(MAKE) -C $(PGVECTOR_DIR) -j$(JOBS) \
		&& $(MAKE) -C $(PGVECTOR_DIR) install

.PHONY: pgvector
pgvector: postgres $(INSTALL_PREFIX)/lib/vector.so

### Apache AGE (graph extension, openCypher)
# AGE tracks PostgreSQL majors by branch name (PG18/...) rather than
# release tags; 1.8.0 for PG18 is still rc upstream -- bump deliberately.
AGE_REF := PG18/v1.8.0-rc0
AGE_DIR := age-src

# AGE's parser generation needs a GNU bison (>= 3): Apple's bundled
# bison 2.3 rejects its flags. Prefer Homebrew bison on macOS when present
# (CI installs it; see build-and-test.yml). BISON/FLEX env (Windows
# winflexbison) still wins when set.
AGE_BISON := $(if $(BISON),$(BISON),bison)
ifeq ($(shell uname -s),Darwin)
ifneq ($(wildcard /opt/homebrew/opt/bison/bin/bison),)
AGE_BISON := /opt/homebrew/opt/bison/bin/bison
endif
ifneq ($(wildcard /usr/local/opt/bison/bin/bison),)
AGE_BISON := /usr/local/opt/bison/bin/bison
endif
endif
# Full flag set (command-line BISONFLAGS overrides AGE's target-specific
# +=): --defines for the generated header, plus -Wno-error for the
# bison-3.8 deprecation warnings AGE's grammar still emits.
AGE_BISONFLAGS := --defines=src/include/parser/cypher_gram_def.h -Werror -Wno-error=conflicts-sr -Wno-error=conflicts-rr -Wno-error=other -Wno-error=deprecated

$(AGE_DIR)/Makefile:
	git clone --depth 1 --branch '$(AGE_REF)' https://github.com/apache/age.git $(AGE_DIR)

# Built serially (no -j): parallel builds race on the generated parser
# header (cypher_gram_def.h) that several objects include.
ifeq ($(shell uname -s),Darwin)
AGE_LIB := age.dylib
else ifneq ($(IS_MSYS),)
AGE_LIB := age.dll
else
AGE_LIB := age.so
endif

# AGE does not compile under MinGW as shipped: its bison tokens STRING and
# CHAR collide with the STRING/CHAR typedefs in winnt.h, DELETE/IN/CALL/
# OPTIONAL are macros in winnt.h/rpcndr.h, and cypher_gram.y uses `uint`,
# which POSIX provides and MinGW does not. Rename the tokens (grammar,
# cypher_parser.c's type_map and the keyword list must agree) and spell the
# type out. Idempotent seds, applied only on Windows.
ifeq ($(IS_MSYS),1)
$(INSTALL_PREFIX)/lib/$(AGE_LIB): $(AGE_DIR)/Makefile $(PG_BIN)
	# Each patch is guarded by a marker it introduces, so a repeated make
	# (the workflow builds on the host and cibuildwheel builds again) is a
	# no-op instead of prefixing AGE_DELETE into AGE_AGE_DELETE.
	if ! grep -q AGE_STRING $(AGE_DIR)/src/backend/parser/cypher_gram.y; then \
		sed -i.bak \
			-e 's/%token <string> DECIMAL STRING/%token <string> DECIMAL AGE_STRING/' \
			-e 's/%token <character> CHAR/%token <character> AGE_CHAR/' \
			-e 's/DELETE DESC DESCENDING/AGE_DELETE DESC DESCENDING/' \
			-e 's/detach_opt DELETE expr_list/detach_opt AGE_DELETE expr_list/' \
			-e 's/| DELETE /| AGE_DELETE /' \
			-e 's/^    | STRING$$/    | AGE_STRING/' \
			-e 's/    uint nlen = 0;/    unsigned int nlen = 0;/' \
			-e 's/^                 CALL CASE/                 AGE_CALL CASE/' \
			-e 's/^                 IN IS/                 AGE_IN IS/' \
			-e 's/OPERATOR OPTIONAL OR/OPERATOR AGE_OPTIONAL OR/' \
			-e 's/^%nonassoc IN IS/%nonassoc AGE_IN IS/' \
			-e 's/^    CALL expr_func_norm/    AGE_CALL expr_func_norm/' \
			-e 's/| CALL expr_var/| AGE_CALL expr_var/' \
			-e 's/| CALL expr_func_norm YIELD/| AGE_CALL expr_func_norm YIELD/g' \
			-e 's/^    OPTIONAL$$/    AGE_OPTIONAL/' \
			-e 's/ IN expr/ AGE_IN expr/g' \
			-e 's/| CALL       {/| AGE_CALL       {/' \
			-e 's/| IN         {/| AGE_IN         {/' \
			-e 's/| OPTIONAL   {/| AGE_OPTIONAL   {/' \
			$(AGE_DIR)/src/backend/parser/cypher_gram.y; \
		sed -i.bak -e 's/^        STRING,/        AGE_STRING,/' -e 's/^        CHAR,/        AGE_CHAR,/' \
			$(AGE_DIR)/src/backend/parser/cypher_parser.c; \
		sed -i.bak \
			-e 's/PG_KEYWORD("delete", DELETE,/PG_KEYWORD("delete", AGE_DELETE,/' \
			-e 's/PG_KEYWORD("call", CALL,/PG_KEYWORD("call", AGE_CALL,/' \
			-e 's/PG_KEYWORD("in", IN,/PG_KEYWORD("in", AGE_IN,/' \
			-e 's/PG_KEYWORD("optional", OPTIONAL,/PG_KEYWORD("optional", AGE_OPTIONAL,/' \
			$(AGE_DIR)/src/include/parser/cypher_kwlist.h; \
	fi
	rm -f $(AGE_DIR)/src/backend/parser/cypher_gram.y.bak \
		$(AGE_DIR)/src/backend/parser/cypher_parser.c.bak \
		$(AGE_DIR)/src/include/parser/cypher_kwlist.h.bak
	# agtype.c's age_timestamp() uses clock_gettime, which MinGW's time.h
	# does not declare; fall back to GetSystemTimeAsFileTime on Windows.
	if ! grep -q GetSystemTimeAsFileTime $(AGE_DIR)/src/backend/utils/adt/agtype.c; then \
		sed -i.bak \
			-e 's|    clock_gettime(CLOCK_REALTIME, &ts);|#ifdef WIN32\n    { FILETIME ft; unsigned long long t; GetSystemTimeAsFileTime(\&ft); memcpy(\&t, \&ft, sizeof(t)); ts.tv_sec = (time_t)((t - 116444736000000000ULL) / 10000000ULL); ts.tv_nsec = (long)((t % 10000000ULL) * 100ULL); }\n#else\n    clock_gettime(CLOCK_REALTIME, \&ts);\n#endif|' \
			$(AGE_DIR)/src/backend/utils/adt/agtype.c; \
	fi
	rm -f $(AGE_DIR)/src/backend/utils/adt/agtype.c.bak
	# age_load.c uses realpath(), which MinGW does not have; resolve with
	# GetFullPathNameA instead (strdup to match the free() at the call sites).
	if ! grep -q GetFullPathNameA $(AGE_DIR)/src/backend/utils/load/age_load.c; then \
		sed -i.bak \
			-e 's|    resolved = realpath(path, NULL);|#ifdef WIN32\n    { char buf[PATH_MAX]; DWORD n = GetFullPathNameA(path, sizeof(buf), buf, NULL); resolved = (n > 0 \&\& n < sizeof(buf)) ? strdup(buf) : NULL; }\n#else\n    resolved = realpath(path, NULL);\n#endif|' \
			$(AGE_DIR)/src/backend/utils/load/age_load.c; \
	fi
	rm -f $(AGE_DIR)/src/backend/utils/load/age_load.c.bak
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS \
		&& export PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config \
		&& $(MAKE) -C $(AGE_DIR) BISON=$(AGE_BISON) BISONFLAGS='$(AGE_BISONFLAGS)' \
		&& $(MAKE) -C $(AGE_DIR) install BISON=$(AGE_BISON) BISONFLAGS='$(AGE_BISONFLAGS)'
else
$(INSTALL_PREFIX)/lib/$(AGE_LIB): $(AGE_DIR)/Makefile $(PG_BIN)
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS \
		&& export PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config \
		&& $(MAKE) -C $(AGE_DIR) BISON=$(AGE_BISON) BISONFLAGS='$(AGE_BISONFLAGS)' \
		&& $(MAKE) -C $(AGE_DIR) install BISON=$(AGE_BISON) BISONFLAGS='$(AGE_BISONFLAGS)'
endif

.PHONY: age
age: postgres $(INSTALL_PREFIX)/lib/$(AGE_LIB)
	@test -f "$(INSTALL_PREFIX)/lib/$(AGE_LIB)" || { echo "AGE install failed: no $(AGE_LIB) in $(INSTALL_PREFIX)/lib" >&2; exit 1; }
	@echo "AGE installed: lib/$(AGE_LIB)"

### PGXS extensions (tier A of the Lindela set: standalone C/SQL
### extensions with no external library deps, PGXS pattern as pgvector)
# define(name, repo, ref, control-file-stamp)
define pgxs_ext
$(1)_DIR := $(1)-src
$(1)_REPO := $(2)
$(1)_REF := $(3)
$$($(1)_DIR)/Makefile:
	git clone --depth 1 --branch '$$($(1)_REF)' https://github.com/$$($(1)_REPO).git $$($(1)_DIR)
$(INSTALL_PREFIX)/share/extension/$(4).control: $$($(1)_DIR)/Makefile $(PG_BIN)
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS \
		&& export PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config \
		&& $$(MAKE) -C $$($(1)_DIR) PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config $(5) \
		&& $$(MAKE) -C $$($(1)_DIR) install PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config $(5) \
		&& if [ "$$(uname -s)" = Darwin ]; then \
			for dylib in $(INSTALL_PREFIX)/lib/*.dylib; do \
				for dep in $$(otool -L "$$dylib" | awk 'NR>1 {print $$1}' | grep libpq || true); do \
					install_name_tool -change "$$dep" "@rpath/$$(basename $$dep)" "$$dylib"; \
				done; \
				install_name_tool -add_rpath @loader_path "$$dylib" 2>/dev/null || true; \
			done; \
		fi
endef
$(eval $(call pgxs_ext,pg_cron,citusdata/pg_cron,v1.6.8,pg_cron))
$(eval $(call pgxs_ext,hypopg,hypopg/hypopg,1.4.6,hypopg))
$(eval $(call pgxs_ext,pg_qualstats,powa-team/pg_qualstats,2.1.4,pg_qualstats))
$(eval $(call pgxs_ext,pg_stat_kcache,powa-team/pg_stat_kcache,REL2_3_2,pg_stat_kcache))
# rum: USE_PGXS=1 (its plain Makefile assumes an in-tree contrib build) plus
# WIN32RES= — rum puts $(WIN32RES) in OBJS, but PGXS provides no win32ver.rc
# rule, so the Windows PGXS build dies on a missing win32ver.rc. Empty is
# harmless on other platforms.
$(eval $(call pgxs_ext,rum,postgrespro/rum,1.3.15,rum,USE_PGXS=1 WIN32RES=))
$(eval $(call pgxs_ext,semver,theory/pg-semver,v0.43.0,semver))
$(eval $(call pgxs_ext,pgtap,theory/pgtap,v1.3.4,pgtap))
$(eval $(call pgxs_ext,pg_partman,pgpartman/pg_partman,v5.5.1,pg_partman))
# pg_uuidv7: UUIDv7 generator (timestamp-ordered UUIDs) as a PGXS extension.
# Small enough that it needs no special handling beyond the shared recipe.
$(eval $(call pgxs_ext,pg_uuidv7,fboulnois/pg_uuidv7,v1.8.0,pg_uuidv7))

# ip4r: PG18 compat patch -- PostgreSQL 18 dropped the TRUE/FALSE macros
# from c.h and ip4r (incl. master) still uses them. Downstream sed is
# applied at build time; drop once upstream ships a PG18 release.
ip4r_DIR := ip4r-src
ip4r-src/Makefile:
	git clone --depth 1 --branch '2.0.2' https://github.com/petere/ip4r.git ip4r-src
$(INSTALL_PREFIX)/share/extension/ip4r.control: ip4r-src/Makefile $(PG_BIN)
	sed -i.bak -e 's/FALSE/false/g' -e 's/TRUE/true/g' ip4r-src/*.c ip4r-src/*.h
	# MinGW's headers have no ffs(); GCC's __builtin_ffs is the same function.
	# Every header that uses it (ip4r_funcs.h, ip6r_funcs.h, ...) is patched.
	if [ -n "$(IS_MSYS)" ]; then \
		for h in ip4r-src/*.h ip4r-src/*.c; do \
			sed -i.bak 's/\([^_A-Za-z0-9]\)ffs(/\1__builtin_ffs(/g' "$$h"; \
		done; \
	fi
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS \
		&& export PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config \
		&& $(MAKE) -C ip4r-src PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config \
		&& $(MAKE) -C ip4r-src install PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config

.PHONY: pgxs-exts
pgxs-exts: $(INSTALL_PREFIX)/share/extension/pg_cron.control \
	$(INSTALL_PREFIX)/share/extension/hypopg.control \
	$(INSTALL_PREFIX)/share/extension/pg_qualstats.control \
	$(INSTALL_PREFIX)/share/extension/pg_stat_kcache.control \
	$(INSTALL_PREFIX)/share/extension/rum.control \
	$(INSTALL_PREFIX)/share/extension/ip4r.control \
	$(INSTALL_PREFIX)/share/extension/semver.control \
	$(INSTALL_PREFIX)/share/extension/pgtap.control \
	$(INSTALL_PREFIX)/share/extension/pg_partman.control

### geo stack: SQLite3, GEOS, PROJ (build-time dependencies of PostGIS)
# PostGIS links GEOS (geometry) and PROJ (coordinate systems); PROJ links
# SQLite3 to read the proj.db it generates at build time. All three live in
# $(DEPS_PREFIX), a build-only prefix: the postgis recipe copies the runtime
# libraries and share/proj/proj.db into the shipped tree, so headers, grids
# (775 MB) and CMake files never reach the wheel. Every CMake dep below
# passes -DCMAKE_INSTALL_LIBDIR=lib: on 64-bit manylinux CMake otherwise
# installs to lib64/, and the recipes (and PostGIS's --with-projdir) look in
# lib/.
DEPS_PREFIX := $(PWD_NATIVE)/deps

# macOS: an absolute install name such as
# /Users/someone/build/src/embedded_postgres/pginstall/lib/libpq.5.dylib is
# worthless once the wheel is unpacked into site-packages, which is why the
# extensions below rewrite it to @rpath/<name>. The PG binaries get the same
# treatment (they find lib/ through @loader_path/../lib); absolute rpaths are
# dropped as well, since they point at build directories that do not exist on
# the user's machine. Re-signing keeps the ad-hoc signature that arm64
# requires valid after install_name_tool edits.
define macos_relink
	if [ "$$(uname -s)" = Darwin ]; then \
		for macho in $(INSTALL_PREFIX)/lib/*.dylib $(INSTALL_PREFIX)/lib/*.so $(INSTALL_PREFIX)/bin/*; do \
			[ -f "$$macho" ] || continue; \
			case "$$macho" in *.dylib|*.so) ;; *.exe) continue ;; esac; \
			otool -L "$$macho" 2>/dev/null | awk 'NR>1 {print $$1}' | while read -r dep; do \
				case "$$dep" in \
					$(INSTALL_PREFIX)*|$(DEPS_PREFIX)*) \
						install_name_tool -change "$$dep" "@rpath/$$(basename "$$dep")" "$$macho" ;; \
				esac; \
			done; \
			otool -l "$$macho" 2>/dev/null \
				| awk '/LC_RPATH/ {getline; getline; print $$2}' \
				| while read -r rpath; do \
					case "$$rpath" in /*) install_name_tool -delete_rpath "$$rpath" "$$macho" 2>/dev/null || true ;; esac; \
				done; \
			case "$$macho" in \
				*.dylib|*.so) install_name_tool -id "@rpath/$$(basename "$$macho")" "$$macho" 2>/dev/null || true; \
					install_name_tool -add_rpath @loader_path "$$macho" 2>/dev/null || true ;; \
				*) install_name_tool -add_rpath @loader_path/../lib "$$macho" 2>/dev/null || true ;; \
			esac; \
			codesign --force --sign - "$$macho" 2>/dev/null || true; \
		done; \
	fi
endef

# GEOS/PROJ are in $(DEPS_PREFIX) at build time; at run time postgis-3 names
# libgeos_c and libproj in its load commands, and libgeos_c names libgeos, so
# exactly those three libraries are copied -- under the sonames the loader
# asks for. Copying all of deps/lib would also ship the unversioned -l
# aliases, and on macOS the CMake symlinks resolve into three identical
# copies of libproj (15 MB). Windows is different: its loader searches the
# directory of the executable, not that of the plugin, so the DLLs go next to
# postgres.exe.
ifeq ($(shell uname -s),Darwin)
GEO_LIBS := libgeos_c.1.dylib libgeos.3.14.1.dylib libproj.25.dylib
else
GEO_LIBS := libgeos_c.so.1 libgeos.so.3.14.1 libproj.so.25
endif

define ship_geo_libs
	if [ -n "$(IS_MSYS)" ]; then \
		cp -f $(DEPS_PREFIX)/bin/*.dll '$(INSTALL_PREFIX)/bin/'; \
	else \
		rm -f $(INSTALL_PREFIX)/lib/libgeos* $(INSTALL_PREFIX)/lib/libproj*; \
		for lib in $(GEO_LIBS); do \
			cp -fL $(DEPS_PREFIX)/lib/$$lib '$(INSTALL_PREFIX)/lib/' || exit 1; \
		done; \
	fi; \
	mkdir -p '$(INSTALL_PREFIX)/share/proj'; \
	cp -f $(DEPS_PREFIX)/share/proj/proj.db '$(INSTALL_PREFIX)/share/proj/proj.db'
endef

# SQLite3: the library PROJ links against and the sqlite3 CLI PROJ runs to
# assemble proj.db. Built from the amalgamation on every platform: the
# manylinux image has no sqlite3 CLI, macOS ships one without headers outside
# the Xcode SDK, and Windows has none at all. Linked statically, so libproj
# gains no runtime dependency.
SQLITE_VERSION := 3500200
SQLITE_URL := https://sqlite.org/2025/sqlite-amalgamation-$(SQLITE_VERSION).zip
SQLITE_DIR := sqlite-amalgamation-$(SQLITE_VERSION)
SQLITE_CC := $(shell command -v cc 2>/dev/null || command -v gcc)
# -lm: shell.c calls ceil/floor; glibc only gained them in libc with 2.34, and
# manylinux_2_28 still has the older split. -ldl/-lpthread are Linux-only:
# MinGW has no libdl (and needs no -lpthread), macOS folds all three into
# libSystem.
SQLITE_SHELL_LIBS := $(if $(filter Linux,$(shell uname -s)),-ldl -lpthread)
SQLITE_SHELL_LIBS += $(if $(filter Darwin,$(shell uname -s)),,-lm)

$(SQLITE_DIR).zip:
	curl -L -o $@ $(SQLITE_URL)

# Python extracts the zip: it is present everywhere we build (cibuildwheel
# runs it, the manylinux image ships it), while unzip is absent from Git Bash
# on the Windows runners.
PYTHON := $(shell command -v python3 2>/dev/null || command -v python 2>/dev/null)

$(SQLITE_DIR)/sqlite3.c: $(SQLITE_DIR).zip
	$(PYTHON) -m zipfile -e $(SQLITE_DIR).zip .

$(DEPS_PREFIX)/.sqlite3: $(SQLITE_DIR)/sqlite3.c
	mkdir -p $(DEPS_PREFIX)/include $(DEPS_PREFIX)/lib $(DEPS_PREFIX)/bin
	cp $(SQLITE_DIR)/sqlite3.h $(SQLITE_DIR)/sqlite3ext.h $(DEPS_PREFIX)/include/
	$(SQLITE_CC) -O2 -fPIC -DSQLITE_THREADSAFE=1 -I$(SQLITE_DIR) \
		-c $(SQLITE_DIR)/sqlite3.c -o $(SQLITE_DIR)/sqlite3.o
	$(AR) rcs $(DEPS_PREFIX)/lib/libsqlite3.a $(SQLITE_DIR)/sqlite3.o
	$(SQLITE_CC) -O2 -DSQLITE_THREADSAFE=1 -I$(SQLITE_DIR) \
		-o $(DEPS_PREFIX)/bin/sqlite3 $(SQLITE_DIR)/shell.c \
		$(DEPS_PREFIX)/lib/libsqlite3.a $(SQLITE_SHELL_LIBS)
	touch $@

# libxml2: PostGIS insists on it (GML/XML functions) and hard-fails the
# configure check when neither xml2-config nor pkg-config is found, which is
# exactly the situation on a MinGW prompt and in the manylinux image. Built
# here as a *static* library: nothing to ship, nothing to find at run time,
# and the link is the same on all three platforms. Without iconv/zlib/lzma it
# keeps only its own UTF-8 code, and with modules off it never dlopen()s
# anything.
LIBXML2_VERSION := 2.15.4
LIBXML2_URL := https://download.gnome.org/sources/libxml2/2.15/libxml2-$(LIBXML2_VERSION).tar.xz
LIBXML2_SRC := libxml2-$(LIBXML2_VERSION)

$(LIBXML2_SRC).tar.xz:
	curl -L -o $@ $(LIBXML2_URL)

$(LIBXML2_SRC)/CMakeLists.txt: $(LIBXML2_SRC).tar.xz
	test -f $@ || tar xJf $(LIBXML2_SRC).tar.xz
	touch $@

$(DEPS_PREFIX)/.libxml2: $(LIBXML2_SRC)/CMakeLists.txt
	cmake -S $(LIBXML2_SRC) -B $(LIBXML2_SRC)/build $(CMAKE_GENERATOR) \
		-DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=$(DEPS_PREFIX) -DCMAKE_INSTALL_LIBDIR=lib \
		-DBUILD_SHARED_LIBS=OFF -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
		-DLIBXML2_WITH_TESTS=OFF -DLIBXML2_WITH_PROGRAMS=OFF \
		-DLIBXML2_WITH_PYTHON=OFF -DLIBXML2_WITH_DOCS=OFF \
		-DLIBXML2_WITH_ICONV=OFF -DLIBXML2_WITH_ZLIB=OFF \
		-DLIBXML2_WITH_LZMA=OFF -DLIBXML2_WITH_HTTP=OFF -DLIBXML2_WITH_MODULES=OFF
	cmake --build $(LIBXML2_SRC)/build --parallel $(JOBS)
	cmake --install $(LIBXML2_SRC)/build
	touch $@

# json-c: PostGIS's GeoJSON support (ST_AsGeoJSON, ST_GeomFromGeoJSON,
# ST_GeomFromGeoJSON) is compiled only when json-c is present, and with
# --without-json those functions fail at run time. Static for the same reason
# as libxml2. PostGIS looks it up through pkg-config or the JSONC_CFLAGS/
# JSONC_LIBS overrides (see the postgis recipe).
JSONC_VERSION := 0.19
JSONC_TAG := json-c-$(JSONC_VERSION)-20260627
JSONC_URL := https://github.com/json-c/json-c/archive/refs/tags/$(JSONC_TAG).tar.gz
JSONC_TARBALL := json-c-$(JSONC_VERSION).tar.gz
JSONC_DIR := json-c-$(JSONC_VERSION)

$(JSONC_TARBALL):
	curl -L -o $@ $(JSONC_URL)

$(JSONC_DIR)/CMakeLists.txt: $(JSONC_TARBALL)
	rm -rf $(JSONC_DIR)
	mkdir -p $(JSONC_DIR)
	# The tarball has symlinks under tests/ (a file pointing at another).
	# Windows without symlink rights cannot create them and tar exits
	# nonzero even though every regular file was extracted; json-c's tests
	# are not built here, so tolerate that -- but not a missing build file.
	tar xzf $(JSONC_TARBALL) -C $(JSONC_DIR) --strip-components=1 || true
	test -f $(JSONC_DIR)/CMakeLists.txt
	touch $(JSONC_DIR)/CMakeLists.txt

$(DEPS_PREFIX)/.jsonc: $(JSONC_DIR)/CMakeLists.txt
	cmake -S $(JSONC_DIR) -B $(JSONC_DIR)/build $(CMAKE_GENERATOR) \
		-DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=$(DEPS_PREFIX) -DCMAKE_INSTALL_LIBDIR=lib \
		-DBUILD_SHARED_LIBS=OFF -DBUILD_STATIC_LIBS=ON \
		-DCMAKE_POSITION_INDEPENDENT_CODE=ON \
		-DBUILD_APPS=OFF -DBUILD_TESTING=OFF -DDISABLE_WERROR=ON
	cmake --build $(JSONC_DIR)/build --parallel $(JOBS)
	cmake --install $(JSONC_DIR)/build
	rm -f $(DEPS_PREFIX)/lib/libjson-c.so*
	# PostGIS's --with-jsondir expects the pre-0.12 layout (include/json/json.h,
	# -ljson) and, unlike the pkg-config path, needs no pkg-config binary --
	# which Git Bash does not have. Provide that layout next to json-c's own.
	rm -rf $(DEPS_PREFIX)/include/json
	cp -R $(DEPS_PREFIX)/include/json-c $(DEPS_PREFIX)/include/json
	cp -f $(DEPS_PREFIX)/lib/libjson-c.a $(DEPS_PREFIX)/lib/libjson.a
	touch $@

GEOS_VERSION := 3.14.1
GEOS_URL := https://download.osgeo.org/geos/geos-$(GEOS_VERSION).tar.bz2
GEOS_SRC := geos-$(GEOS_VERSION)

$(GEOS_SRC).tar.bz2:
	curl -L -o $@ $(GEOS_URL)

$(GEOS_SRC)/CMakeLists.txt: $(GEOS_SRC).tar.bz2
	test -f $@ || tar xjf $(GEOS_SRC).tar.bz2
	touch $@

$(DEPS_PREFIX)/.geos: $(GEOS_SRC)/CMakeLists.txt
	cmake -S $(GEOS_SRC) -B $(GEOS_SRC)/build $(CMAKE_GENERATOR) \
		-DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=$(DEPS_PREFIX) -DCMAKE_INSTALL_LIBDIR=lib \
		-DBUILD_TESTING=OFF -DBUILD_BENCHMARKS=OFF
	cmake --build $(GEOS_SRC)/build --parallel $(JOBS)
	cmake --install $(GEOS_SRC)/build
	touch $@

# No TIFF (no grid-shift files are shipped, so nothing to read), no CURL (no
# network lookups from a user's server) and no command-line apps (PostGIS and
# the server only need the library; projsync would insist on Curl anyway).
# PROJ 9.6 is CMake-only.
PROJ_VERSION := 9.6.0
PROJ_URL := https://download.osgeo.org/proj/proj-$(PROJ_VERSION).tar.gz
PROJ_SRC := proj-$(PROJ_VERSION)

$(PROJ_SRC).tar.gz:
	curl -L -o $@ $(PROJ_URL)

$(PROJ_SRC)/CMakeLists.txt: $(PROJ_SRC).tar.gz
	test -f $@ || tar xzf $(PROJ_SRC).tar.gz
	touch $@

$(DEPS_PREFIX)/.proj: $(PROJ_SRC)/CMakeLists.txt $(DEPS_PREFIX)/.sqlite3
	cmake -S $(PROJ_SRC) -B $(PROJ_SRC)/build $(CMAKE_GENERATOR) \
		-DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=$(DEPS_PREFIX) -DCMAKE_INSTALL_LIBDIR=lib \
		-DBUILD_TESTING=OFF -DENABLE_TIFF=OFF -DENABLE_CURL=OFF -DBUILD_APPS=OFF \
		-DBUILD_PROJSYNC=OFF -DNLOHMANN_JSON_ORIGIN=internal \
		-DEXE_SQLITE3=$(DEPS_PREFIX)/bin/sqlite3 \
		-DSQLite3_INCLUDE_DIR=$(DEPS_PREFIX)/include \
		-DSQLite3_LIBRARY=$(DEPS_PREFIX)/lib/libsqlite3.a
	cmake --build $(PROJ_SRC)/build --parallel $(JOBS)
	cmake --install $(PROJ_SRC)/build
	touch $@

.PHONY: deps
deps: $(DEPS_PREFIX)/.sqlite3 $(DEPS_PREFIX)/.libxml2 $(DEPS_PREFIX)/.jsonc $(DEPS_PREFIX)/.geos $(DEPS_PREFIX)/.proj

### PostGIS (vector core: geometry/geography types and ~1000 functions)
# Raster needs GDAL (tens of megabytes on top), topology is a separate
# extension almost nobody uses, SFCGAL needs CGAL, the address standardizer
# and tiger geocoder are US-census curiosities; all stay out. json-c is in
# (GeoJSON), protobuf-c is out (nothing here speaks MVT).
POSTGIS_VERSION := 3.6.4
POSTGIS_URL := https://download.osgeo.org/postgis/source/postgis-$(POSTGIS_VERSION).tar.gz
POSTGIS_SRC := postgis-$(POSTGIS_VERSION)

$(POSTGIS_SRC).tar.gz:
	curl -L -o $@ $(POSTGIS_URL)

$(POSTGIS_SRC)/configure: $(POSTGIS_SRC).tar.gz
	test -f $@ || tar xzf $(POSTGIS_SRC).tar.gz
	touch $@

# PostGIS's configure link-tests against the deps prefix; the test binary
# needs a runpath to find libgeos.so (libgeos_c's dependency) at link time.
# MinGW has no rpath concept, and macos_relink drops absolute rpaths again.
POSTGIS_RPATH := $(if $(IS_MSYS),,-Wl$(comma)-rpath$(comma)$(DEPS_PREFIX)/lib)
# Windows: MinGW has no netinet/in.h; PostgreSQL provides shims for the
# server-side POSIX headers under include/server/port/win32 and adds that
# directory when building its own code (AGE does too), but PostGIS does not.
# xml2-config prints a POSIX-style -I/d/a/... path that MinGW gcc cannot
# resolve, so the native libxml2 include directory is passed explicitly.
POSTGIS_CPPFLAGS := $(if $(IS_MSYS),-I$(INSTALL_PREFIX)/include/server/port/win32 -I$(DEPS_PREFIX)/include/libxml2)

# PostGIS installs its extension where pg_config points, but the shapefile CLI
# tools (pgsql2shp/shp2pgsql) and the man pages go to `prefix`, which defaults
# to /usr/local -- not writable, and not where we want them. Point it at the
# tree under construction. --mandir is only there to keep the install inside
# that prefix: PostGIS installs its man pages unconditionally, and without it
# `make install` tries /usr/local/share/man and fails. Nothing in the wheel
# needs them, so the recipe deletes the directory again.
$(POSTGIS_SRC)/config.status: $(POSTGIS_SRC)/configure $(DEPS_PREFIX)/.geos $(DEPS_PREFIX)/.proj $(DEPS_PREFIX)/.libxml2 $(DEPS_PREFIX)/.jsonc
	# SHELL: on Git Bash the inherited SHELL is "C:/Program Files/Git/usr/bin/sh.exe"
	# (native make takes SHELL from the environment, so even $(SHELL) is that
	# value), and libtool installs invoke it unquoted -- the space splits the
	# command ("C:/Program: No such file or directory"). /bin/bash exists on
	# every platform we build on and has no spaces.
	cd $(POSTGIS_SRC) && SHELL=/bin/bash CPPFLAGS="$(POSTGIS_CPPFLAGS)" LDFLAGS="-L$(DEPS_PREFIX)/lib $(POSTGIS_RPATH)" ./configure \
		--prefix=$(INSTALL_PREFIX) \
		--with-pgconfig=$(INSTALL_PREFIX)/bin/pg_config \
		--with-geosconfig=$(DEPS_PREFIX)/bin/geos-config \
		--with-projdir=$(DEPS_PREFIX) \
		--with-xml2config=$(DEPS_PREFIX)/bin/xml2-config \
		--with-jsondir=$(DEPS_PREFIX) \
		--mandir=$(INSTALL_PREFIX)/share/man \
		--without-raster --without-topology --without-protobuf \
		--without-sfcgal --without-address-standardizer --without-tiger \
		--disable-nls \
	|| { echo "=== postgis config.log (tail) ==="; tail -100 config.log; exit 1; }

# Serial build (no -j): PostGIS's utils/ target spawns the raster, topology
# and sfcgal sub-makes in parallel, and they race on shared .tmp files
# ("grep: rtpostgis.sql.tmp: No such file or directory") even with raster,
# topology and sfcgal disabled.
# SHELL=/bin/bash: on Git Bash the inherited SHELL is
# "C:/Program Files/Git/usr/bin/sh.exe", native make prefers it over the
# makefile value, and libtool's install commands use it unquoted -- the space
# splits the command ("C:/Program: No such file or directory").
$(INSTALL_PREFIX)/share/extension/postgis.control: $(POSTGIS_SRC)/config.status
	# Configure recorded Git Bash's SHELL (a path with a space) in every
	# generated Makefile and libtool script, and recipes use it unquoted.
	if [ -n "$(IS_MSYS)" ]; then \
		find $(POSTGIS_SRC) -name Makefile -exec sed -i.bak -e 's|^SHELL = .*|SHELL = /bin/bash|' -e 's|$$(SHELL)|/bin/bash|g' {} +; \
		find $(POSTGIS_SRC) -name libtool -exec sed -i.bak 's|^SHELL=.*|SHELL="/bin/bash"|' {} +; \
	fi
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS && SHELL=/bin/bash $(MAKE) -C $(POSTGIS_SRC)
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS && SHELL=/bin/bash $(MAKE) -C $(POSTGIS_SRC) install
	rm -rf $(INSTALL_PREFIX)/share/man
	# Without SFCGAL the sfcgal module still compiles and installs a stub, but
	# no postgis_sfcgal.control is written, so it can never be created by
	# CREATE EXTENSION: drop the dead library and SQL.
	rm -f $(INSTALL_PREFIX)/lib/postgis_sfcgal-3.* \
		$(INSTALL_PREFIX)/share/contrib/postgis-3.6/sfcgal*.sql
	# CREATE EXTENSION is the only installation path a wheel offers, so the
	# manual-install scripts in share/contrib (postgis.sql, the 7 MB
	# spatial_ref_sys.sql, uninstall_*.sql) and `CREATE EXTENSION postgis FROM
	# unpackaged` have no caller and together are 8 MB of the wheel. The
	# upgrade scripts stay, so ALTER EXTENSION postgis UPDATE still works.
	rm -rf $(INSTALL_PREFIX)/share/contrib
	rm -f $(INSTALL_PREFIX)/share/extension/postgis--unpackaged--*.sql
	$(call ship_geo_libs)
	$(call macos_relink)

.PHONY: postgis
postgis: $(INSTALL_PREFIX)/share/extension/postgis.control

### pgRouting (graph algorithms on top of PostGIS)
# pgRouting needs Boost headers (graph, geometry) but no compiled Boost
# library. A system Boost is not portable -- the Windows runner has none and
# the Linux image has a different version -- so one fixed release is unpacked
# next to the sources and passed in explicitly.
PGR_VERSION := 3.8.0
PGR_URL := https://github.com/pgRouting/pgrouting/archive/refs/tags/v$(PGR_VERSION).tar.gz
PGR_TARBALL := pgrouting-$(PGR_VERSION).tar.gz
PGR_DIR := pgrouting-src
PGR_BUILD := $(PGR_DIR)/build

BOOST_VERSION := 1.88.0
BOOST_URL := https://github.com/boostorg/boost/releases/download/boost-$(BOOST_VERSION)/boost-$(BOOST_VERSION)-cmake.tar.xz
BOOST_TARBALL := boost-$(BOOST_VERSION)-cmake.tar.xz
BOOST_DIR := boost-$(BOOST_VERSION)

$(PGR_TARBALL):
	curl -L -o $@ $(PGR_URL)

$(PGR_DIR)/CMakeLists.txt: $(PGR_TARBALL)
	mkdir -p $(PGR_DIR)
	test -f $(PGR_DIR)/CMakeLists.txt || tar xzf $(PGR_TARBALL) -C $(PGR_DIR) --strip-components=1
	touch $(PGR_DIR)/CMakeLists.txt

$(BOOST_TARBALL):
	curl -L -o $@ $(BOOST_URL)

# The release tarball is the *modular* superproject: headers live under
# libs/<library>/include/boost, and only `b2 headers` (which needs a working
# b2 build, awkward on Git Bash) assembles the flat boost/ tree FindBoost
# expects. Copying the per-library include trees together is the same thing
# without the bootstrap step. find (not a libs/*/ glob) because some
# libraries nest: libs/numeric/conversion/include/boost holds the
# boost/numeric/conversion headers pgRouting's geometry headers include.
$(BOOST_DIR)/.headers: $(BOOST_TARBALL)
	test -d $(BOOST_DIR)/libs || tar xJf $(BOOST_TARBALL)
	mkdir -p $(BOOST_DIR)/boost
	find $(BOOST_DIR)/libs -type d -path '*/include/boost' | while read -r d; do \
		cp -R "$$d/." "$(BOOST_DIR)/boost/"; \
	done
	touch $@

$(INSTALL_PREFIX)/share/extension/pgrouting.control: $(PGR_DIR)/CMakeLists.txt $(BOOST_DIR)/.headers $(INSTALL_PREFIX)/share/extension/postgis.control
	cmake -S $(PGR_DIR) -B $(PGR_BUILD) $(CMAKE_GENERATOR) \
		-DCMAKE_BUILD_TYPE=Release \
		-DPOSTGRESQL_BIN=$(INSTALL_PREFIX)/bin \
		-DBOOST_ROOT=$(PWD_NATIVE)/$(BOOST_DIR) \
		-DBoost_INCLUDE_DIR=$(PWD_NATIVE)/$(BOOST_DIR) \
		-DWITH_DOC=OFF
	cmake --build $(PGR_BUILD) --parallel $(JOBS)
	cmake --install $(PGR_BUILD)
	# pgRouting builds libpgrouting as a CMake MODULE library, and CMake gives
	# those the .so suffix on macOS while PostgreSQL looks for libpgrouting-3.8
	# + DLSUFFIX (.dylib). Rename on Darwin only — on Linux the .so name is
	# exactly what PostgreSQL looks for.
	if [ "$$(uname -s)" = Darwin ] && [ -f $(INSTALL_PREFIX)/lib/libpgrouting-3.8.so ] && [ ! -e $(INSTALL_PREFIX)/lib/libpgrouting-3.8.dylib ]; then \
		mv $(INSTALL_PREFIX)/lib/libpgrouting-3.8.so $(INSTALL_PREFIX)/lib/libpgrouting-3.8.dylib; \
	fi
	$(call macos_relink)

.PHONY: pgrouting
pgrouting: $(INSTALL_PREFIX)/share/extension/pgrouting.control

### h3 (H3 hexagonal indexing)
H3_VERSION := 4.5.0
H3_URL := https://github.com/postgis/h3-pg/archive/refs/tags/v$(H3_VERSION).tar.gz
H3_TARBALL := h3-pg-$(H3_VERSION).tar.gz
H3_DIR := h3-pg-src
H3_BUILD := $(H3_DIR)/build

$(H3_TARBALL):
	curl -L -o $@ $(H3_URL)

$(H3_DIR)/CMakeLists.txt: $(H3_TARBALL)
	mkdir -p $(H3_DIR)
	test -f $(H3_DIR)/CMakeLists.txt || tar xzf $(H3_TARBALL) -C $(H3_DIR) --strip-components=1
	touch $(H3_DIR)/CMakeLists.txt

# CMake finds PostgreSQL through pg_config; the H3 core library is linked in
# statically, so h3.so carries no extra runtime dependency.
$(INSTALL_PREFIX)/share/extension/h3.control: $(H3_DIR)/CMakeLists.txt $(PG_BIN)
	cmake -S $(H3_DIR) -B $(H3_BUILD) $(CMAKE_GENERATOR) \
		-DCMAKE_BUILD_TYPE=Release \
		-DPostgreSQL_CONFIG=$(INSTALL_PREFIX)/bin/pg_config
	cmake --build $(H3_BUILD) --parallel $(JOBS)
	cmake --install $(H3_BUILD) --component h3-pg
	# h3_postgis declares REQUIRES 'h3, postgis, postgis_raster', and raster is
	# not built: shipping it would only produce an extension that CREATE
	# EXTENSION rejects, so drop it instead.
	rm -f $(INSTALL_PREFIX)/share/extension/h3_postgis* \
		$(INSTALL_PREFIX)/lib/h3_postgis.so $(INSTALL_PREFIX)/lib/h3_postgis.dylib \
		$(INSTALL_PREFIX)/lib/h3_postgis.dll
	$(call macos_relink)

.PHONY: h3
h3: $(INSTALL_PREFIX)/share/extension/h3.control

.PHONY: pg_uuidv7
pg_uuidv7: $(INSTALL_PREFIX)/share/extension/pg_uuidv7.control

### other
.PHONY: clean clean-all
clean:
	rm -rf $(INSTALL_PREFIX)
	rm -rf $(POSTGRES_SRC)
	rm -rf $(POSTGRES_BLD)
	rm -rf $(PGVECTOR_DIR)
	rm -rf $(DEPS_PREFIX)
	rm -rf $(SQLITE_DIR) $(GEOS_SRC) $(PROJ_SRC) $(POSTGIS_SRC)
	rm -rf $(H3_DIR) $(PGR_DIR) $(BOOST_DIR)

clean-all: clean
	rm -rf *.tar.gz *.tar.bz2 *.tar.xz *.zip