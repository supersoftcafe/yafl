from __future__ import annotations

import pyast.statement as s
import pyast.typespec as t
import pyast.resolver as g
import pyast.rewrite as rw
from pyast.source_files import SourceFile, program_statements, scan_each_file


def collect_discriminator_ids(files: list[SourceFile]) -> dict[str, int]:
    """Walk all compiled statements and assign globally unique integer discriminator IDs
    to every type that appears as a variant inside a CombinationSpec. Each file finds
    the variants in its own statements; they are numbered in file order.

    Key   = type.as_unique_id_str()  (structural, order-independent for unions)
    Value = globally unique integer, assigned in encounter order

    The registry is used at match-expression codegen time to compare the runtime
    discriminator field against a known constant.  It is stable within a compilation
    unit; cross-unit stability is not required because yafl is whole-program compiled.

    COMPLEX-ENUM LEAVES get ids too, keyed `enumleaf(<leaf root name>)`: each
    variant of a heap-allocated enum carries its own vtable whose
    `.discriminator` holds this id, and enum match dispatch compares against
    it — the discriminant lives once per TYPE instead of a tag byte in every
    object. IDs start at 1: 0 is the vtable-field default, reserved for
    "never dispatched on".
    """
    ids: dict[str, int] = {}

    def assign(uid: str | None) -> None:
        if uid is not None and uid not in ids:
            ids[uid] = len(ids) + 1

    def variants_in(statements: list[s.Statement]) -> list[str | None]:
        """The unique id of each type that is a variant of a union in one
        file, once, in encounter order."""
        found: dict[str | None, None] = {}

        def visit(_, thing):
            if isinstance(thing, t.CombinationSpec):
                found.update(dict.fromkeys(variant.as_unique_id_str() for variant in thing.types))
            return rw.UNCHANGED

        # Nothing is resolved by name, so the walk needs no resolver of the
        # program.
        for statement in statements:
            statement.search_and_replace(g.ResolverRoot([]), visit)
        return list(found)

    statements = program_statements(files)
    # Enum leaves first, taken from the root enum STATEMENTS in statement
    # order. is_complex DERIVES from the breaker analysis — no stamps, no
    # stale copies to distrust.
    from lowering.complex_enums import compute_breakers
    breakers = compute_breakers(statements)
    for stmt in statements:
        if isinstance(stmt, s.EnumStatement) and stmt._root_name == stmt.name \
                and stmt._enum_spec is not None and stmt.name in breakers:
            for leaf in stmt._enum_spec.all_leaf_names:
                assign(f"enumleaf({t.enum_leaf_object_name(stmt.name, leaf)})")
    for variants in scan_each_file(files, variants_in):
        for uid in variants:
            assign(uid)

    return ids
