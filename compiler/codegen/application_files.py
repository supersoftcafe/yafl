"""The program as its files from codegen on (#253).

Codegen turns each source file's statements into that file's functions,
objects and globals, and every IR pass takes the program as these files and
returns it as files. What a pass makes from a file's entities (a function's
state machine, a static it promoted) is that file's too. What belongs to no one
file (the entry point, the lazy-value machinery, a literal named by its value)
is in the program's own file, `$program`, which comes last.

An IR pass takes one of two shapes, as the AST lowerings do
(pyast/source_files.py). One that needs nothing but a file's own entities
takes its application, and the driver runs it over the files with each_file.
One that reads anything of the rest of the program (a callee's body, an
object's fields) or reports something takes the files and returns them: it
builds what it reads of the program itself, and works file by file, each file
seeing the others as they stood when the pass, or its round, began. A pass that
needs the whole program at once (sync inference, representation dedup) takes
the program view, and the driver runs it with on_program.
"""
from __future__ import annotations

import dataclasses
from typing import Callable, TypeVar

from codegen.gen import Application
from codegen.ir import Function, Global, Object

R = TypeVar("R")
X = TypeVar("X")

PROGRAM_FILE = "$program"


@dataclasses.dataclass(frozen=True)
class ApplicationFile:
    """`name`: the source file the entities came from, as SourceFile names it,
    or PROGRAM_FILE. A name is for reading only: two files can share one (a
    library's `test.yafl` and the program's), so files are told apart by
    their position in the list, and the program's own file is the last."""
    name: str
    application: Application


def program_application(files: list[ApplicationFile]) -> Application:
    """Every file's entities in one application, file by file: the view a
    pass that reads the rest of the program looks things up in."""
    return Application(
        functions={name: function for file in files for name, function in file.application.functions.items()},
        objects={name: entity for file in files for name, entity in file.application.objects.items()},
        globals={name: entity for file in files for name, entity in file.application.globals.items()})


def each_file(files: list[ApplicationFile], work: Callable[[Application], Application]) -> list[ApplicationFile]:
    """Each file's application through `work`, which sees that file alone."""
    return [dataclasses.replace(file, application=work(file.application)) for file in files]


def each_file_reporting(files: list[ApplicationFile], work: Callable[[Application], tuple[Application, R]]
                        ) -> tuple[list[ApplicationFile], list[R]]:
    """each_file for work that also reports something of each file, such as
    whether it changed: the files, and the reports in file order."""
    done = [(file, work(file.application)) for file in files]
    return ([dataclasses.replace(file, application=application) for file, (application, _report) in done],
            [report for _file, (_application, report) in done])


def each_file_with(files: list[ApplicationFile], extras: list[X], work: Callable[[ApplicationFile, X], R]) -> list[R]:
    """Each file with its counterpart in `extras`, one per file in file order,
    through `work`: the results in file order."""
    return [work(file, extra) for file, extra in zip(files, extras, strict=True)]


def scan_each_file(files: list[ApplicationFile], scan: Callable[[Application], R]) -> list[R]:
    """What `scan` finds in each file's application, in file order: for work
    that reads the files and makes nothing."""
    return [scan(file.application) for file in files]


def scan_each_file_to_list(files: list[ApplicationFile], scan: Callable[[Application], list[R]]) -> list[R]:
    """scan_each_file for a scan that lists what it finds: one list, file by
    file."""
    return [item for found in scan_each_file(files, scan) for item in found]


def scan_each_file_to_set(files: list[ApplicationFile], scan: Callable[[Application], set[R]]) -> set[R]:
    """scan_each_file for a scan that finds a set: everything found in any
    file."""
    return set().union(*scan_each_file(files, scan))


def each_function(files: list[ApplicationFile], work: Callable[[Function], Function]) -> list[ApplicationFile]:
    """Each function of each file through `work`, keeping its name and place."""
    return each_file(files, lambda application: dataclasses.replace(
        application, functions={name: work(function) for name, function in application.functions.items()}))


def on_program(files: list[ApplicationFile], work: Callable[[Application], Application]) -> list[ApplicationFile]:
    """The files through `work`, a pass that needs the whole program at once:
    it works on the program view. Each entity still there after it keeps its
    file and place, with its new value; one that is gone leaves its file; and
    one the pass made is the program's own."""
    before = program_application(files)
    after = work(before)

    def kept(application: Application) -> Application:
        return Application(
            functions={name: after.functions[name] for name in application.functions if name in after.functions},
            objects={name: after.objects[name] for name in application.objects if name in after.objects},
            globals={name: after.globals[name] for name in application.globals if name in after.globals})

    return added_to_program(
        each_file(files, kept),
        functions=[function for name, function in after.functions.items() if name not in before.functions],
        objects=[entity for name, entity in after.objects.items() if name not in before.objects],
        globals=[entity for name, entity in after.globals.items() if name not in before.globals])


def added_to_program(files: list[ApplicationFile], functions: list[Function] = (),
                     objects: list[Object] = (), globals: list[Global] = ()) -> list[ApplicationFile]:
    """The files with entities added to the program's own file, after its
    own: one whose name the file already holds keeps the file's entry."""
    def joined(own: dict, entities) -> dict:
        return {**own, **{entity.name: entity for entity in entities if entity.name not in own}}

    program = files[-1].application
    return files[:-1] + [dataclasses.replace(files[-1], application=dataclasses.replace(
        program, functions=joined(program.functions, functions), objects=joined(program.objects, objects),
        globals=joined(program.globals, globals)))]
