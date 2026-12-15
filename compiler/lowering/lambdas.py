from __future__ import annotations

import dataclasses
import pyast.rewrite as rw

import pyast.statement as s
import pyast.expression as e

import pyast.resolver as g
import pyast.typespec as t
import pyast.utils as u

from langtools import checked_cast
from parsing.tokenizer import LineRef
from pyast.statement import ImportGroup




__empty_imports = ImportGroup(tuple())


def __create_unique_name(lmd: e.LambdaExpression, path: tuple[str, ...] = ()) -> str:
    # Path-based naming disambiguates lambdas that share a `line_ref` across
    # different monomorphisations.  `generics.py` substitutes type params into
    # a generic function's body without rewriting `line_ref`s, so the same
    # nested-fn declaration ends up in every specialisation at the same
    # source location.  Without the enclosing-statement names mixed in, two
    # specialisations of `fold<T,U>` called with different `U` types collide
    # on `lambda@<hash6>` and the second class overwrites the first.
    prefix = "$".join(path) + "$" if path else ""
    return f"$lambdas::lambda@{prefix}{lmd.line_ref.hash6()}"


def __collect_lambda_paths(stmt: s.Statement) -> dict[LineRef, tuple[str, ...]]:
    """Pre-order walk: record the path (sequence of enclosing
    NamedStatement names) for every LambdaExpression reachable from
    `stmt`.  Used by `__scan_function_and_export_lambdas` to assign a
    monomorphisation-unique class name to every lifted lambda.

    Generic recursion: walk every dataclass field that holds a Statement
    or Expression (or a list/tuple of them).  Only NamedStatement nodes
    extend the path; everything else passes through with the current
    path."""
    paths: dict[LineRef, tuple[str, ...]] = {}

    def walk(node, path: tuple[str, ...]) -> None:
        if isinstance(node, e.LambdaExpression):
            # Only the first occurrence wins.  After monomorphisation a
            # generic statement's lambdas may show up via multiple
            # search_and_replace paths; the first wins as a deterministic
            # tie-break.
            paths.setdefault(node.line_ref, path)
        new_path = path
        if isinstance(node, s.NamedStatement) and node.name:
            new_path = path + (node.name,)
        if not dataclasses.is_dataclass(node):
            return
        # Descend into EVERY dataclass child, not just Statement/Expression.
        # A lambda passed as a call ARGUMENT sits inside a TupleEntryExpression,
        # which is a dataclass but neither a Statement nor an Expression — so a
        # Statement/Expression-only walk never reached it, left its path EMPTY,
        # and every specialisation of a generic function then named that lambda
        # `lambda@<hash6>` with no prefix. They collided onto one class, and the
        # first `T` lowered won: `concat<A>` ran the lambda built for `B`,
        # producing a chain whose vtables matched neither arm of the receiving
        # match — a silent abort. Nested wrappers (arms, tuple entries) must not
        # hide a lambda from its path.
        for f in dataclasses.fields(node):
            child = getattr(node, f.name, None)
            if dataclasses.is_dataclass(child):
                walk(child, new_path)
            elif isinstance(child, (list, tuple)):
                for item in child:
                    if dataclasses.is_dataclass(item):
                        walk(item, new_path)

    walk(stmt, ())
    return paths


def __discover_captures(resolver: g.Resolver, lmd: e.LambdaExpression) -> list[tuple[str, t.TypeSpec]]:
    # Find all variable references and then remove the lambda parameters from the set.
    # Use the outer resolver (not the inner one updated by search_and_replace) so that
    # locally-defined names inside BlockExpression bodies are not mistakenly treated as
    # free variables that need to be captured.
    #
    # GLOBAL-scoped references (top-level functions, top-level lets, lifted
    # lambdas) are accessible by name from any function the lambda is
    # lifted into, so threading them through a closure object is pure
    # overhead.  TRAIT scope still needs capture because trait instances
    # are bound through the enclosing function's `where` clause and that
    # context is lost on lift.
    #
    # LazyExpression nodes are treated as captures of the stub pointer.
    # `lower_lazy_lets` already rewrote every NamedExpression that resolves
    # to a `[lazy]` let into LazyExpression — so by the time we walk a
    # lifted lambda's body, the LazyExpression is the only handle on its
    # stub.  Capture as LazyStubSpec (always generates to DataPointer).
    references: dict[str, t.TypeSpec] = {}
    def check_if_capture(_inner_resolver: g.Resolver, thing):
        if isinstance(thing, e.NamedExpression):
            found = resolver.find_data(thing.name)
            if len(found) == 1 and found[0].scope != g.ResolvedScope.GLOBAL:
                references[thing.name] = found[0].statement.get_type()
        elif isinstance(thing, e.LazyExpression):
            found = resolver.find_data(thing.stub_name)
            if found and len(found) == 1 and found[0].scope != g.ResolvedScope.GLOBAL:
                references[thing.stub_name] = t.LazyStubSpec(thing.line_ref, thing.target_type)
        return thing
    lmd.search_and_replace(resolver, check_if_capture)
    params = set(p.name for p in lmd.parameters.flatten())
    # SORTED BY NAME, not by discovery order. This order becomes the closure
    # class's field order and the order of its construction arguments, so it
    # has to be deterministic — but the order the walk happens to meet the
    # references in means nothing, and pinning the output to it made the
    # generated class depend on the shape of the traversal. The bootstrap
    # accumulates these into an unordered map and sorts here too.
    captures = sorted(((name, xtype)
                       for name, xtype in references.items()
                       if name not in params),
                      key=lambda name_type: name_type[0])
    return captures


