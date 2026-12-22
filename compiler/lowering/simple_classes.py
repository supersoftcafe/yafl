"""Lower "simple" classes to flat structs + free functions.

A class qualifies as simple if it:
  - is not an interface
  - has no inheritance (implements list is empty)
  - has at most 4 fields
  - is not used as a base class by any other class
  - has no method references used standalone (i.e. every DotExpression referring to
    one of its methods is immediately called as a CallExpression)

Qualifying classes are replaced throughout the AST:
  - ClassSpec(name)  →  TupleSpec(fields)
  - NewExpression(TupleSpec, params)  →  params   (constructor becomes bare tuple)
  - CallExpression(NamedExpression(cls_name), args)  →  args  (constructor call → flat tuple)
  - b.method(args)   →  ClassName__method(b, args)  (method dispatch becomes a free-function call)

Each method is lifted to a top-level FunctionStatement whose first explicit parameter is
"$this: TupleSpec(fields)".  The ClassStatement itself is dropped.
"""
from __future__ import annotations

import dataclasses
import pyast.rewrite as rw
from collections import Counter

import pyast.statement as s
import pyast.expression as e
import pyast.typespec as t
import pyast.resolver as g
from pyast.source_files import (SourceFile, each_file, each_file_with, program_statements, root_resolver_of_files,
                                scan_each_file)

from langtools import checked_cast
from pyast.statement import ImportGroup

__empty_imports = ImportGroup(tuple())

def __is_simple_class(
        cls: s.ClassStatement,
        base_class_names: set[str]) -> bool:
    # The declaration's own half first (ClassStatement.never_flattens), then
    # the program's.
    return not cls.never_flattens() and cls.name not in base_class_names


def __lift_method(
        cls_name: str,
        tuple_spec: t.TupleSpec,
        method: s.FunctionStatement) -> s.FunctionStatement:
    """Create a free function equivalent for one class method.

    The lifted function is identical to the original except:
      - its name is  cls_name + "__" + method.name
      - a "$this: tuple_spec" LetStatement is prepended to the parameter list
      - every "this" NamedExpression in the body is renamed to "$this"
    """
    line_ref = method.line_ref

    def rename_this(_, thing):
        if isinstance(thing, e.NamedExpression) and thing.name == "this":
            return dataclasses.replace(thing, name="$this")
        return rw.UNCHANGED

    new_body = rw.resolved(method.body.search_and_replace(g.ResolverRoot([]), rename_this), method.body) if method.body is not None else None

    this_let = s.LetStatement(line_ref, "$this", __empty_imports, {}, (), None, tuple_spec)
    new_targets = [this_let] + list(method.parameters.targets)
    new_params = dataclasses.replace(method.parameters, targets=new_targets)

    return dataclasses.replace(
        method,
        name=f"{cls_name}__{method.name}",
        parameters=new_params,
        body=new_body,
    )


def __find_simple_classes(
        statements: list[s.Statement]) -> tuple[dict[str, s.ClassStatement], set[str]]:
    """Return (simple_classes, base_class_names) from the statement list.

    simple_classes maps class name → ClassStatement for all initially qualifying classes
    (field-count, interface, and inheritance checks only; DotExpression scan is separate).
    base_class_names is the set of class names that appear as a parent of another class.
    """
    all_classes: dict[str, s.ClassStatement] = {
        stmt.name: stmt
        for stmt in statements
        if isinstance(stmt, s.ClassStatement)
    }

    base_class_names: set[str] = set()
    for cls in all_classes.values():
        for parent in (cls._all_parents or set()):
            if isinstance(parent, t.ClassSpec):
                base_class_names.add(parent.name)

    simple_classes = {
        name: cls
        for name, cls in all_classes.items()
        if __is_simple_class(cls, base_class_names)
    }
    return __prune_recursive(simple_classes), base_class_names


