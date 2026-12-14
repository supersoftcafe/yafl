#!/bin/sh
# yafl — the self-installing compiler.
#
# This file is a shell script with a gzipped tarball embedded after it, past
# the marker line at the end: running it unpacks that archive and installs
# what it holds.
#
#   ./yafl-linux-<arch>.sh [--prefix DIR]
#
# --prefix DIR   install under DIR (default: ~/.local)
#
# Under the prefix it lays down bin/yaflc and lib/yafl/ — the self-contained
# System library (system.yl bundles yafl.h and libyafl.a). yaflc then finds
# the library under its own prefix; override with the YAFL_PATH environment
# variable. POSIX sh, and the only tools it needs are sh, tail, tar and gzip.
# Compiling programs afterwards needs clang or gcc on PATH: yaflc finds it at
# runtime, clang preferred, gcc the fallback.

set -e

MARKER='#__YAFL_INSTALLER_PAYLOAD__'

PREFIX=""
while [ $# -gt 0 ]; do
    case "$1" in
        --prefix)
            if [ $# -lt 2 ] || [ -z "$2" ]; then
                echo "installer: --prefix needs a directory" >&2
                exit 1
            fi
            PREFIX="$2"
            shift 2 ;;
        --prefix=*)
            PREFIX="${1#--prefix=}"
            if [ -z "$PREFIX" ]; then
                echo "installer: --prefix needs a directory" >&2
                exit 1
            fi
            shift ;;
        -h|--help)
            echo "usage: $0 [--prefix DIR]"
            exit 0 ;;
        *)
            echo "installer: unknown argument: $1" >&2
            echo "usage: $0 [--prefix DIR]" >&2
            exit 1 ;;
    esac
done
if [ -z "$PREFIX" ]; then
    if [ -z "$HOME" ]; then
        echo "installer: \$HOME is not set; give --prefix DIR" >&2
        exit 1
    fi
    PREFIX="$HOME/.local"
fi

# The archive is embedded in this file, so $0 must be that file: running the
# script through a pipe (curl | sh) leaves nothing to unpack.
SELF="$0"
case "$SELF" in
    */*) ;;
    *) SELF=$(command -v "$SELF" 2>/dev/null) || SELF="$0" ;;
esac
if [ ! -f "$SELF" ]; then
    echo "installer: the script file cannot be read: $SELF" >&2
    exit 1
fi
marker_line=$(grep -anm 1 "^${MARKER}\$" "$SELF" | cut -d: -f1)
if [ -z "$marker_line" ]; then
    echo "installer: no embedded archive found." >&2
    echo "         Save this script to a file, then run it: sh <this file>" >&2
    exit 1
fi

WORK=$(mktemp -d 2>/dev/null) || WORK=""
if [ -z "$WORK" ]; then
    echo "installer: a temporary directory could not be created" >&2
    exit 1
fi
trap 'rm -rf "$WORK"' EXIT

if ! tail -n +"$((marker_line + 1))" "$SELF" | tar xzf - -C "$WORK"; then
    echo "installer: the embedded archive could not be unpacked;" >&2
    echo "         the file may be truncated or altered." >&2
    exit 1
fi
if [ ! -f "$WORK/bin/yaflc" ]; then
    echo "installer: the archive does not hold bin/yaflc" >&2
    exit 1
fi

mkdir -p "$PREFIX/bin" "$PREFIX/lib"
cp "$WORK/bin/yaflc" "$PREFIX/bin/yaflc"
rm -rf "$PREFIX/lib/yafl"
cp -R "$WORK/lib/yafl" "$PREFIX/lib/"
echo "installed yaflc to $PREFIX/bin/yaflc"

# yaflc turns the C it emits into a program with a C compiler: clang is
# preferred, gcc compiles the same C. Warn now if neither is on PATH, so the
# failure surfaces at install rather than at the first compile.
if ! command -v clang >/dev/null 2>&1 && ! command -v gcc >/dev/null 2>&1; then
    echo "warning: no C compiler on PATH (looked for clang, then gcc)." >&2
    echo "         install one before compiling YAFL programs." >&2
fi

case ":$PATH:" in
    *":$PREFIX/bin:"*) ;;
    *) echo "note: add $PREFIX/bin to your PATH to run yaflc." ;;
esac

exit 0
#__YAFL_INSTALLER_PAYLOAD__
