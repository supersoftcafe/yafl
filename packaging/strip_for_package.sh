#!/bin/sh
# strip_for_package.sh — remove the debug information from a binary before it
# is packaged (#229).
#
#   strip_for_package.sh BINARY
#
# yaflc is linked with -g so the copy in the build tree stays debuggable — CI
# reads core dumps against it — but the debug info describes the port's own
# generated C, and the YAFL sources it came from are in the repository anyway:
# it made the packaged binary nearly five times the size it needs to be (30.7 MB
# against 6.6 MB, #229). The staged copy is stripped before it is archived; the
# build tree's keeps its -g.
#
# The machine packaging yaflc has clang or gcc either way (build_bootstrap.py
# needs one to link the port), and one of the two ships a strip tool with it:
# binutils' strip, or LLVM's llvm-strip. Say so if neither is on PATH.
set -e
for tool in strip llvm-strip; do
    if command -v "$tool" >/dev/null 2>&1; then
        exec "$tool" "$1"
    fi
done
echo "strip_for_package: no strip tool on PATH (looked for strip, llvm-strip)" >&2
exit 1