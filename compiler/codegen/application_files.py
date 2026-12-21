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
object's fields) takes the files and returns them: it builds the program view
it reads with program_application, and puts what it made in the file it
belongs to.
"""
from __future__ import annotations

import dataclasses
from typing import Callable, TypeVar

from codegen.gen import Application
from codegen.ir import Function, Global, Object

R = TypeVar("R")

PROGRAM_FILE = "$program"


@dataclasses.dataclass(frozen=True)
class ApplicationFile:
    """`name`: the source file the entities came from, as SourceFile names it,
    or PROGRAM_FILE."""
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


def each_function(files: list[ApplicationFile], work: Callable[[Function], Function]) -> list[ApplicationFile]:
    """Each function of each file through `work`, keeping its name and place."""
    return each_file(files, lambda application: dataclasses.replace(
        application, functions={name: work(function) for name, function in application.functions.items()}))


def on_program(files: list[ApplicationFile], work: Callable[[Application], Application]) -> list[ApplicationFile]:
    """The files through `work`, a pass that reads the rest of the program and
    makes nothing new: it works on the program view, and each entity it kept
    goes back to its file."""
    return with_program(files, work(program_application(files)))


def with_program(files: list[ApplicationFile], program: Application,
                 homes: dict[str, str] | None = None) -> list[ApplicationFile]:
    """The files after a pass that worked on the program view: each entity
    still in `program` keeps its file, with its new value, and one gone from
    `program` leaves its file. An entity the pass made goes to the file
    `homes` names for it: a pass names a home for everything it makes. Each
    file takes the program view's order, so a pass that puts the program in
    order (trim sorts it by name) puts every file in that order."""
    origin = {name: file.name for file in files for kind in (file.application.functions,
                                                             file.application.objects,
                                                             file.application.globals) for name in kind}
    file_of = {**(homes or {}), **origin}
    homeless = [name for kind in (program.functions, program.objects, program.globals) for name in kind
                if name not in file_of]
    if homeless:
        raise ValueError(f"a pass made {homeless[:3]} without naming their file")

    functions = _by_home(program.functions, file_of)
    objects = _by_home(program.objects, file_of)
    globals_ = _by_home(program.globals, file_of)
    return [dataclasses.replace(file, application=Application(
        functions=functions.get(file.name, {}), objects=objects.get(file.name, {}),
        globals=globals_.get(file.name, {})))
        for file in files]


def _by_home(entities: dict, file_of: dict[str, str]) -> dict[str, dict]:
    """`entities` split by the file `file_of` names for each, in their order."""
    by_home: dict[str, dict] = {}
    for name, entity in entities.items():
        by_home.setdefault(file_of[name], {})[name] = entity
    return by_home


def file_of_functions(files: list[ApplicationFile]) -> dict[str, str]:
    """Each function's name, mapped to the name of the file that holds it: the
    home of what a pass makes from that function."""
    return {name: file.name for file in files for name in file.application.functions}


def added_to(files: list[ApplicationFile], name: str, functions: list[Function] = (),
             objects: list[Object] = (), globals: list[Global] = ()) -> list[ApplicationFile]:
    """The files with entities added to file `name`, after its own: one whose
    name the file already holds keeps the file's entry."""
    def joined(own: dict, entities) -> dict:
        return {**own, **{entity.name: entity for entity in entities if entity.name not in own}}

    def added(application: Application) -> Application:
        return dataclasses.replace(application, functions=joined(application.functions, functions),
                                   objects=joined(application.objects, objects),
                                   globals=joined(application.globals, globals))

    return [dataclasses.replace(file, application=added(file.application)) if file.name == name else file
            for file in files]