def __prune_recursive(
        simple_classes: dict[str, s.ClassStatement]) -> dict[str, s.ClassStatement]:
    """Drop candidates that reach themselves through candidate field types.

    A recursive class (directly, `class W(next: W|None)`, or mutually through
    other candidates) cannot collapse to a finite flat struct: the nested-field
    fixpoint would inline the class into its own spec forever (it previously
    diverged — RecursionError at -O0, unbounded memory at -O2). Such classes
    stay ordinary heap classes. Removing nodes cannot create new cycles, so a
    single pass suffices.
    """
    def referenced(cls: s.ClassStatement) -> set[str]:
        names: set[str] = set()
        def visit(_, thing):
            if isinstance(thing, (t.ClassSpec, t.NamedSpec)) and thing.name in simple_classes:
                names.add(thing.name)
            return rw.UNCHANGED
        for f in cls.parameters.flatten():
            if f.declared_type is not None:
                f.declared_type.search_and_replace(None, visit)
        return names

    edges = {name: referenced(cls) for name, cls in simple_classes.items()}

    def reaches_self(start: str) -> bool:
        seen: set[str] = set()
        stack = list(edges[start])
        while stack:
            n = stack.pop()
            if n == start:
                return True
            if n in seen:
                continue
            seen.add(n)
            stack.extend(edges.get(n, ()))
        return False

    return {name: cls for name, cls in simple_classes.items() if not reaches_self(name)}


def __build_tuple_specs(
        simple_classes: dict[str, s.ClassStatement]) -> dict[str, t.TupleSpec]:
    """Build the initial TupleSpec for each simple class from its field list."""
    result: dict[str, t.TupleSpec] = {}
    for name, cls in simple_classes.items():
        fields = cls.parameters.flatten()
        entries = [t.TupleEntrySpec(None, f.declared_type, None) for f in fields]
        result[name] = t.TupleSpec(cls.line_ref, entries)
    return result


def __lower_nested_field_types(
        simple_classes: dict[str, s.ClassStatement],
        simple_tuple_specs: dict[str, t.TupleSpec],
        resolver: g.Resolver) -> dict[str, t.TupleSpec]:
    """Fixpoint: replace ClassSpec(A) → TupleSpec(A) inside each TupleSpec's field types.

    Ensures nested simple classes are represented as flat structs rather than
    heap-pointer DataPointer fields.  Returns an updated simple_tuple_specs dict.
    """
    def _replace(_, thing):
        if isinstance(thing, t.ClassSpec) and thing.name in simple_classes:
            return simple_tuple_specs[thing.name]
        return thing

    specs = dict(simple_tuple_specs)
    changed = True
    while changed:
        changed = False
        for name in list(specs.keys()):
            new_spec = specs[name].search_and_replace(resolver, _replace)
            if new_spec != specs[name]:
                specs[name] = new_spec
                changed = True
    return specs


def __exclude_standalone_method_refs(
        simple_classes: dict[str, s.ClassStatement],
        simple_tuple_specs: dict[str, t.TupleSpec],
        files: list[SourceFile],
        resolver: g.Resolver,
) -> tuple[dict[str, s.ClassStatement], dict[str, t.TupleSpec]]:
    """Remove classes that have any standalone (uncalled) method DotExpression.

    Counts all method DotExpression occurrences (all_dot) vs those immediately used
    as CallExpression.function (called_dot), each file's on its own.  If all_dot >
    called_dot for a class, a method reference escapes as a function pointer and
    the class cannot be lowered.
    """
    def dots_in(statements: list[s.Statement]) -> tuple[Counter[str], Counter[str]]:
        """One file's (all_dot, called_dot) counts, by class."""
        all_dot: Counter[str] = Counter()
        called_dot: Counter[str] = Counter()

        def owner_of(dot: e.DotExpression, scope: g.Resolver) -> str | None:
            """The simple class whose method `dot` names, if it names one."""
            base_type = dot.base.get_type(scope)
            if not isinstance(base_type, t.ClassSpec) or base_type.name not in simple_classes:
                return None
            is_method = any(isinstance(member, s.FunctionStatement) and member.name == dot.name
                            for member in simple_classes[base_type.name].statements)
            return base_type.name if is_method else None

        def _dot_scan(scope: g.Resolver, thing):
            if isinstance(thing, e.DotExpression):
                dot, counts = thing, all_dot
            elif isinstance(thing, e.CallExpression) and isinstance(thing.function, e.DotExpression):
                dot, counts = thing.function, called_dot
            else:
                return rw.UNCHANGED
            owner = owner_of(dot, scope)
            if owner is not None:
                counts[owner] += 1
            return rw.UNCHANGED

        for statement in statements:
            statement.search_and_replace(resolver, _dot_scan)
        return all_dot, called_dot

    counts = scan_each_file(files, dots_in)
    all_dot = sum((found for found, _called in counts), Counter())
    called_dot = sum((called for _found, called in counts), Counter())
    kept_classes = {name: declaration for name, declaration in simple_classes.items()
                    if all_dot[name] <= called_dot[name]}
    kept_specs = {name: tuple_spec for name, tuple_spec in simple_tuple_specs.items()
                  if name in kept_classes}
    return kept_classes, kept_specs