def __redirect_references_to_class(xpr: e.Expression, cpt: list[tuple[str, t.TypeSpec]], lmd_line: LineRef, self_ref_names: frozenset[str] = frozenset(), method_nme: str = "", cls_name: str = "") -> e.Expression:
    # `line_ref` is where the rewritten nodes are placed; `lmd_line` identifies the
    # lambda, and so names its captured-`this` field. They are not the same.
    line_ref = xpr.line_ref
    capture_names = {name for name, _ in cpt}
    def redirect_reference(resolver: g.Resolver, thing):
        if isinstance(thing, e.NamedExpression):
            if thing.name in capture_names:
                return e.DotExpression(line_ref, e.NamedExpression(line_ref, "this"),
                                       u.capture_field_name(thing.name, lmd_line))
            elif thing.name in self_ref_names:
                # Self-referential capture: reconstruct the fun_t from `this` rather
                # than reading a captured field (which would be null at creation time).
                return e.DotExpression(line_ref, e.NamedExpression(line_ref, "this"), method_nme)
        elif isinstance(thing, e.LazyExpression) and thing.stub_name in capture_names:
            # Captured stub: route stub access through `this.<stub_name>`
            # on the closure class.  LazyExpression's `captured_class`
            # field flips its generate path from StackVariable/GlobalVariable to
            # ObjectField on `this`.
            return dataclasses.replace(thing, captured_class=cls_name)
        return rw.UNCHANGED
    return rw.resolved(xpr.search_and_replace(g.ResolverRoot([]), redirect_reference), xpr)


def __create_function_from_lambda(lambda_expression: e.LambdaExpression, name: str, expression: e.Expression,
                                  captures: list[tuple[str, t.TypeSpec]]) -> s.FunctionStatement:
    line_ref = lambda_expression.line_ref
    return_type = checked_cast(t.CallableSpec, lambda_expression.return_type).result
    body = e.BlockExpression(line_ref, [], expression)
    # An initialiser keeps the name of the value it computes (lazy_value).
    initialises = lambda_expression.initialises
    attributes: dict[str, e.Expression | None] = (
        {"lazy_value": e.StringExpression(line_ref, initialises)} if initialises is not None else {})
    function = s.FunctionStatement(line_ref, name, __empty_imports, attributes, (), lambda_expression.parameters,
                                   body, return_type)
    return function


def __create_class_from_lambda(lmd: e.LambdaExpression, nme: str, fnc: s.FunctionStatement, cpt: list[tuple[str, t.TypeSpec]]) -> s.ClassStatement|None:
    line_ref = lmd.line_ref
    if cpt:
        fields = [(u.capture_field_name(name, line_ref), xtype) for name, xtype in cpt]
        parameters = [s.LetStatement(line_ref, name, __empty_imports, {}, (), None, xtype) for name, xtype in fields]
        parameter_type = t.TupleSpec(line_ref, [t.TupleEntrySpec(name, xtype) for name, xtype in fields])
        parameter = s.DestructureStatement(line_ref, "_", __empty_imports, {}, (), None, parameter_type, parameters)
        attributes = {"final": e.IntegerExpression(line_ref, 1, 32)}
        xclass = s.ClassStatement(line_ref, nme, __empty_imports, attributes, (), parameter, [fnc], [], False, set(), [])
        return xclass
    else:
        return None


def __create_new_expression(cls: s.ClassStatement|None, fnc: s.FunctionStatement, cpt: list[tuple[str, t.TypeSpec]]) -> e.Expression:
    line_ref = fnc.line_ref

    def _capture_read(name: str, xtype: t.TypeSpec) -> e.Expression:
        # A captured `[lazy]` stub must be read as the raw stub pointer, not
        # forced and not read as its (possibly struct-shaped) value type — the
        # slot holds a DataPointer stub regardless of the let's declared type.
        if isinstance(xtype, t.LazyStubSpec):
            return e.LazyExpression(line_ref, stub_name=name, target_type=xtype.target_type,
                                    stub_only=True)
        return e.NamedExpression(line_ref, name)

    if cpt:
        # Entry name = the closure's field; entry value = a read of the outer
        # binding, which still goes by its own name out here.
        captures = [e.TupleEntryExpression.invented(u.capture_field_name(name, line_ref), _capture_read(name, xtype))
                    for name, xtype in cpt]
        parameters = e.TupleExpression(line_ref, captures)                 # Capture parameters for class constructor
        clstype = t.ClassSpec(line_ref, cls.name)                          # Reference to class type
        newexpression = e.NewExpression(line_ref, clstype, parameters)     # Construct class with captured variables
        dotexpression = e.DotExpression(line_ref, newexpression, fnc.name) # Get function pointer
        return dotexpression
    else:
        return e.NamedExpression(line_ref, fnc.name)


