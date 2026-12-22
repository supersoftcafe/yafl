"""Dead-code elimination over the IR, run between lowering passes: what the
entry point does not reach goes. The reference model it walks
(codegen/references.py) answers two more questions here, which functions are
recursive and which have their address taken."""
from __future__ import annotations

import dataclasses

import langtools
from codegen.application_files import ApplicationFile, scan_each_file
from codegen.gen import Application
from codegen.ops import Call
from codegen.param import GlobalFunction
from codegen.references import (References, function_references, global_references, object_references, op_references,
                                rparam_references, union_references)

_ENTRY_POINT = "__entrypoint__"


# ── Dead code ────────────────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class _FileWalk:
    """One file in the walk from the entry point, and its position. `reached`:
    what the walk has reached in it. `arriving`: the names in it that the
    files met last round, not followed yet. `leaving`: the names in other
    files that it met this round, by the position of the file that holds
    them."""
    position: int
    file: ApplicationFile
    reached: References
    arriving: References
    leaving: dict[int, References]


def removed_unused_stuff(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """The files without what the entry point does not reach, each file's
    entities in name order: the emission order the C contract pins.

    The walk goes in rounds. In each, every file follows the names in it that
    the files met last round to all they reach within the file, and leaves
    the names it meets in other files to those files, for the next round. It
    is over when no name arrives anywhere."""
    # Each entity's name, with the position of the file that holds it. A
    # function and an object may share one (a lambda and its closure class),
    # but only within one file.
    file_of = {name: position for position, file in enumerate(files)
               for kind in (file.application.functions, file.application.objects, file.application.globals)
               for name in kind}
    entry_point = References(functions=frozenset([_ENTRY_POINT]))
    walks = [_FileWalk(position, file, References(),
                       entry_point if position == file_of[_ENTRY_POINT] else References(), {})
             for position, file in enumerate(files)]
    while any(walk.arriving for walk in walks):
        followed = [_followed(walk, file_of) for walk in walks]
        walks = [_with_arrivals(walk, followed) for walk in followed]
    return [_reached_only(walk) for walk in walks]


def _followed(walk: _FileWalk, file_of: dict[str, int]) -> _FileWalk:
    """`walk` once its arriving names are followed to all they reach within
    the file."""
    application = walk.file.application

    def met_by(names: References) -> References:
        return union_references([global_references(application.globals[name]) for name in names.globals]
                                + [object_references(application.objects[name]) for name in names.objects]
                                + [function_references(application.functions[name]) for name in names.functions])

    def held(names: References) -> References:
        """Those of `names` that the file holds."""
        return References(frozenset(name for name in names.globals if name in application.globals),
                          frozenset(name for name in names.objects if name in application.objects),
                          frozenset(name for name in names.functions if name in application.functions))

    following, reached, leaving = walk.arriving, walk.reached, References()
    while following:
        reached |= following
        met = met_by(following)
        held_here = held(met)
        following, leaving = held_here - reached, leaving | (met - held_here)
    return dataclasses.replace(walk, reached=reached, arriving=References(), leaving=_by_file(leaving, file_of))


def _by_file(names: References, file_of: dict[str, int]) -> dict[int, References]:
    """`names` split by the position of the file that holds each."""
    by_file: dict[int, References] = {}

    def add(name: str, one: References) -> None:
        by_file[file_of[name]] = by_file.get(file_of[name], References()) | one

    for name in names.globals:
        add(name, References(globals=frozenset([name])))
    for name in names.objects:
        add(name, References(objects=frozenset([name])))
    for name in names.functions:
        add(name, References(functions=frozenset([name])))
    return by_file


def _with_arrivals(walk: _FileWalk, followed: list[_FileWalk]) -> _FileWalk:
    """`walk` with the names in it that the files met this round, but for
    those reached already, arriving for the next."""
    met = union_references(other.leaving[walk.position] for other in followed if walk.position in other.leaving)
    return dataclasses.replace(walk, arriving=met - walk.reached)


def _reached_only(walk: _FileWalk) -> ApplicationFile:
    """The file with only what the walk reached in it, in name order."""
    application = walk.file.application
    return dataclasses.replace(walk.file, application=Application(
        functions={name: application.functions[name] for name in sorted(walk.reached.functions)},
        objects={name: application.objects[name] for name in sorted(walk.reached.objects)},
        globals={name: application.globals[name] for name in sorted(walk.reached.globals)}))


# ── Recursion and address-taking ─────────────────────────────────────────────

def recursive_functions(files: list[ApplicationFile]) -> frozenset[str]:
    """Internal functions on a cycle of the reference graph: each reaches
    itself, directly or through other functions, closures among them.
    Inlining one only unrolls the recursion, a level per round, so no IR
    inlining policy takes them. Built on the same reference model (codegen/references.py)
    as the dead-code pass. Inlining a function that is on no cycle cannot
    make one (each edge it adds was already a path through it), but the
    graph changes between inlining rounds, so each round recomputes this."""
    def edges_in(application: Application) -> dict[str, frozenset[str]]:
        return {name: function_references(function).functions for name, function in application.functions.items()}

    edges = {name: names for found in scan_each_file(files, edges_in) for name, names in found.items()}
    return frozenset(v for scc in langtools.strongly_connected_components(sorted(edges), edges)
                     for v in scc if len(scc) > 1 or v in edges[v])


def address_taken_functions(app: Application) -> frozenset[str]:
    """Internal functions whose ADDRESS escapes as a value: every reference
    except the callee slot of a direct call and a vtable slot (the virtual
    call sites enumerate those). Such a function can be called from a site
    the IR cannot enumerate — through a closure, a union slot, the runtime —
    so nothing may be assumed about the arguments it receives. Built on the
    same reference model (codegen/references.py) as the dead-code pass."""
    taken: set[str] = set()
    for fn in app.functions.values():
        for op in fn.ops:
            if isinstance(op, Call) and isinstance(op.function, GlobalFunction):
                taken |= rparam_references(op.parameters).functions
                if op.register:
                    taken |= rparam_references(op.register).functions
                if op.function.object:
                    taken |= rparam_references(op.function.object).functions
            else:
                taken |= op_references(op).functions
    for gl in app.globals.values():
        if gl.lazy_init_function:
            taken.add(gl.lazy_init_function)
        if gl.init:
            taken |= rparam_references(gl.init).functions
    return frozenset(taken)
