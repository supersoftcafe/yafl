"""#228: the YAFL version, read from git when the runtime is built.

yafllib/version.cmake turns `git describe` into <major>.<minor>.<count>+<commit>
— the newest v<major>.<minor> tag, the commits since it, the commit — and
writes it as a C header for the runtime and as text for the installer's name.
packaging/make_installer.sh names the self-installing script with it and fills
in its --version. `yaflc --version` itself is tested with the rest of the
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


def _version_of(source: Path, output: Path) -> str:
    """What version.cmake makes of `source`: the text file's version, checked
    against the header written beside it. git looks no higher than `source`'s
    parent: the temp folder may itself sit inside a repository."""
    subprocess.run(["cmake", f"-DSOURCE_DIR={source}", f"-DOUTPUT_DIR={output}",
                    "-P", str(_VERSION_SCRIPT)], check=True, capture_output=True, text=True,
                   env={**os.environ, "GIT_CEILING_DIRECTORIES": str(source.parent)})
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
            result = subprocess.run(["sh", str(_MAKE_INSTALLER), str(_INSTALLER_HEADER), str(payload),
                                     str(version_file), str(root), "x86_64"],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stderr)
            script = root / "yafl-1.2.3+abcdef12-linux-x86_64.sh"
            self.assertEqual(str(script), result.stdout.strip())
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


if __name__ == "__main__":
    unittest.main()
