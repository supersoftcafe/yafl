"""Resolve relocation before touching a [pinnable] object's fields.

An ordinary immutable object needs no read barrier: every copy of one holds
the same bytes for ever, which is precisely why a field access is a plain
`->` with nothing around it. A [pinnable] object is immutable EXCEPT inside a
late pin, and that write lands on the live copy alone — so a pointer taken
before a relocation reads the pre-write bytes.

Cross-thread that would be tolerable: a reader that has not yet seen another
thread's publication is indistinguishable from one that ran a moment earlier,
and no ordering was promised. Within ONE thread it is not. A walk that reads
a field, and later reads the same field of the same logical object through a
pointer it was already holding, must not get two different answers — no
caller can defend against that, and it is exactly the inconsistency the
memoize contract exists to rule out.

So every access to a [pinnable] class's fields resolves first: the access's
pointer is wrapped in `object_resolve`, which emits as an ordinary call
around whatever expression the pointer already was.

ONE PLACE ON PURPOSE. There are forty-odd sites that build an ObjectField,
most of them for compiler-internal classes (lazy stubs, task frames, union
representations) that are never [pinnable]. Wrapping at those sites would
mean auditing every one and re-auditing whenever a new one appears, and a
missed site is a silent stale read rather than a compile error. Rewriting
here — over every ObjectField in the finished program, keyed on the object
registry — cannot miss one.

Wrapping the POINTER rather than flagging the access is deliberate: it needs
no new field on ObjectField, so neither compiler has to touch its forty-odd
positional construction sites, and emission stays untouched.

Runs late, after every pass that can introduce an ObjectField, and after
stack promotion (which deletes accesses to non-escaping objects: those need
no resolve, having never been shared, and a [pinnable] object cannot be
promoted anyway — pinning one means passing it to the publish primitive, and
any call argument escapes).
"""
from __future__ import annotations

import dataclasses

import codegen.typedecl as t
from codegen.application_files import ApplicationFile, each_function, scan_each_file_to_set
from codegen.param import ArrayElement, NewStruct, ObjectField, RValue, RuntimeInvoke


def resolve_pinnable_reads(files: list[ApplicationFile]) -> list[ApplicationFile]:
    pinnable = scan_each_file_to_set(files, lambda application: {
        name for name, entity in application.objects.items() if entity.is_pinnable})
    if not pinnable:
        return files

    def already_resolved(pointer: RValue) -> bool:
        return (isinstance(pointer, RuntimeInvoke)
                and pointer.function == "object_resolve")

    def wrap(pointer: RValue) -> RValue:
        return RuntimeInvoke("object_resolve",
                             NewStruct((("o", pointer),)),
                             t.DataPointer())

    def rewrite(p: RValue) -> RValue:
        # A FRESH store needs no resolve: the object was allocated moments ago
        # on a thread-private page, straight-line before this store, so it
        # cannot have been relocated yet. The only other exemption is a
        # pointer that is ALREADY an object_resolve wrap (idempotency) —
        # exempting any RuntimeInvoke would silently omit the barrier if a
        # runtime call ever returned a pinnable pointer, and an extra resolve
        # is merely redundant while a missing one is a stale read.
        if (isinstance(p, ObjectField) and p.object_name in pinnable
                and not p.fresh
                and not already_resolved(p.pointer)):
            return dataclasses.replace(p, pointer=wrap(p.pointer))
        # A [pinnable] ARRAY class's element read (`a[i]`): the base pointer
        # resolves for the same reason — the elements and the sealed length
        # are late-pin written, so a stale base reads pre-write slots.
        if (isinstance(p, ArrayElement) and p.object_name in pinnable
                and not already_resolved(p.pointer)):
            return dataclasses.replace(p, pointer=wrap(p.pointer))
        return p

    return each_function(files, lambda function: dataclasses.replace(
        function, ops=tuple(op.replace_params(rewrite) for op in function.ops)))
