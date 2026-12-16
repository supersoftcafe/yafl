"""#229: the packaged yaflc is stripped; the build tree's keeps its -g.

The port is linked with -g — CI reads core dumps against build/yaflc, and a
developer debugging the compiler needs the symbols too — but the debug info
describes the port's own generated C, and the YAFL sources it came from are in
the repository anyway: it made the packaged binary nearly five times the size
it needs to be (30.7 MB against 6.6 MB). packaging/strip_for_package.sh
removes it from the staged copy before the installer's archive is made, and
the installer target runs the script.

What is tested here is the script and its wiring. The archive itself is
assembled on demand — a ~20-minute port build — so the end-to-end size check
stays a manual one: build the installer, then compare the installed binary
against the build tree's.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import c_compiler

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "packaging" / "strip_for_package.sh"
_CMAKELISTS = _ROOT / "CMakeLists.txt"

_HAS_C_COMPILER = c_compiler.find() is not None
_HAS_STRIP_TOOL = (shutil.which("strip") is not None
                   or shutil.which("llvm-strip") is not None)

_HELLO_C = """\
#include <stdio.h>

int main(void) {
    printf("hello\\n");
    return 0;
}
"""


def _build_g_binary(directory: Path) -> Path:
    """A small C binary with debug information — the shape of the thing being
    packaged: linked with -g, so strip has something to remove."""
    source = directory / "hello.c"
    source.write_text(_HELLO_C)
    binary = directory / "hello"
    result = subprocess.run([c_compiler.find(), "-g", "-o", str(binary), str(source)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, f"the C compiler failed:\n{result.stderr}"
    return binary


@unittest.skipUnless(_HAS_C_COMPILER and _HAS_STRIP_TOOL,
                     "packaging needs a C compiler and a strip tool")
class StripScriptTest(unittest.TestCase):
    def test_the_packaged_binary_loses_its_debug_info_and_still_runs(self):
        with tempfile.TemporaryDirectory() as td:
            binary = _build_g_binary(Path(td))
            unstripped = binary.stat().st_size
            result = subprocess.run(["sh", str(_SCRIPT), str(binary)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertLess(binary.stat().st_size, unstripped,
                            "the binary kept its size: strip did not run")
            run = subprocess.run([str(binary)], capture_output=True, text=True,
                                 timeout=30)
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertEqual("hello\n", run.stdout)

    def test_a_missing_strip_tool_is_named(self):
        # The machine packaging yaflc has clang or gcc either way (the port
        # cannot be linked without one), and one of the two ships a strip tool
        # with it. If PATH holds neither, the script says so rather than
        # failing silently or shipping an unstripped binary. The script names
        # the missing tool before it ever looks at the binary, so the file
        # itself need not be a real one.
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / "yaflc"
            binary.write_bytes(b"not an ELF, but a file the script must not need")
            result = subprocess.run([shutil.which("sh"), str(_SCRIPT), str(binary)],
                                    capture_output=True, text=True, timeout=120,
                                    env={"PATH": ""})
            self.assertNotEqual(0, result.returncode)
            self.assertIn("strip", result.stderr)


class InstallerTargetTest(unittest.TestCase):
    """The wiring: the installer target runs the strip script. The archive is
    assembled on demand (a ~20-minute port build), so the end-to-end size
    check stays manual; this is the check that runs with the suite. It fails
    if the strip step is dropped from the target, or moved after the archive
    is made."""

    def test_the_installer_target_strips_before_archiving(self):
        cmake = _CMAKELISTS.read_text()
        installer = cmake[cmake.index("add_custom_target(installer"):]
        self.assertIn("strip_for_package.sh", installer)
        self.assertLess(installer.index("strip_for_package.sh"),
                        installer.index("payload.tar.gz"))


if __name__ == "__main__":
    unittest.main()