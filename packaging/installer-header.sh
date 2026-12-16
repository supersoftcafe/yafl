#!/bin/sh
# yafl — the self-installing compiler.
#
# This file is a shell script with a gzipped tarball embedded after it, past
# the marker line at the end: running it unpacks that archive and installs
# what it holds. Nothing is installed unless --install is passed; run without
# it the script prints the help below.
#
#   ./yafl-<version>-linux-<arch>.sh --install [--prefix DIR] [--add-path] [--with-skills]
#
# --install        install yaflc and the System library (required)
# --prefix DIR     install under DIR (default: ~/.local)
# --add-path       put <prefix>/bin on the PATH in the user's shell config
#                  (~/.bashrc, ~/.zshrc, ... — detected from $SHELL)
# --with-skills    install the YAFL skill for the agent harnesses found
#                  (Claude Code: ~/.claude, OpenCode: ~/.config/opencode,
#                  the shared ~/.agents directory)
# --with-vscode    install the YAFL VS Code extension — a language client
#                  for yaflc --lsp with a syntax grammar — with VS Code's
#                  `code` command, when it is on PATH
# --version        print the YAFL version this script installs
# -h, -?, --help   print this help
#
# Under the prefix it lays down bin/yaflc and lib/yafl/ — the self-contained
# System library (system.yl bundles yafl.h and libyafl.a). yaflc then finds
# the library under its own prefix; override with the YAFL_PATH environment
# variable. Compiling programs afterwards needs clang or gcc on PATH: yaflc
# finds it at runtime, clang preferred, gcc the fallback.

set -e

# The YAFL version this script installs, filled in by make_installer.sh.
YAFL_VERSION="@YAFL_VERSION@"

# ── the tools this script needs, first ────────────────────────────────────────
# Everything below runs on these: to find and unpack the embedded archive, and
# to install and report. A machine missing one would fail midway through an
# install, so check once, up front, and say what is missing.
missing=""
for tool in grep cut tail tar gzip mktemp cp mkdir rm basename dirname; do
    command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"
done
if [ -n "$missing" ]; then
    echo "installer: missing required tools:$missing" >&2
    echo "         these are needed to unpack the embedded archive." >&2
    exit 1
fi

