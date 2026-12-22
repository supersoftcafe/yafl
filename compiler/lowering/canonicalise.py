"""Spell equal code equally, so representation dedup finds more of it.

Dedup (lowering/representation_dedup.py) compares code as written. A
generated object's field names carry the hash of the declaration that made
them (`value@jdhwD4`), so two classes with the same layout never compare equal
— and, since merges cascade, neither does anything that refers to them. This
stage renames each generated object's fields to their position, consistently
in the object, every field access and every static initialiser. Only member
names change in the C; the layout does not. Foreign objects (declared in
yafl.h) keep their names, as do the vtable word `type` and the trailing
`array`, which the IR requires by name.

Runs just before lowering/cleanup.py and dedup. Measured on the port against
dedup alone (with cleanup): -O1 objects 1701 -> 1220; -O3 C 59.5 -> 56.1 MB.
Measured and left out (about zero): canonical evaluation order, commutative
operand order, comparison direction, move sinking, clearing post-async sync
flags, positional names in by-value structs. Off under --profile, like dedup.
"""
from __future__ import annotations

import dataclasses

import codegen.param as p
import codegen.typedecl as t
from codegen.application_files import ApplicationFile, each_file, scan_each_file
from codegen.gen import Application
from codegen.ir import Function, Global, Object


def canonicalise(files: list[ApplicationFile], profile: bool) -> list[ApplicationFile]:
    """See module docstring. Under --profile the program is left as written."""
    if profile:
        return files
    fields = _FieldRenames(files)
    return each_file(files, lambda application: Application(
        functions={name: fields.function(function) for name, function in application.functions.items()},
        objects={name: fields.object(entity) for name, entity in application.objects.items()},
        globals={name: fields.global_(global_) for name, global_ in application.globals.items()}))


# ---------------------------------------------------------------------------
# Object field names by position
# ---------------------------------------------------------------------------

_KEPT_FIELD_NAMES = frozenset({"type", "array"})


class _FieldRenames:
    """Every generated object's field names, each with its position's name:
    each file's found on its own, as a file reads any file's objects."""
    def __init__(self, files: list[ApplicationFile]):
        def renames_in(application: Application) -> dict[str, dict[str, str]]:
            return {name: {field: field if field in _KEPT_FIELD_NAMES else f"$f{index}"
                           for index, (field, _) in enumerate(entity.fields.fields)}
                    for name, entity in application.objects.items() if not entity.is_foreign}

        self.renames: dict[str, dict[str, str]] = {
            name: names for found in scan_each_file(files, renames_in) for name, names in found.items()}

    def object(self, obj: Object) -> Object:
        r = self.renames.get(obj.name)
        if r is None:
            return obj
        return dataclasses.replace(
            obj, fields=t.ImmediateStruct(tuple((r[f], ty) for f, ty in obj.fields.fields)),
            length_field=obj.length_field and r[obj.length_field],
            capacity_field=obj.capacity_field and r[obj.capacity_field])

    def function(self, fn: Function) -> Function:
        ops = tuple(op.replace_params(self.access) for op in fn.ops)
        return fn if ops == fn.ops else dataclasses.replace(fn, ops=ops)

    def global_(self, gv: Global) -> Global:
        if gv.init is None:
            return gv
        init = gv.init.replace_params(self.access)
        r = self.renames.get(gv.object_name) if gv.object_name else None
        if r is not None and isinstance(init, p.NewStruct):
            init = p.NewStruct(tuple((r.get(n, n), v) for n, v in init.values))
        return gv if init == gv.init else dataclasses.replace(gv, init=init)

    def access(self, x: p.RValue) -> p.RValue:
        if isinstance(x, (p.ObjectField, p.ArrayElement, p.FieldOffset)):
            r = self.renames.get(x.object_name)
            if r is not None:
                if isinstance(x, p.ArrayElement):
                    return dataclasses.replace(x, field=r.get(x.field, x.field),
                                               length_field=r.get(x.length_field, x.length_field))
                return dataclasses.replace(x, field=r.get(x.field, x.field))
        return x