def __exclude_union_collisions(
        simple_classes: dict[str, s.ClassStatement],
        simple_tuple_specs: dict[str, t.TupleSpec],
        files: list[SourceFile],
        resolver: g.Resolver,
) -> tuple[dict[str, s.ClassStatement], dict[str, t.TupleSpec]]:
    """Remove classes whose flattening would collapse a union's nominal variants.

    A simple class flattens to its field tuple — a purely structural spec. Two
    nominally distinct classes with the same field shape (`Cat(name: String)`,
    `Dog(name: String)`) therefore flatten to the SAME spec: same unique id,
    same discriminator tag. If they meet as members of one union, coercion and
    match dispatch can no longer tell them apart — the checker approved nominal
    semantics that flattening would silently destroy. Any simple class whose
    flattened spec would equal another member of a union it appears in (be that
    another flattened class, or a genuine tuple of the same shape) must stay a
    heap class.

    Exclusion changes the flattened spec of classes whose fields reference the
    excluded class, which can resolve or expose further collisions — so iterate
    to a fixpoint. Exclusions only grow, so this terminates.
    """
    def unions_in(statements: list[s.Statement]) -> list[t.CombinationSpec]:
        found: list[t.CombinationSpec] = []

        def _collect(_, thing):
            if isinstance(thing, t.CombinationSpec):
                found.append(thing)
            return rw.UNCHANGED

        for statement in statements:
            statement.search_and_replace(resolver, _collect)
        return found

    unions = [union for found in scan_each_file(files, unions_in) for union in found]
    classes = dict(simple_classes)
    specs = dict(simple_tuple_specs)
    changed = True
    while changed:
        changed = False
        colliding: set[str] = set()
        for union in unions:
            mapped: list[tuple[str | None, str | None]] = []
            for member in union.repr_members():
                if isinstance(member, (t.ClassSpec, t.NamedSpec)) and member.name in classes:
                    mapped.append((member.name, specs[member.name].as_unique_id_str()))
                else:
                    mapped.append((None, member.as_unique_id_str()))
            counts = Counter(uid for _, uid in mapped if uid is not None)
            colliding |= {name for name, uid in mapped
                          if name is not None and uid is not None and counts[uid] > 1}
        if colliding:
            classes = {n: c for n, c in classes.items() if n not in colliding}
            specs = __lower_nested_field_types(
                classes, __build_tuple_specs(classes), resolver)
            changed = True
    return classes, specs


def __flatten_class_rule(
        simple_classes: dict[str, s.ClassStatement],
        simple_tuple_specs: dict[str, t.TupleSpec],
):
    """The leaf rewrite for simple-class lowering: a qualifying class's ClassSpec
    becomes its flat field tuple. Handed to EnumSpec.replace_in_all_fields, which
    adds the structural descent and nested-enum recursion, so a class buried in
    an enum field (inside a union or tuple, at any depth) flattens too. Shared by
    both rewrite sites (the main pass and the complex-enum post-pass)."""
    def rule(_: g.Resolver, thing):
        if isinstance(thing, t.ClassSpec) and thing.name in simple_classes:
            return simple_tuple_specs[thing.name]
        return thing
    return rule


def __method_owners(simple_classes: dict[str, s.ClassStatement]) -> dict[str, str]:
    """Method name → the simple class that declares it.

    Names are unique: each is minted as `name@<hash6>` from its own source
    position, so two classes spelling a method the same way still hold distinct
    names. A name that somehow IS shared is dropped rather than guessed at."""
    owners: dict[str, str] = {}
    shared: set[str] = set()
    for cls_name, cls in simple_classes.items():
        for member in cls.statements:
            if isinstance(member, s.FunctionStatement):
                if member.name in owners and owners[member.name] != cls_name:
                    shared.add(member.name)
                owners[member.name] = cls_name
    return {name: owner for name, owner in owners.items() if name not in shared}


