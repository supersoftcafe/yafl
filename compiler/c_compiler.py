"""Find the C compiler that turns the emitted C into a program.

clang is preferred; gcc compiles the same C. A candidate is accepted only when
its `--version` succeeds, so a broken program earlier on PATH does not hide a
working one later.
"""
from __future__ import annotations

import shutil
import subprocess

_CANDIDATES = ("clang", "gcc")


def find() -> str | None:
    """The first working candidate, as its PATH name, or None."""
    for candidate in _CANDIDATES:
        if _works(candidate):
            return candidate
    return None


def _works(candidate: str) -> bool:
    if shutil.which(candidate) is None:
        return False
    try:
        result = subprocess.run([candidate, "--version"], capture_output=True,
                                text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0
