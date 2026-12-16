#!/bin/sh
# stage_vscode.sh — package the VS Code extension, with YAFL's version, as a
# .vsix for the installer and for `cmake --build vscode-yafl/build --target
# package-vsix`.
#
#   stage_vscode.sh VSCODE_SRC VERSION_FILE OUTPUT_DIR   ->  OUTPUT_DIR/yafl-<version>.vsix
#
# The extension carries YAFL's version (#228), read from VERSION_FILE
# (yafllib/version.cmake writes it): the source's package.json holds 0.0.0, a
# development copy, and the version is written into a staged copy before it is
# packaged. A .vsix is what VS Code installs itself (`code --install-extension`),
# so it names the extension's folder, records the install and replaces an older
# version. The language client's npm dependencies are installed here and travel
# inside the .vsix, so the machine it is installed on needs no Node.js. The
# packager, @vscode/vsce, is a development dependency pinned by
# package-lock.json, so the same commit always packages the same way, and is
# left out of the .vsix. The extension's build/ (a developer CMake tree) and
# its node_modules (installed again here, from the lock file) are not copied.
set -e
source="$1"
version=$(cat "$2")
output_dir="$3"
if [ -z "$version" ]; then
    echo "stage_vscode.sh: $2 holds no version" >&2
    exit 1
fi
for tool in node npm npx; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "stage_vscode.sh: $tool not found: Node.js is needed to package the extension" >&2
        exit 1
    fi
done
mkdir -p "$output_dir"
output_dir=$(cd "$output_dir" && pwd)   # absolute: the packaging below runs in the staged copy
staged="$output_dir/vscode-staged"
rm -rf "$staged"
mkdir -p "$staged"
cp -R "$source/." "$staged/"
rm -rf "$staged/build" "$staged/node_modules"
cd "$staged"
npm ci --no-fund --no-audit >/dev/null
YAFL_VERSION="$version" node -e '
    const fs = require("fs");
    const manifest = JSON.parse(fs.readFileSync("package.json", "utf8"));
    manifest.version = process.env.YAFL_VERSION;
    fs.writeFileSync("package.json", JSON.stringify(manifest, null, 4) + "\n");
'
npx --no vsce package -o "$output_dir/yafl-$version.vsix" >/dev/null
cd - >/dev/null
rm -rf "$staged"
echo "$output_dir/yafl-$version.vsix"
