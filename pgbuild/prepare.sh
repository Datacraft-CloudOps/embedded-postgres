#!/usr/bin/env bash
# Make sure the build prerequisites exist on this machine.
#
# Since PostgreSQL 17 the release tarballs no longer carry pre-generated
# parser/scanner sources, so Bison (>= 2.3) and Flex are required on every
# platform, next to Perl and a C compiler. The geo stack adds CMake (GEOS,
# PROJ, PostGIS, pgRouting, h3 are CMake projects) and a C++ compiler (GEOS
# and PROJ are C++). (The SQLite amalgamation zip is extracted with Python,
# which every build platform already has.)
#
#   Linux   — runs inside cibuildwheel's manylinux container (AlmaLinux 8 based
#             for manylinux_2_28); bison/flex/cmake are not preinstalled
#             there, and g++ arrives under the name gcc-c++ on dnf systems.
#   macOS   — Xcode command line tools ship bison 2.3, flex 2.6 and clang++;
#             cmake comes from the runner image.
#   Windows — handled in the workflow: winflexbison3 via Chocolatey, exported
#             to configure as BISON=win_bison FLEX=win_flex.
set -euo pipefail

REQUIRED=(bison flex perl cmake g++)

missing=()
for tool in "${REQUIRED[@]}"; do
    case "$tool" in
        bison) command -v "${BISON:-bison}" >/dev/null 2>&1 || missing+=(bison) ;;
        flex)  command -v "${FLEX:-flex}" >/dev/null 2>&1 || missing+=(flex) ;;
        # pgRouting's update-file generator needs the version module, which
        # manylinux's minimal perl does not ship; the full perl package does.
        perl)  command -v perl >/dev/null 2>&1 && perl -Mversion -e1 >/dev/null 2>&1 || missing+=(perl) ;;
        *)     command -v "$tool" >/dev/null 2>&1 || missing+=("$tool") ;;
    esac
done

if [ ${#missing[@]} -eq 0 ]; then
    echo "prepare: bison, flex, perl, cmake and g++ present"
    exit 0
fi

echo "prepare: missing ${missing[*]}"
# dnf calls the C++ compiler gcc-c++; everywhere else the tool name is the
# package name.
dnf_pkg() { case "$1" in g++) echo gcc-c++ ;; *) echo "$1" ;; esac; }

case "$(uname -s)" in
    Linux)
        if command -v dnf >/dev/null 2>&1; then
            packages=(); for tool in "${missing[@]}"; do packages+=("$(dnf_pkg "$tool")"); done
            dnf install -y "${packages[@]}"
        elif command -v yum >/dev/null 2>&1; then
            packages=(); for tool in "${missing[@]}"; do packages+=("$(dnf_pkg "$tool")"); done
            yum install -y "${packages[@]}"
        elif command -v apt-get >/dev/null 2>&1; then
            apt-get update && apt-get install -y "${missing[@]}"
        elif command -v apk >/dev/null 2>&1; then
            apk add --no-cache "${missing[@]}"
        else
            echo "prepare: no known package manager" >&2
            exit 1
        fi
        ;;
    Darwin)
        echo "prepare: expected bison/flex/perl/clang++ from the Xcode command line tools" >&2
        exit 1
        ;;
    *)
        echo "prepare: install winflexbison and set BISON/FLEX (see the workflow)" >&2
        exit 1
        ;;
esac

for tool in "${REQUIRED[@]}"; do
    command -v "$tool" >/dev/null 2>&1 || { echo "prepare: $tool still missing" >&2; exit 1; }
done
perl -Mversion -e1 >/dev/null 2>&1 || { echo "prepare: perl version module still missing" >&2; exit 1; }
bison --version | head -1
flex --version | head -1
cmake --version | head -1
