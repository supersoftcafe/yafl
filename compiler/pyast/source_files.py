"""The program as its source files (#253).

Every stage takes the program as a list of source files, from the parse
onward, and works on it file by file. Within a pass a file sees its own work as
it goes, and the rest of the program as it stood when the pass began. A
statement belongs to the file it came from: what a pass makes from a file's
statements (a lambda's function, a hoisted helper) is that file's too.

A lowering takes one of two shapes. One that needs nothing but a file's own
statements takes them, and the driver runs it over the files with each_file.
One that reads anything of the rest of the program (a resolver, a table of
every file's declarations) or reports something (errors, whether it changed
anything) takes the files and returns them, with its report: it builds what it
reads of the program itself, and runs its per-file work with each_file,
each_file_reporting or each_file_with. What it gathers from the whole program
(every string literal, every instantiation) it finds in each file on its own,
with scan_each_file, and joins in file order; scan_each_file_to_list and
scan_each_file_to_set do both.
"""
from __future__ import annotations

import dataclasses
from typing import Callable, TypeVar

import pyast.resolver as g
import pyast.statement as s

R = TypeVar("R")
X = TypeVar("X")


@dataclasses.dataclass(frozen=True)
class SourceFile:
    """`name`: the file's path as its statements' lines record it, relative to
    its library's root, or a name of the compiler's own (`$regexes`) for
    statements no source file holds."""
    name: str
    statements: list[s.Statement]


def program_statements(files: list[SourceFile]) -> list[s.Statement]:
    """Every statement of the program, file by file."""
    return [statement for file in files for statement in file.statements]


def each_file(files: list[SourceFile], lowering: Callable[[list[s.Statement]], list[s.Statement]]
              ) -> list[SourceFile]:
    """Each file's statements through `lowering`. A lowering sees one file's
    statements, and the rest of the program only through what it was handed
    when the pass began."""
    return [dataclasses.replace(file, statements=lowering(file.statements)) for file in files]


def each_file_reporting(files: list[SourceFile],
                        lowering: Callable[[list[s.Statement]], tuple[list[s.Statement], R]]
                        ) -> tuple[list[SourceFile], list[R]]:
    """each_file for a lowering that also reports something of each file, such
    as its errors or whether it changed: the files, and the reports in file
    order."""
    lowered = [(file, lowering(file.statements)) for file in files]
    return ([dataclasses.replace(file, statements=statements) for file, (statements, _report) in lowered],
            [report for _file, (_statements, report) in lowered])


def each_file_with(files: list[SourceFile], extras: list[X], work: Callable[[SourceFile, X], R]) -> list[R]:
    """Each file with its counterpart in `extras`, one per file in file order,
    through `work`: the results in file order."""
    return [work(file, extra) for file, extra in zip(files, extras, strict=True)]


def scan_each_file(files: list[SourceFile], scan: Callable[[list[s.Statement]], R]) -> list[R]:
    """What `scan` finds in each file's statements, in file order: for work
    that reads the files and makes nothing, such as a check."""
    return [scan(file.statements) for file in files]


def scan_each_file_to_list(files: list[SourceFile], scan: Callable[[list[s.Statement]], list[R]]) -> list[R]:
    """scan_each_file for a scan that lists what it finds: one list, file by
    file."""
    return [item for found in scan_each_file(files, scan) for item in found]


def scan_each_file_to_set(files: list[SourceFile], scan: Callable[[list[s.Statement]], set[R]]) -> set[R]:
    """scan_each_file for a scan that finds a set: everything found in any
    file."""
    return set().union(*scan_each_file(files, scan))


def root_resolver_of_files(files: list[SourceFile], base: g.ResolverRoot | None = None) -> g.ResolverRoot:
    """The root resolver over `files`: each file indexed on its own, and the
    indexes merged in file order."""
    return g.root_resolver_of_indexes([g.index_statements(file.statements) for file in files], base)
