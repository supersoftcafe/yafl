#!/bin/sh
# Install yaflc from an extracted release tarball.
#
#   ./install.sh [--prefix DIR]
#
# --prefix DIR   install under DIR (default: ~/.local)
#
# The tarball holds bin/yaflc and lib/yafl/ — the self-contained System library
# (system.yl bundles yafl.h and libyafl.a). This copies both under the prefix.
# yaflc then finds the System library under its own prefix; override with the
# YAFL_PATH environment variable. POSIX sh, no dependencies beyond a shell.

set -e

prefix="$HOME/.local"
while [ $# -gt 0 ]; do
    case "$1" in
        --prefix)   prefix="$2"; shift 2 ;;
        --prefix=*) prefix="${1#--prefix=}"; shift ;;
        -h|--help)  echo "usage: $0 [--prefix DIR]"; exit 0 ;;
        *)          echo "install: unknown argument: $1" >&2; exit 1 ;;
    esac
done

# The tarball root is wherever this script sits (bin/ and lib/ beside it).
src=$(cd "$(dirname "$0")" && pwd)
if [ ! -f "$src/bin/yaflc" ]; then
    echo "install: $src/bin/yaflc not found — run this from the extracted tarball." >&2
    exit 1
fi

mkdir -p "$prefix/bin" "$prefix/lib"
cp "$src/bin/yaflc" "$prefix/bin/yaflc"
rm -rf "$prefix/lib/yafl"
cp -R "$src/lib/yafl" "$prefix/lib/"

echo "installed yaflc to $prefix/bin/yaflc"

# yaflc turns the C it emits into a program with a C compiler: clang is
# preferred, gcc compiles the same C. Warn now if neither is on PATH, so the
# failure surfaces at install rather than at the first compile.
if ! command -v clang >/dev/null 2>&1 && ! command -v gcc >/dev/null 2>&1; then
    echo "warning: no C compiler on PATH (looked for clang, then gcc)." >&2
    echo "         install one before compiling YAFL programs." >&2
fi

case ":$PATH:" in
    *":$prefix/bin:"*) ;;
    *) echo "note: add $prefix/bin to your PATH to run yaflc." ;;
esac