def __scan_function_and_export_lambdas(statement: s.Statement, all_statements_resolver: g.Resolver,
                                        taken_names: set[str]) -> tuple[s.Statement, list[s.Statement]]:
    exported_statements = []
    # Build the path map BEFORE search_and_replace.  search_and_replace
    # clones nodes via `dataclasses.replace`, but `line_ref` is preserved
    # across the clone, so the dict keyed by line_ref still resolves
    # correctly when we receive the clone in `export_if_lambda`.
    lambda_paths = __collect_lambda_paths(statement)

    def export_if_lambda(resolver: g.Resolver, lmd):
        if not isinstance(lmd, e.LambdaExpression):
            return rw.UNCHANGED

        nme = __create_unique_name(lmd, lambda_paths.get(lmd.line_ref, ()))
        # ast_inline can DUPLICATE a lambda within one host; each copy's
        # bindings carry a distinct $inlN rename, so the copies capture
        # differently-named variables and need distinct closure classes —
        # but they share a line_ref, so the first-wins path map mints ONE
        # name: two classes register under it and the New site's find_type
        # sees 2 (codegen abort). Suffix later occurrences deterministically
        # in traversal order; the first occurrence keeps its historic name.
        if nme in taken_names:
            k = 2
            while f"{nme}$dup{k}" in taken_names:
                k += 1
            nme = f"{nme}$dup{k}"
        taken_names.add(nme)
        cpt = __discover_captures(resolver, lmd)

        # Remove self-referential captures: the let that binds this very
        # lambda (letrec). Capturing it stores null (fun_t{0}) at closure
        # creation time. Instead, redirect self-calls to `this.method` which
        # reconstructs {.f=fn, .o=this} on the fly. Known by its value, never
        # by its type: a sibling of the same type is a capture (#196). A
        # deferred-init let is not one: its stub exists before its thunk, so
        # the thunk captures the stub like any other.
        def binds_this_lambda(name: str) -> bool:
            found = resolver.find_data(name)
            binding = found[0].statement
            return (isinstance(binding, s.LetStatement)
                    and not binding.is_deferred_init()
                    and isinstance(binding.default_value, e.LambdaExpression)
                    and binding.default_value.line_ref == lmd.line_ref)
        self_ref_names = frozenset(name for name, _ in cpt if binds_this_lambda(name))
        cpt = [(name, xtype) for name, xtype in cpt if name not in self_ref_names]

        xpr = __redirect_references_to_class(lmd.expression, cpt, lmd.line_ref, self_ref_names, nme, cls_name=nme)
        fnc = __create_function_from_lambda(lmd, nme, xpr, cpt)
        cls = __create_class_from_lambda(lmd, nme, fnc, cpt)
        result = __create_new_expression(cls, fnc, cpt)

        if cls:
            exported_statements.append(cls)
        else:
            exported_statements.append(fnc)
        return result

    # Pass the full statement list as the resolver root so that captured
    # references resolved via `_find_trait_data` can find specialized
    # (post-monomorphisation) trait classes — e.g. `Show$generic$str`.
    # An empty root here was fine pre-monomorphisation when traits stayed
    # generic, but after monomorphisation each `where Show<T>` constraint
    # rewrites to a concrete `Show$generic$<concrete>` and the lookup
    # needs the full statement list to find that class.
    statement = rw.resolved(statement.search_and_replace(all_statements_resolver, export_if_lambda), statement)
    return statement, exported_statements


def __convert_lambdas_to_functions(statements: list[s.Statement],
                                   taken_names: set[str] | None = None) -> list[s.Statement]:
    # Index the collection once; every statement's scan reuses it.
    # `taken_names` spans the nested-lambda recursion so a later round can
    # never re-mint an earlier round's class name.
    if taken_names is None:
        taken_names = set()
    all_statements_resolver = g.ResolverRoot(g.as_statements(statements))
    tmp_result = [__scan_function_and_export_lambdas(stm, all_statements_resolver, taken_names) for stm in statements]
    statements, new_statements = zip(*tmp_result) if tmp_result else ([], [])
    statements = [x for x in statements if x is not None]
    new_statements = [x for lst in new_statements for x in lst]
    if new_statements:
        statements = statements + __convert_lambdas_to_functions(new_statements, taken_names)
    return statements


def convert_lambdas_to_functions(statements: list[s.Statement]) -> list[s.Statement]:
    statements = __convert_lambdas_to_functions(statements)
    return statements
