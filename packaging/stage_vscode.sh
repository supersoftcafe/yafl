#!/bin/sh
# stage_vscode.sh — stage the VS Code extension for the installer.
#
#   stage_vscode.sh VSCODE_SRC STAGE_DIR
#
# The extension's language client needs its npm dependencies at run time, so
# they are installed here, at package time, and travel inside the archive: the
# machine the installer runs on needs no Node.js. The extension's build/ (a
# developer CMake tree) is left out; everything else goes as it stands.
set -e
src="$1"
dst="$2"
if [ ! -d "$src/node_modules" ]; then
    (cd "$src" && npm ci)
fi
rm -rf "$dst"
mkdir -p "$dst"
cp -R "$src/." "$dst/"
rm -rf "$dst/build"