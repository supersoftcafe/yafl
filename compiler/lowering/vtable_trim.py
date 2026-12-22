"""Drop vtable entries whose slot no surviving virtual call dispatches.

After devirtualisation, a single-implementation slot is only ever called
directly; its vtable entry is dead weight — in a whole-program build
nothing can dispatch it later — yet it still counts as a function
reference, so trim keeps the function after the inliner has taken every
direct call of it. Dropping the entry lets trim remove it.
Instance/`implements` checks are untouched (they use implements_array,
not the function table)."""
from __future__ import annotations

import dataclasses

from codegen.application_files import ApplicationFile, each_file, scan_each_file_to_set
from codegen.gen import Application
from codegen.param import VirtualFunction


def trim_unused_vtable_slots(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """See module docstring."""
    def dispatched_in(application: Application) -> set[str]:
        """The slots a file's virtual calls name."""
        params = [param for function in application.functions.values() for op in function.ops
                  for param in op.all_params()]
        inits = [global_.init for global_ in application.globals.values() if global_.init is not None]
        return {part.name for value in params + inits for part in value.flatten() if isinstance(part, VirtualFunction)}

    used = scan_each_file_to_set(files, dispatched_in)

    def trimmed(application: Application) -> Application:
        return dataclasses.replace(application, objects={
            name: dataclasses.replace(entity, functions=tuple(slot for slot in entity.functions if slot[0] in used))
            for name, entity in application.objects.items()})

    return each_file(files, trimmed)
