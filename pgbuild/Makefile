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

.PHONY: all
all: pgvector age pgxs-exts postgres

### postgres
POSTGRES_VERSION := 18.6
POSTGRES_URL := https://ftp.postgresql.org/pub/source/v$(POSTGRES_VERSION)/postgresql-$(POSTGRES_VERSION).tar.gz
POSTGRES_SRC := postgresql-$(POSTGRES_VERSION)
POSTGRES_BLD := $(POSTGRES_SRC)

$(POSTGRES_SRC).tar.gz:
	curl -L -O $(POSTGRES_URL)

## extract
$(POSTGRES_SRC)/configure: $(POSTGRES_SRC).tar.gz
	tar xzf $(POSTGRES_SRC).tar.gz
	touch $(POSTGRES_SRC)/configure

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
$(INSTALL_PREFIX)/bin/postgres: $(POSTGRES_BLD)/config.status
	mkdir -p $(INSTALL_PREFIX)
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS && $(MAKE) -C $(POSTGRES_BLD) -j$(JOBS) install-world-bin
	@test -f '$(INSTALL_PREFIX)/share/timezone/UTC' || { echo 'timezone database missing from $(INSTALL_PREFIX)/share — zic wrote elsewhere'; exit 1; }
	# Windows (MinGW): postgres.exe imports libwinpthread-1.dll from the compiler's
	# runtime, which no user has on PATH (18.6.0–18.6.2 died with 0xC0000135,
	# STATUS_DLL_NOT_FOUND, the moment initdb ran "postgres -V" outside Git Bash).
	# Ship every MinGW runtime DLL the binaries could need next to them.
	@if [ "$$(uname -o 2>/dev/null)" = "Msys" ] || [ "$$(uname -s | cut -c1-5)" = "MINGW" ]; then 		gccdir=$$(dirname "$$(command -v gcc)"); 		for dll in libwinpthread-1.dll libgcc_s_seh-1.dll libstdc++-6.dll zlib1.dll; do 			[ -f "$$gccdir/$$dll" ] && cp -v "$$gccdir/$$dll" '$(INSTALL_PREFIX)/bin/'; 		done; true; 	fi

.PHONY: postgres
postgres: $(INSTALL_PREFIX)/bin/postgres

### pgvector
PGVECTOR_TAG := v0.8.6
PGVECTOR_URL := https://github.com/pgvector/pgvector/archive/refs/tags/$(PGVECTOR_TAG).tar.gz
PGVECTOR_DIR := pgvector-$(PGVECTOR_TAG)

$(PGVECTOR_DIR).tar.gz:
	curl -L -o $(PGVECTOR_DIR).tar.gz $(PGVECTOR_URL)

$(PGVECTOR_DIR)/Makefile: $(PGVECTOR_DIR).tar.gz
	# tar extract into pgvector-$(PGVECTOR_TAG)
	mkdir -p $(PGVECTOR_DIR)
	tar xzf $(PGVECTOR_DIR).tar.gz -C $(PGVECTOR_DIR) --strip-components=1
	touch $(PGVECTOR_DIR)/Makefile

$(INSTALL_PREFIX)/lib/vector.so: $(PGVECTOR_DIR)/Makefile $(INSTALL_PREFIX)/bin/postgres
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
$(INSTALL_PREFIX)/lib/age.dylib $(INSTALL_PREFIX)/lib/age.so $(INSTALL_PREFIX)/lib/age.dll: $(AGE_DIR)/Makefile $(INSTALL_PREFIX)/bin/postgres
	unset MAKELEVEL && unset MAKEFLAGS && unset MFLAGS \
		&& export PG_CONFIG=$(INSTALL_PREFIX)/bin/pg_config \
		&& $(MAKE) -C $(AGE_DIR) BISON=$(AGE_BISON) BISONFLAGS='$(AGE_BISONFLAGS)' \
		&& $(MAKE) -C $(AGE_DIR) install BISON=$(AGE_BISON) BISONFLAGS='$(AGE_BISONFLAGS)'

.PHONY: age
age: postgres
	@for f in lib/age.dylib lib/age.so lib/age.dll; do \
		if [ -f "$(INSTALL_PREFIX)/$$f" ]; then echo "AGE installed: $$f"; exit 0; fi; \
	done; echo "AGE install failed: no age library in $(INSTALL_PREFIX)/lib" >&2; exit 1

### PGXS extensions (tier A of the Lindela set: standalone C/SQL
### extensions with no external library deps, PGXS pattern as pgvector)
# define(name, repo, ref, control-file-stamp)
define pgxs_ext
$(1)_DIR := $(1)-src
$(1)_REPO := $(2)
$(1)_REF := $(3)
$$($(1)_DIR)/Makefile:
	git clone --depth 1 --branch '$$($(1)_REF)' https://github.com/$$($(1)_REPO).git $$($(1)_DIR)
$(INSTALL_PREFIX)/share/extension/$(4).control: $$($(1)_DIR)/Makefile $(INSTALL_PREFIX)/bin/postgres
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
$(eval $(call pgxs_ext,rum,postgrespro/rum,1.3.15,rum,USE_PGXS=1))
$(eval $(call pgxs_ext,semver,theory/pg-semver,v0.43.0,semver))
$(eval $(call pgxs_ext,pgtap,theory/pgtap,v1.3.4,pgtap))
$(eval $(call pgxs_ext,pg_partman,pgpartman/pg_partman,v5.5.1,pg_partman))

# ip4r: PG18 compat patch -- PostgreSQL 18 dropped the TRUE/FALSE macros
# from c.h and ip4r (incl. master) still uses them. Downstream sed is
# applied at build time; drop once upstream ships a PG18 release.
ip4r_DIR := ip4r-src
ip4r-src/Makefile:
	git clone --depth 1 --branch '2.0.2' https://github.com/petere/ip4r.git ip4r-src
$(INSTALL_PREFIX)/share/extension/ip4r.control: ip4r-src/Makefile $(INSTALL_PREFIX)/bin/postgres
	sed -i.bak -e 's/FALSE/false/g' -e 's/TRUE/true/g' ip4r-src/*.c ip4r-src/*.h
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

### other
.PHONY: clean clean-all
clean:
	rm -rf $(INSTALL_PREFIX)
	rm -rf $(POSTGRES_SRC)
	rm -rf $(POSTGRES_BLD)
	rm -rf $(PGVECTOR_DIR)

clean-all: clean
	rm -rf *.tar.gz