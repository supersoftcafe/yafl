"""#228: the YAFL version, read from git when the runtime is built.

yafllib/version.cmake turns `git describe` into <major>.<minor>.<count>+<commit>
— the nearest v<major>.<minor> tag, the commits since it, the commit — and
writes it as a C header for the runtime and as text for the installer's name.
packaging/make_installer.sh names the self-installing script with it and fills
in its --version, and the script hands the extension, packaged with the same
version, to VS Code's own installer. `yaflc --version` itself is tested with the rest of the
port's command line (test_bootstrap_cli.py).

Each case builds a small git repository of its own, so the version is known
in advance: the repository's real history is never read.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_VERSION_SCRIPT = _ROOT / "yafllib" / "version.cmake"
_MAKE_INSTALLER = _ROOT / "packaging" / "make_installer.sh"
_INSTALLER_HEADER = _ROOT / "packaging" / "installer-header.sh"

# What the self-installing script runs, for a PATH that holds nothing else.
_INSTALLER_TOOLS = ("sh", "grep", "cut", "tail", "tar", "gzip", "mktemp", "cp", "mkdir", "rm",
                    "basename", "dirname", "cat", "chmod", "sed", "ls", "printf")

# A fixed identity and clock for the commits the tests make, so nothing is
# read from the user's git configuration.
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": os.environ.get("PATH", ""),
}


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=repository, env=_GIT_ENV, check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(repository: Path, count: int) -> None:
    for _ in range(count):
        _git(repository, "commit", "--allow-empty", "-q", "-m", "a commit")


def _run_version_script(source: Path, output: Path) -> subprocess.CompletedProcess:
    """version.cmake run on `source`. git looks no higher than `source`'s
    parent: the temp folder may itself sit inside a repository."""
    return subprocess.run(["cmake", f"-DSOURCE_DIR={source}", f"-DOUTPUT_DIR={output}",
                           "-P", str(_VERSION_SCRIPT)], capture_output=True, text=True,
                          env={**os.environ, "GIT_CEILING_DIRECTORIES": str(source.parent)})


def _version_of(source: Path, output: Path) -> str:
    """What version.cmake makes of `source`: the text file's version, checked
    against the header written beside it."""
    ran = _run_version_script(source, output)
    assert ran.returncode == 0, ran.stderr
    version = (output / "yafl_version.txt").read_text().strip()
    header = (output / "yafl_version.h").read_text()
    assert f'#define YAFL_VERSION "{version}"' in header, header
    return version


@unittest.skipUnless(shutil.which("git") and shutil.which("cmake"), "needs git and cmake")
class VersionScriptTest(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        self.repository = self.root / "repository"
        self.repository.mkdir()
        self.output = self.root / "version"
        _git(self.repository, "init", "-q")

    def tearDown(self):
        self._directory.cleanup()

    def test_counts_the_commits_since_the_tag(self):
        _commit(self.repository, 1)
        _git(self.repository, "tag", "-a", "v2.3", "-m", "2.3")
        commit = _git(self.repository, "rev-parse", "--short=8", "HEAD")
        self.assertEqual(f"2.3.0+{commit}", _version_of(self.repository, self.output))
        _commit(self.repository, 4)
        commit = _git(self.repository, "rev-parse", "--short=8", "HEAD")
        self.assertEqual(f"2.3.4+{commit}", _version_of(self.repository, self.output))

    def test_a_newer_tag_starts_the_count_again(self):
        _commit(self.repository, 1)
        _git(self.repository, "tag", "-a", "v0.1", "-m", "0.1")
        _commit(self.repository, 3)
        _git(self.repository, "tag", "-a", "v0.2", "-m", "0.2")
        _commit(self.repository, 2)
        commit = _git(self.repository, "rev-parse", "--short=8", "HEAD")
        self.assertEqual(f"0.2.2+{commit}", _version_of(self.repository, self.output))

    def test_uncommitted_changes_are_marked(self):
        tracked = self.repository / "file"
        tracked.write_text("one\n")
        _git(self.repository, "add", "file")
        _commit(self.repository, 1)
        _git(self.repository, "tag", "-a", "v1.0", "-m", "1.0")
        tracked.write_text("two\n")
        commit = _git(self.repository, "rev-parse", "--short=8", "HEAD")
        self.assertEqual(f"1.0.0+{commit}.modified", _version_of(self.repository, self.output))

    def test_no_tag_in_reach(self):
        _commit(self.repository, 2)
        commit = _git(self.repository, "rev-parse", "--short=8", "HEAD")
        self.assertEqual(f"0.0.0+{commit}", _version_of(self.repository, self.output))

    def test_no_git_history(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual("0.0.0+unknown", _version_of(plain, self.output))

    def test_a_tag_of_another_form_is_an_error(self):
        # v0.1.2 passes describe's --match but is not v<major>.<minor>: the
        # build stops and says so, rather than calling itself 0.0.0+unknown.
        _commit(self.repository, 1)
        _git(self.repository, "tag", "-a", "v0.1.2", "-m", "0.1.2")
        ran = _run_version_script(self.repository, self.output)
        self.assertNotEqual(0, ran.returncode)
        self.assertIn("v0.1.2", ran.stderr)
        self.assertFalse((self.output / "yafl_version.txt").exists())

    def test_a_git_failure_is_an_error(self):
        # A repository git cannot describe (here, one with no commit yet) is
        # not "no git history": the build stops and gives git's reason.
        ran = _run_version_script(self.repository, self.output)
        self.assertNotEqual(0, ran.returncode)
        self.assertIn("git describe", ran.stderr)
        self.assertFalse((self.output / "yafl_version.txt").exists())

    def test_an_unchanged_version_is_not_rewritten(self):
        # The header is a dependency of the runtime: rewriting it with the same
        # text would rebuild the runtime on every build.
        _commit(self.repository, 1)
        _version_of(self.repository, self.output)
        header = self.output / "yafl_version.h"
        written = header.stat().st_mtime_ns
        _version_of(self.repository, self.output)
        self.assertEqual(written, header.stat().st_mtime_ns)


@unittest.skipUnless(shutil.which("sh") and shutil.which("tar"), "needs sh and tar")
class InstallerNameTest(unittest.TestCase):
    def test_the_script_is_named_with_the_version_and_reports_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            (root / "bin" / "yaflc").write_text("")
            payload = root / "payload.tar.gz"
            with tarfile.open(payload, "w:gz") as archive:
                archive.add(root / "bin", arcname="bin")
            version_file = root / "yafl_version.txt"
            version_file.write_text("1.2.3+abcdef12\n")
            # Every commit is a new version: an earlier build's script for
            # this architecture is replaced, not left beside the new one.
            (root / "yafl-1.2.2+01234567-linux-x86_64.sh").write_text("")
            (root / "yafl-1.2.2+01234567-linux-aarch64.sh").write_text("")
            result = subprocess.run(["sh", str(_MAKE_INSTALLER), str(_INSTALLER_HEADER), str(payload),
                                     str(version_file), str(root), "x86_64"],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stderr)
            script = root / "yafl-1.2.3+abcdef12-linux-x86_64.sh"
            self.assertEqual(str(script), result.stdout.strip())
            self.assertEqual(["yafl-1.2.2+01234567-linux-aarch64.sh", script.name],
                             sorted(entry.name for entry in root.glob("yafl-*.sh")))
            ran = subprocess.run(["sh", str(script), "--version"], capture_output=True, text=True,
                                 timeout=60)
            self.assertEqual((0, "yafl 1.2.3+abcdef12\n", ""), (ran.returncode, ran.stdout, ran.stderr))
            helped = subprocess.run(["sh", str(script), "--help"], capture_output=True, text=True,
                                    timeout=60)
            self.assertIn("yafl 1.2.3+abcdef12", helped.stdout)

    def test_an_empty_version_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            version_file = root / "yafl_version.txt"
            version_file.write_text("")
            result = subprocess.run(["sh", str(_MAKE_INSTALLER), str(_INSTALLER_HEADER), "payload",
                                     str(version_file), str(root), "x86_64"],
                                    capture_output=True, text=True, timeout=60)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("no version", result.stderr)


@unittest.skipUnless(shutil.which("sh") and shutil.which("tar"), "needs sh and tar")
class InstallerVsCodeTest(unittest.TestCase):
    """--with-vscode hands the versioned .vsix to VS Code's own installer,
    `code --install-extension`, which names the extension's folder, records
    the install and replaces an older version. A stand-in `code` on PATH
    records what it was asked to do."""

    _VERSION = "1.2.3+abcdef12"

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.prefix = self.root / "prefix"
        # PATH holds only the tools the script needs, linked here, so the
        # machine's own `code` is never found: it must not be run.
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for tool in _INSTALLER_TOOLS:
            found = shutil.which(tool)
            if found:
                (self.tools / tool).symlink_to(found)
        self.script = self._installer()

    def tearDown(self):
        self._directory.cleanup()

    def _installer(self) -> Path:
        content = self.root / "content"
        (content / "bin").mkdir(parents=True)
        (content / "bin" / "yaflc").write_text("")
        (content / "lib" / "yafl").mkdir(parents=True)
        (content / "share" / "yafl").mkdir(parents=True)
        (content / "share" / "yafl" / f"yafl-{self._VERSION}.vsix").write_text("a vsix")
        payload = self.root / "payload.tar.gz"
        with tarfile.open(payload, "w:gz") as archive:
            for folder in ("bin", "lib", "share"):
                archive.add(content / folder, arcname=folder)
        version_file = self.root / "yafl_version.txt"
        version_file.write_text(self._VERSION + "\n")
        made = subprocess.run(["sh", str(_MAKE_INSTALLER), str(_INSTALLER_HEADER), str(payload),
                               str(version_file), str(self.root), "x86_64"],
                              capture_output=True, text=True, timeout=60, check=True)
        return Path(made.stdout.strip())

    def _install(self, *options: str, with_code: bool, listed: str = "",
                 failing: bool = False) -> subprocess.CompletedProcess:
        """Run the installer. With `with_code`, a stand-in `code` lists the
        extensions in `listed` and records every other call; with `failing`
        it refuses to install, as VS Code does, with a reason."""
        if with_code:
            code = self.tools / "code"
            install = 'echo "no space left" >&2; exit 1' if failing else ":"
            code.write_text("#!/bin/sh\n"
                            f'if [ "$1" = --list-extensions ]; then printf "{listed}"; exit 0; fi\n'
                            f'echo "$@" >> "{self.root}/code-calls"\n'
                            f"{install}\n")
            code.chmod(0o755)
        return subprocess.run(["sh", str(self.script), "--install", "--prefix", str(self.prefix), *options],
                              capture_output=True, text=True, timeout=60,
                              env={"HOME": str(self.home), "PATH": str(self.tools), "SHELL": "/bin/sh"})

    def test_code_installs_the_versioned_package(self):
        ran = self._install("--with-vscode", with_code=True)
        self.assertEqual(0, ran.returncode, ran.stderr)
        kept = self.prefix / "share" / "yafl" / f"yafl-{self._VERSION}.vsix"
        self.assertTrue(kept.is_file(), "the package is kept under the prefix")
        calls = (self.root / "code-calls").read_text()
        self.assertEqual(f"--install-extension {kept} --force\n", calls)
        self.assertIn(f"installed the YAFL VS Code extension {self._VERSION}", ran.stdout)

    def test_without_code_the_command_is_named(self):
        ran = self._install("--with-vscode", with_code=False)
        self.assertEqual(0, ran.returncode, ran.stderr)
        kept = self.prefix / "share" / "yafl" / f"yafl-{self._VERSION}.vsix"
        self.assertIn(f"code --install-extension {kept}", ran.stdout)

    def test_an_older_copy_is_removed(self):
        # Installers before #228 copied the extension to yafl-<version>, a
        # folder VS Code has no record of, and the development link has the
        # same form. VS Code loads the higher version of two copies, so an
        # old yafl-0.2.0 would shadow the 0.1.N installed now. Folders VS
        # Code made itself (yafl.yafl-<version>) are its own to manage.
        extensions = self.home / ".vscode" / "extensions"
        (extensions / "yafl-0.2.0").mkdir(parents=True)
        (extensions / "yafl.yafl-0.1.0").mkdir()
        ran = self._install("--with-vscode", with_code=True)
        self.assertEqual(0, ran.returncode, ran.stderr)
        self.assertEqual(["yafl.yafl-0.1.0"], sorted(entry.name for entry in extensions.iterdir()))

    def test_a_failed_install_gives_vs_codes_reason(self):
        ran = self._install("--with-vscode", with_code=True, failing=True)
        self.assertEqual(0, ran.returncode, ran.stderr)
        self.assertIn("no space left", ran.stderr)
        self.assertIn("could not install the extension", ran.stderr)

    def test_without_the_option_nothing_is_installed(self):
        ran = self._install(with_code=True)
        self.assertEqual(0, ran.returncode, ran.stderr)
        self.assertFalse((self.root / "code-calls").exists())
        self.assertIn("--with-vscode", ran.stdout)

    def test_no_offer_when_the_extension_is_installed(self):
        ran = self._install(with_code=True, listed="other.extension\\nyafl.yafl\\n")
        self.assertEqual(0, ran.returncode, ran.stderr)
        self.assertNotIn("--with-vscode", ran.stdout)

if __name__ == "__main__":
    unittest.main()