def __fields_by_position(
        statements: list[s.Statement],
        simple_classes: dict[str, s.ClassStatement],
        resolver: g.Resolver) -> list[s.Statement]:
    """Every read of a simple class's field takes the field's POSITION in the
    struct the class becomes — the struct has no field names, and code
    generation reads a field of it by position alone. A walk of its own,
    BEFORE anything is flattened: the read's base still has its class type,
    whatever expression it is."""
    positions = {name: {f.name: i for i, f in enumerate(cls.parameters.flatten())}
                 for name, cls in simple_classes.items()}

    def positioned(resolver_: g.Resolver, thing):
        if isinstance(thing, e.DotExpression) and thing.index is None:
            base_type = thing.base.get_type(resolver_)
            if isinstance(base_type, t.ClassSpec):
                index = positions.get(base_type.name, {}).get(thing.name)
                if index is not None:
                    return dataclasses.replace(thing, index=index)
        return rw.UNCHANGED

    return [rw.resolved(statement.search_and_replace(resolver, positioned), statement) for statement in statements]


def __build_replace_fn(
        simple_classes: dict[str, s.ClassStatement],
        simple_tuple_specs: dict[str, t.TupleSpec],
        tuple_id_to_class: dict[str, str],
        method_owners: dict[str, str],
        fields_of=None,
):
    """Return the AST replace function that rewrites all simple-class references."""
    flatten_rule = __flatten_class_rule(simple_classes, simple_tuple_specs)

    def replace_fn(resolver_: g.Resolver, thing):
        # ClassSpec → TupleSpec
        if isinstance(thing, t.ClassSpec) and thing.name in simple_classes:
            return simple_tuple_specs[thing.name]

        # EnumSpec: rewrite simple-class references buried in all_fields, which
        # search_and_replace skips (its cycle guard for self-referential enums).
        # Doing it here keeps codegen's field-access types as TupleSpec, not
        # ClassSpec, so ConvertExpression conversion matches the updated struct fields.
        # EnumSpec: nothing to do — fields are DERIVED from statements,
        # and every nested spec position in a statement is visited
        # directly by this same walk.

        # NewExpression whose type was already converted to TupleSpec → just the params
        if isinstance(thing, e.NewExpression) and isinstance(thing.type, t.TupleSpec):
            return thing.parameter

        # Constructor calls: CallExpression(NamedExpression(cls_name), arguments) → flat tuple
        if isinstance(thing, e.CallExpression) and isinstance(thing.function, e.NamedExpression):
            cls_name = thing.function.name
            if cls_name in simple_classes:
                return thing.parameter

        # Method calls: CallExpression(DotExpression(base, method), arguments)
        if isinstance(thing, e.CallExpression) and isinstance(thing.function, e.DotExpression):
            dot = thing.function
            base_type = dot.base.get_type(resolver_)
            cls_name = None
            if isinstance(base_type, t.ClassSpec) and base_type.name in simple_classes:
                cls_name = base_type.name
            elif isinstance(base_type, t.TupleSpec):
                # The receiver is already flattened, so recover its class from
                # the METHOD, not the shape: a tuple's unique id is built from
                # field TYPES alone, so `Alpha(a: Int)` and `Beta(b: Int)` share
                # one and the shape map holds only whichever came last. The
                # shape map still answers if a method name is somehow shared.
                uid = base_type.as_unique_id_str()
                cls_name = (method_owners.get(dot.name)
                            or (tuple_id_to_class.get(uid) if uid else None))

            if cls_name is not None:
                cls = simple_classes[cls_name]
                method_names = {
                    m.name
                    for m in cls.statements
                    if isinstance(m, s.FunctionStatement)
                }
                if dot.name in method_names:
                    func_name = f"{cls_name}__{dot.name}"
                    line_ref = thing.line_ref
                    arguments = checked_cast(e.TupleExpression, thing.parameter).expressions
                    new_args = e.TupleExpression(
                        line_ref,
                        [e.TupleEntryExpression.invented(None, dot.base)] + list(arguments),
                    )
                    return e.CallExpression(line_ref, e.NamedExpression(line_ref, func_name), new_args)

        return rw.UNCHANGED

    return replace_fn