# ── the help ──────────────────────────────────────────────────────────────────
usage() {
    cat <<USAGE
yafl $YAFL_VERSION — the self-installing compiler

usage: $0 --install [options]

  --install        install yaflc and the System library (required)
  --prefix DIR     install under DIR (default: ~/.local)
  --add-path       put <prefix>/bin on the PATH in the shell config
                   (~/.bashrc, ~/.zshrc, ... — detected from \$SHELL)
  --with-skills    install the YAFL skill for the agent harnesses found
                   (Claude Code: ~/.claude, OpenCode: ~/.config/opencode,
                   the shared ~/.agents directory)
  --with-vscode    install the YAFL VS Code extension — a language client
                   for yaflc --lsp with a syntax grammar — with VS Code's
                   \`code\` command, when it is on PATH
  --version        print the YAFL version this script installs
  -h, -?, --help   print this help

The script needs nothing but sh, tar and gzip. Compiling YAFL programs
afterwards needs clang or gcc on PATH; yaflc finds it at runtime.
USAGE
}

# ── the arguments ─────────────────────────────────────────────────────────────
INSTALL=no
PREFIX=""
ADD_PATH=no
WITH_SKILLS=no
WITH_VSCODE=no
while [ $# -gt 0 ]; do
    case "$1" in
        --install)
            INSTALL=yes
            shift ;;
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
        --add-path)
            ADD_PATH=yes
            shift ;;
        --with-skills)
            WITH_SKILLS=yes
            shift ;;
        --with-vscode)
            WITH_VSCODE=yes
            shift ;;
        --version)
            echo "yafl $YAFL_VERSION"
            exit 0 ;;
        # -? must be matched literally: in a case pattern ? is a wildcard.
        -h|-\?|--help)
            usage
            exit 0 ;;
        *)
            echo "installer: unknown argument: $1" >&2
            usage >&2
            exit 1 ;;
    esac
done

# Nothing is installed unless asked: without --install, the help is the whole
# of what the script does.
if [ "$INSTALL" != yes ]; then
    usage
    exit 0
fi

if [ -z "$PREFIX" ]; then
    if [ -z "$HOME" ]; then
        echo "installer: \$HOME is not set; give --prefix DIR" >&2
        exit 1
    fi
    PREFIX="$HOME/.local"
fi

# ── find the embedded archive and unpack it ───────────────────────────────────
# The archive is embedded in this file, so $0 must be that file: running the
# script through a pipe (curl | sh) leaves nothing to unpack.
MARKER='#__YAFL_INSTALLER_PAYLOAD__'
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

# ── install ───────────────────────────────────────────────────────────────────
mkdir -p "$PREFIX/bin" "$PREFIX/lib"
cp "$WORK/bin/yaflc" "$PREFIX/bin/yaflc"
rm -rf "$PREFIX/lib/yafl"
cp -R "$WORK/lib/yafl" "$PREFIX/lib/"
echo "installed yaflc to $PREFIX/bin/yaflc"

# ── --add-path: the PATH line in the user's shell config ──────────────────────
# The file is detected from $SHELL; the line is added once and never twice.
if [ "$ADD_PATH" = yes ]; then
    if [ -z "$HOME" ]; then
        echo "installer: --add-path needs \$HOME to be set" >&2
    else
        shell_name=$(basename "${SHELL:-sh}")
        case "$shell_name" in
            bash) rc="$HOME/.bashrc" ;;
            zsh)  rc="$HOME/.zshrc" ;;
            fish) rc="$HOME/.config/fish/config.fish" ;;
            *)    rc="$HOME/.profile" ;;
        esac
        bin_dir="$PREFIX/bin"
        if [ -f "$rc" ] && grep -qF "$bin_dir" "$rc"; then
            echo "$bin_dir is already named in $rc"
        else
            mkdir -p "$(dirname "$rc")"
            case "$shell_name" in
                fish)
                    printf '\nfish_add_path "%s"  # added by the yafl installer\n' "$bin_dir" >> "$rc" ;;
                *)
                    printf '\nexport PATH="%s:$PATH"  # added by the yafl installer\n' "$bin_dir" >> "$rc" ;;
            esac
            echo "added $bin_dir to the PATH in $rc"
        fi
    fi
fi

# ── --with-skills: the YAFL skill for the agent harnesses found ───────────────
# A harness is found by its config directory: Claude Code keeps its config in
# ~/.claude, OpenCode's in ~/.config/opencode (or $XDG_CONFIG_HOME/opencode),
# and ~/.agents is the shared agents directory harnesses read for skills.
# Where a harness keeps skills is not where it keeps its config, so the skill
# directory is created when installing into a harness that has none yet.
# Without the option, a harness found without the skill is named, so the user
# knows they can run the script again with --with-skills.
skill_src="$WORK/share/yafl/skills/yafl"
if [ "$WITH_SKILLS" = yes ] && [ ! -d "$skill_src" ]; then
    echo "installer: the archive holds no YAFL skill; none installed." >&2
fi
skill_installed=no
xdg_config="${XDG_CONFIG_HOME:-$HOME/.config}"
# Each harness: name | config directory | skills directory.
set -- "claude|$HOME/.claude|$HOME/.claude/skills" \
       "opencode|$xdg_config/opencode|$xdg_config/opencode/skills" \
       "the agents directory|$HOME/.agents|$HOME/.agents/skills"
for entry in "$@"; do
    name=${entry%%|*}
    rest=${entry#*|}
    config_dir=${rest%%|*}
    skills_dir=${rest#*|}
    if [ ! -d "$config_dir" ] && [ ! -d "$skills_dir" ]; then
        continue
    fi
    if [ "$WITH_SKILLS" = yes ]; then
        if [ -d "$skill_src" ]; then
            mkdir -p "$skills_dir"
            rm -rf "$skills_dir/yafl"
            cp -R "$skill_src" "$skills_dir/yafl"
            echo "installed the YAFL skill for $name at $skills_dir/yafl"
            skill_installed=yes
        fi
    elif [ ! -d "$skills_dir/yafl" ]; then
        echo "note: $name found ($config_dir) — run this script again with"
        echo "      --with-skills to install the YAFL skill for it."
    fi
done
if [ "$WITH_SKILLS" = yes ] && [ "$skill_installed" = no ]; then
    echo "note: no agent harness found (~/.claude, ~/.config/opencode,"
    echo "      ~/.agents); the YAFL skill was not installed."
fi

# ── --with-vscode: the YAFL extension for VS Code ─────────────────────────────
# The extension is a language client for `yaflc --lsp` with a syntax grammar,
# shipped as a .vsix with its npm dependencies inside, so the target machine
# needs no Node.js. It carries YAFL's version (#228), and is always kept under
# the prefix, share/yafl/yafl-<version>.vsix, so it can be installed later.
# With the option, VS Code installs it itself (`code --install-extension`),
# which names its folder, records the install and replaces an older version.
# Installers before #228 copied the extension to a folder of their own,
# ~/.vscode/extensions/yafl-<version>, and the development link
# (vscode-yafl's install-extension) has the same form: VS Code loads the
# higher version of two copies, so such a folder could shadow the version
# installed now, and it is removed. The folders VS Code makes are named
# yafl.yafl-<version>, and are left to it. Without the option, VS Code's
# presence is noted with the offer to run the script again, unless the
# extension is installed already.
vsix_name="yafl-$YAFL_VERSION.vsix"
if [ -f "$WORK/share/yafl/$vsix_name" ]; then
    mkdir -p "$PREFIX/share/yafl"
    rm -f "$PREFIX"/share/yafl/yafl-*.vsix
    cp "$WORK/share/yafl/$vsix_name" "$PREFIX/share/yafl/$vsix_name"
fi
vsix="$PREFIX/share/yafl/$vsix_name"
if [ "$WITH_VSCODE" = yes ]; then
    if ! command -v code >/dev/null 2>&1; then
        echo "note: VS Code's \`code\` command is not on PATH; the extension was not"
        echo "      installed. Install it later with:"
        echo "      code --install-extension $vsix"
    elif vscode_output=$(code --install-extension "$vsix" --force 2>&1); then
        rm -rf "$HOME"/.vscode/extensions/yafl-[0-9]*
        echo "installed the YAFL VS Code extension $YAFL_VERSION"
        echo "note: run 'Developer: Reload Window' in VS Code to load it."
    else
        echo "$vscode_output" >&2
        echo "warning: VS Code could not install the extension; try:" >&2
        echo "         code --install-extension $vsix" >&2
    fi
elif command -v code >/dev/null 2>&1 \
        && ! code --list-extensions 2>/dev/null | grep -qx 'yafl.yafl'; then
    echo "note: VS Code found — run this script again with --with-vscode to"
    echo "      install the YAFL language extension."
fi

# ── what the user should do next ──────────────────────────────────────────────
# yaflc turns the C it emits into a program with a C compiler: clang is
# preferred, gcc compiles the same C. Warn now if neither is on PATH, so the
# failure surfaces at install rather than at the first compile.
if ! command -v clang >/dev/null 2>&1 && ! command -v gcc >/dev/null 2>&1; then
    echo "warning: no C compiler on PATH (looked for clang, then gcc)." >&2
    echo "         install one before compiling YAFL programs." >&2
fi

case ":$PATH:" in
    *":$PREFIX/bin:"*) ;;
    *)
        echo "note: add $PREFIX/bin to your PATH to run yaflc, or run this"
        echo "      script again with --add-path to do it for you." ;;
esac

exit 0
#__YAFL_INSTALLER_PAYLOAD__