def lower_simple_classes(files: list[SourceFile]) -> list[SourceFile]:
    """Across the program, since whether a class is simple depends on every
    use of it. Each file's simple classes become tuples, their methods lifted
    to the end of that file."""
    # NOTE (all_fields removal, phase B): this pass's walks stay on STORED
    # fields until the removal commit — its FIXPOINT machinery compares
    # stored state for convergence, and a mixed stored/derived regime
    # defeats the identity short-circuits (caught by the dense-enum-graph
    # scaling canary at 150s CPU). Fixpoint-coupled walkers convert
    # ATOMICALLY when the stored field dies.
    resolver = root_resolver_of_files(files)

    simple_classes, _ = __find_simple_classes(program_statements(files))
    if not simple_classes:
        return files

    simple_tuple_specs = __build_tuple_specs(simple_classes)
    simple_tuple_specs = __lower_nested_field_types(simple_classes, simple_tuple_specs, resolver)

    simple_classes, simple_tuple_specs = __exclude_standalone_method_refs(
        simple_classes, simple_tuple_specs, files, resolver)
    if not simple_classes:
        return files

    simple_classes, simple_tuple_specs = __exclude_union_collisions(
        simple_classes, simple_tuple_specs, files, resolver)
    if not simple_classes:
        return files

    files = each_file(files, lambda file_statements: __fields_by_position(file_statements, simple_classes, resolver))
    by_name = {statement.name: statement for statement in program_statements(files)
               if isinstance(statement, s.ClassStatement)}
    simple_classes = {name: by_name[name] for name in simple_classes}

    tuple_id_to_class: dict[str, str] = {
        v.as_unique_id_str(): k
        for k, v in simple_tuple_specs.items()
        if v.as_unique_id_str() is not None
    }

    replace_fn = __build_replace_fn(simple_classes, simple_tuple_specs, tuple_id_to_class,
                                    __method_owners(simple_classes))

    # Lift each method to a top-level free function, at the end of its
    # class's file, in the order the classes are declared there.
    def lifted_in(file_statements: list[s.Statement]) -> list[s.Statement]:
        return [__lift_method(declaration.name, simple_tuple_specs[declaration.name], method)
                for declaration in file_statements
                if isinstance(declaration, s.ClassStatement) and declaration.name in simple_classes
                for method in simple_classes[declaration.name].statements
                if isinstance(method, s.FunctionStatement)]

    lifted_by_file = [lifted_in(file.statements) for file in files]

    # The rewrite must resolve the type of a receiver that is *itself* a lifted
    # method call — e.g. the chained `a.m().n()`, where rewriting `.n` needs the
    # type of the already-rewritten `a.m()` (now `Cls__m(...)`). So the resolver
    # used for the rewrite must know the lifted free functions. They still carry
    # their pre-rewrite ClassSpec return types here, which is exactly what the
    # method-call rewrite matches on to recognise the next call in the chain.
    # Each file's are its own, after its statements.
    rewrite_resolver = root_resolver_of_files(each_file_with(
        files, lifted_by_file, lambda file, methods: dataclasses.replace(file, statements=file.statements + methods)))

    # Rewrite all non-simple-class statements, then the lifted methods
    def rewritten(file: SourceFile, lifted_methods: list[s.Statement]) -> SourceFile:
        kept = [rw.resolved(statement.search_and_replace(rewrite_resolver, replace_fn), statement)
                for statement in file.statements
                if not (isinstance(statement, s.ClassStatement) and statement.name in simple_classes)]
        lifted_final = [rw.resolved(lifted.search_and_replace(rewrite_resolver, replace_fn), lifted)
                        for lifted in lifted_methods]
        return dataclasses.replace(file, statements=kept + lifted_final)

    # EnumSpec.search_and_replace skips all_fields to avoid infinite recursion
    # on self-referential enums; the main pass above therefore leaves stale
    # ClassSpec entries in complex enums' all_fields.  Fix them now so that the
    # C struct fields match the flat-struct types used elsewhere.
    return each_file_with(files, lifted_by_file, rewritten)
