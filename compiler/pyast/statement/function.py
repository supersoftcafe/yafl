"""FunctionStatement: signature resolution, parameter and return-type
inference from the body, and function codegen.
"""
from __future__ import annotations

from functools import reduce
from collections.abc import Sequence
from typing import Callable, ClassVar, Iterable, Any
from dataclasses import dataclass, field
import dataclasses
import pyast.rewrite as rw

from langtools import checked_cast
from parsing.tokenizer import LineRef
from parsing.parselib import Error

import codegen.ops as cg_o
import codegen.typedecl as cg_t
import codegen.ir as cg_ir

import pyast.resolver as g
import pyast.expression as e
import pyast.typespec as t
import pyast.hints as h

import pyast.utils as u

from pyast.statement.base import Statement, NamedStatement, DataStatement, ImportGroup
from pyast.statement.lets import LetStatement, DestructureStatement


def inferred_params(prms: DestructureStatement, hints: h.Hints,
                    resolver: g.Resolver) -> DestructureStatement:
    """Type each un-annotated parameter from its hints. The inferred type is
    re-read every pass and may change; nothing is read while a name in the
    body has not resolved. A declared type always stands.

    Nor is anything read while a use's type is still a name: that use is
    evidence not yet known, and deciding from the uses that happen to be
    known is a guess. `ring(x) + heavy(x)` once typed x a Rock from heavy
    alone, ring's Circle still a name, and kept it once the two were found to
    disagree (#136: a program converged above a settled stdlib reached that
    pass). Decided only on certain evidence, a type stands when a later
    verdict finds none: the uses that then disagree were shaped by the type
    itself (a conversion now wraps the argument), and unsetting it would
    only bring the first answer back next pass."""
    if h.UNSETTLED in hints:
        return prms

    def infer(tgt: LetStatement) -> LetStatement:
        if isinstance(tgt, DestructureStatement) or (tgt.declared_type is not None and not tgt.type_inferred):
            return tgt
        uses = hints.get(tgt.name, ())
        if any(t.contains_named_spec(use.spec) for use in uses):
            return tgt
        fresh = h.verdict(uses, resolver).type
        if fresh is None:
            return tgt
        return dataclasses.replace(tgt, declared_type=fresh, type_inferred=True)
    return dataclasses.replace(prms, targets=[infer(tgt) for tgt in prms.targets])



TEST_ATTRIBUTE_SHAPE = ('[test] takes an optional description and an optional expected stdout: '
                        '[test("description", stdout = "expected output")]')


def test_attribute_parts(arg) -> "tuple[str, str | None] | None":
    """`[test]`'s argument as (description, expected stdout), or None when it
    is not one of `[test]`, `[test("d")]`, `[test("d", stdout = "s")]`,
    `[test(stdout = "s")]` — the description unnamed and first, every value a
    string literal. Mirrored by the port's testAttrParts."""
    if arg is None:
        return "", None
    if not isinstance(arg, e.TupleExpression):
        return None
    entries = list(arg.expressions)
    description, stdout = "", None
    if entries and not entries[0].name:
        if not isinstance(entries[0].value, e.StringExpression):
            return None
        description = entries[0].value.value
        entries = entries[1:]
    if len(entries) > 1:
        return None
    if entries:
        named = entries[0]
        if named.name != "stdout" or named.spread or not isinstance(named.value, e.StringExpression):
            return None
        stdout = named.value.value
    return description, stdout

@dataclass
class FunctionStatement(DataStatement):
    _KNOWN_ATTRIBUTES: ClassVar[frozenset[str]] = frozenset({
        "foreign", "impure", "sync", "tail", "terminal", "inline",
        "hashed", "refeq", "linear", "lazy", "final", "future", "pinnable",
        "test",
    })

    parameters: DestructureStatement
    body: e.Expression | None
    return_type: t.TypeSpec|None = None
    # An inner (nested) function carries NO `where` — no explicit trait_params
    # and no implicit in-scope wheres. It inherits its owner's trait scope
    # lexically; only a top-level function establishes one. Set when the function
    # is parsed inside a body, and cleared (with the owner's traits copied on)
    # if it is later hoisted to top level.
    is_nested: bool = False
    # False when this function is declared anywhere other than top level — in a
    # block, or as a class / instance member. Set by whoever declares it; only a
    # global function may carry type parameters or a `where`, and this is what
    # `check` asks. Excluded from equality: it is position, not program identity.
    is_global: bool = dataclasses.field(default=True, compare=False)
    # True once inference has FILLED an undeclared return type. A declared
    # return is fixed (its holes fill by refinement); an inferred one is the
    # JOIN of the body and must be free to WIDEN as late-resolving branches
    # appear (`A`, then `A|None`) — a distinction the stored type alone, once
    # concrete, can no longer make. Excluded from equality/hash: it is provenance
    # metadata, not identity (two functions equal but for it are the same
    # function, so monomorphisation must not split on it).
    return_inferred: bool = dataclasses.field(default=False, compare=False)
    # How many `$inl` suffixes AST inlining has made in this function's body, so
    # the next continues from there: the suffixes are unique within the
    # function, which is all they need be (every name built from an inlined
    # local carries the enclosing function's name), and no function waits on
    # another to learn its next one. Bookkeeping, not identity.
    inline_suffixes: int = dataclasses.field(default=0, compare=False)

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        nested_resolver = self.__body_resolver(resolver)
        return rw.rewrite(self, replace, nested_resolver,
            parameters=self.parameters.search_and_replace(resolver, replace),
            body=rw.opt(self.body, nested_resolver, replace),
            return_type=rw.opt(self.return_type, resolver, replace),
            trait_params=rw.seq(self.trait_params, resolver, replace))

    def get_type(self) -> t.TypeSpec|None:
        return t.CallableSpec(self.line_ref, self.parameters.get_type(), self.return_type)

    def __find_locals(self) -> Callable[[str],list[g.Resolved[DataStatement]]]:
        # Parameters only — the function body adds no trait scope of its own. A
        # top-level function's trait scope is established by __stmt_scope_resolver
        # (via _initialiser_resolver); an inner function has none, inheriting its
        # owner's lexically (only locals shadow, so nothing is duplicated).
        def finder(query: str) -> list[g.Resolved[DataStatement]]:
            return [g.Resolved(let.name, let, g.ResolvedScope.LOCAL)
                    for let in self.parameters.flatten()
                    if g.name_matches(let.name, query)]
        return finder

    def __body_resolver(self, resolver: g.Resolver) -> g.Resolver:
        """Body resolver over `resolver` (which already carries this function's
        generic type params where relevant). A TOP-LEVEL function establishes
        the trait / operator scope here — JOINed, so a free operator coexists
        with the built-in of the same name; an INNER function adds none (it has
        no `where`), inheriting its owner's lexically. Parameters shadow on top."""
        if not self.is_nested:
            resolver = g.ResolverTraitData(resolver, self._find_trait_data)
        return g.ResolverData(resolver, self.__find_locals())

    def body_scope(self, resolver: g.Resolver) -> g.Resolver:
        """The scope this function's BODY sees, built from the scope its
        DECLARATION sees: the generic type params, the trait scope (top level
        only) and the parameters. `compile` and `check` wrap the type params
        themselves — they compile the signature in that scope too — and go
        straight to the inner half; everyone else starts here."""
        return self.__body_resolver(self._generic_scope(resolver))

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[FunctionStatement | None, list[Statement], h.Hints]:
        resolver = self._generic_scope(resolver)
        rettype, rettype_glb = self.return_type.compile(resolver) if self.return_type else (None, [])
        prms, prms_glb, _ = self.parameters.compile(resolver, None)
        trts, trts_glb = u.flatten_lists(tp.compile(resolver) for tp in self.trait_params)

        body_resolver = self.__body_resolver(resolver)
        declared = self.return_type is not None and not self.return_inferred
        new_inferred = self.return_inferred
        if self.body is not None:
            # The inferred return is fed back as the body's expected type each
            # pass — a generic combinator body grounds off it. It does NOT pin a
            # widening union: a match/branch's get_type is the JOIN of its arms'
            # own types, independent of the expected slot.
            new_body, body_glb, body_hints = self.body.compile(body_resolver, self.return_type)
            prms = inferred_params(prms, body_hints, body_resolver)
            # As for the parameters: a body that cannot say all it will yet
            # (a name in it did not resolve this pass) leaves the return as it
            # is — its type now is only the part that resolved, and
            # refinement only ever widens, so storing it would latch.
            if h.UNSETTLED in body_hints:
                pass
            elif declared:
                rettype = t.refine(rettype, resolver, lambda: new_body.get_type(body_resolver))
            else:
                # An undeclared return converges on the body's type and must be
                # free to WIDEN as a match/branch body broadens (`A`, then
                # `A|None`) — the shared receiver-convergence step.
                new_inferred = True
                rettype = t.refine_widening(rettype, resolver,
                                            lambda: new_body.get_type(body_resolver))
        else:
            new_body, body_glb, body_hints = None, [], {}

        globals = body_glb + rettype_glb + prms_glb + trts_glb
        new_self = dataclasses.replace(self, trait_params=tuple(trts), parameters=prms, body=new_body,
                                       return_type=rettype, return_inferred=new_inferred)
        own = {let.name for let in self.parameters.flatten()}
        placeholders = {tp.name for tp in self.type_params}
        return new_self, globals, h.without(body_hints, own, placeholders)

    def inline_mode(self) -> cg_ir.InlineMode | None:
        """The `[inline]` attribute: AUTO unmarked, EARLY for `[inline]`, ALWAYS
        for `[inline(always)]`, NEVER for `[inline(never)]` — and None for any
        other argument, which check() reports."""
        if "inline" not in self.attributes:
            return cg_ir.InlineMode.AUTO
        arg = self.attributes["inline"]
        if arg is None:
            return cg_ir.InlineMode.EARLY
        if not (isinstance(arg, e.TupleExpression) and len(arg.expressions) == 1):
            return None
        entry = arg.expressions[0]
        word = entry.value
        if (entry.name is not None or entry.spread
                or not isinstance(word, e.NamedExpression) or word.type_params):
            return None
        return {"always": cg_ir.InlineMode.ALWAYS, "never": cg_ir.InlineMode.NEVER}.get(word.name)

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list[Error]:
        resolver = self._generic_scope(resolver)
        body_resolver = self.__body_resolver(resolver)
        err1 = self.return_type.check(resolver) if self.return_type else []
        err2 = self.parameters.check(resolver, None)
        err3 = self.body.check(body_resolver, self.return_type) if self.body is not None else []
        err4 = [e for x in self.trait_params for e in x.check(resolver)]

        if "foreign" in self.attributes:
            foreign_attr = self.attributes.get("foreign")
            if (not isinstance(foreign_attr, e.TupleExpression)
                    or len(foreign_attr.expressions) != 1
                    or not isinstance(foreign_attr.expressions[0].value, e.StringExpression)):
                foreign_err = [Error(self.line_ref, '[foreign] requires exactly one string argument: [foreign("symbol")]')]
            elif self.body is not None:
                foreign_err = [Error(self.line_ref, "[foreign] functions must have no body")]
            else:
                foreign_err = []
        else:
            foreign_err = []

        if "impure" in self.attributes:
            impure_err = [] if self.attributes.get("impure") is None else [Error(self.line_ref, "[impure] takes no arguments")]
        else:
            impure_err = []

        if "sync" in self.attributes:
            sync_err = [] if self.attributes.get("sync") is None else [Error(self.line_ref, "[sync] takes no arguments")]
        else:
            sync_err = []

        tail_err: list[Error] = []
        if "tail" in self.attributes:
            if self.attributes.get("tail") is not None:
                tail_err.append(Error(self.line_ref, "[tail] takes no arguments"))
            if self.body is None:
                tail_err.append(Error(self.line_ref, "[tail] cannot be applied to a foreign function"))

        # [linear] on a parameter: a promise to call it exactly once (checked by
        # lowering/linearity.py) — meaningful only for a function.
        linear_param_err = [Error(prm.line_ref, "[linear] applies only to a function-typed parameter")
                            for prm in self.parameters.flatten()
                            if "linear" in prm.attributes
                            and not isinstance(prm.declared_type, t.CallableSpec)]

        # [future]: a call hands the body to a worker and answers later, with a
        # task — so the function cannot also promise [sync], and a foreign one
        # has no body to hand over.
        future_err: list[Error] = []
        if "future" in self.attributes:
            if self.attributes.get("future") is not None:
                future_err.append(Error(self.line_ref, "[future] takes no arguments"))
            if self.body is None:
                future_err.append(Error(self.line_ref, "[future] cannot be applied to a foreign function"))
            if "sync" in self.attributes:
                future_err.append(Error(self.line_ref, "[future] and [sync] contradict: a [future] function answers with a task"))

        inline_err: list[Error] = []
        if self.inline_mode() is None:
            inline_err.append(Error(self.line_ref, "[inline] takes `always` or `never`"))

        terminal_err: list[Error] = []
        if "terminal" in self.attributes and self.attributes.get("terminal") is not None:
            terminal_err.append(Error(self.line_ref, "[terminal] takes no arguments"))

        # [test] — the unit-test annotation (docs/testing-proposal.md). The
        # optional argument is the description. The RETURN TYPE is deliberately
        # not checked here: `--test` puts the function in a TestCase whose
        # `body` field is typed `(): System::None|TestFailure`, so a wrong
        # return type is caught there by ordinary type checking rather than by
        # a rule restated (and kept in parity) in two compilers.
        test_err: list[Error] = []
        if "test" in self.attributes:
            if test_attribute_parts(self.attributes.get("test")) is None:
                test_err.append(Error(self.line_ref, TEST_ATTRIBUTE_SHAPE))
            if self.body is None:
                test_err.append(Error(self.line_ref, "[test] cannot be applied to a foreign function"))
            if len(list(self.parameters.flatten())) != 0:
                test_err.append(Error(self.line_ref, "[test] functions take no parameters"))

        # Only a GLOBAL function declares type parameters or a `where`. Anything
        # else — an inner function, a class or instance member — has no scope of
        # its own but inherits its owner's, so a `where` here would silently do
        # nothing and a type parameter would rebind a name that is already
        # bound: a restated `<T>` resolves ambiguously, a fresh `<X>` is not in
        # scope inside its own body.
        inner_where_err: list[Error] = []
        if not self.is_global and self.type_params:
            inner_where_err.append(Error(self.line_ref,
                "only a global function declares type parameters — an inner function "
                "inherits the enclosing function's, a member function its class or "
                "instance's"))
        if self.is_nested and self.trait_params:
            inner_where_err.append(Error(self.line_ref, "`where` is not allowed on an inner function — move it to a top-level function"))

        default_err = [err for let in self.parameters.flatten()
                       for err in t.default_value_errors(let.default_value, resolver,
                                                         let.line_ref, "parameter")]

        # A declared result must actually be produced: a body that type-checks
        # to no value (no `ret` reaches the function block and no trailing
        # value) would generate `Return(None)` and crash codegen — a bare
        # tail-call STATEMENT where `ret f(...)` was meant. A value whose type
        # is not known is another error, reported where the cause is.
        from pyast.match import MatchExpression
        def has_no_value(expression: e.Expression) -> bool:
            match expression:
                case e.NothingExpression():
                    return True
                case e.BlockExpression():
                    return has_no_value(expression.value)
                case e.TernaryExpression():
                    return has_no_value(expression.trueResult) or has_no_value(expression.falseResult)
                case MatchExpression():
                    return any(has_no_value(arm.body) for arm in expression.arms)
            return False

        missing_ret_err: list[Error] = []
        declared_ret = self.return_type is not None and not self.return_inferred
        if self.body is not None and not declared_ret and (
                self.return_type is None or self.body.get_type(body_resolver) is None):
            missing_ret_err.append(Error(self.line_ref,
                f"Return type of '{g.bare_name(self.name)}' could not be inferred — declare it"))
        elif self.body is not None and declared_ret and has_no_value(self.body):
            missing_ret_err.append(Error(self.line_ref,
                f"function '{g.bare_name(self.name)}' declares a result but its body never returns a value — missing `ret`?"))

        # A top-level function's are reported before the check phase.
        untyped_err = [] if self.is_global else self.untyped_param_errors(body_resolver)

        return (err1 + err2 + err3 + err4 + foreign_err + impure_err + sync_err
                + tail_err + inline_err + future_err + linear_param_err + terminal_err + inner_where_err + default_err
                + missing_ret_err + untyped_err + test_err
                + self.unknown_attribute_errors("a function") + self.parameter_attribute_errors()
                + self.__unused_param_warnings())

    def untyped_param_errors(self, body_resolver: g.Resolver) -> list[Error]:
        return h.untyped_param_errors(self.parameters, self.body, self.return_type,
                                      f"'{g.simple_name(self.name)}'", body_resolver)

    def __unused_param_warnings(self) -> list[Error]:
        # No value vanishes silently: a parameter the body never reads receives
        # a value that disappears. `this` is implicit (a method need not use
        # it); a `_`-prefixed name is the explicit opt-out (e.g. a trait-impl
        # signature obliged to accept an argument it doesn't need).
        if self.body is None:
            return []
        # `[terminal]` params are declared consumed-on-arrival (a terminus like
        # toString/discard) — not vanishing values.
        declared = [(let.name, let.line_ref) for let in self.parameters.flatten()
                    if not g.bare_name(let.name).startswith("_") and g.bare_name(let.name) != "this"
                    and "terminal" not in let.attributes]
        if not declared:
            return []
        referenced = u.referenced_names(self.body)
        return [Error.warning(line_ref, f"parameter '{g.bare_name(name)}' is never used", "unused-parameter")
                for name, line_ref in declared if name not in referenced]

    def global_codegen(self, resolver: g.Resolver) -> cg_ir.Function:
        resolver = self._generic_scope(resolver)
        resolver = self.__body_resolver(resolver)

        bundle = g.OperationBundle()
        for index, parameter in enumerate(self.parameters.targets):
            bundle = bundle + parameter.to_c_destructure(None).with_prefix(f"p{index}")
        if self.body is not None:
            body_bundle = self.body.generate_to(resolver, self.return_type)
            # A body with no result never finishes: a [tail] function whose
            # every path recurses is a loop with no exit (#97). Nothing returns.
            ret_bundle = (g.OperationBundle() if body_bundle.result_var is None
                          else g.OperationBundle((), (cg_o.Return(body_bundle.result_var),)))
            bundle = bundle + (body_bundle + ret_bundle).with_prefix("body")

        parameters: list[tuple[str, cg_t.Type]] = [("this", cg_t.DataPointer())]
        for prm in self.parameters.targets:
            xname = str(prm.name)
            xtype = prm.declared_type.generate(resolver)
            parameters.append( (xname, xtype) )

        vars = []
        for sv in bundle.stack_vars:
            vars.append( (sv.name, sv.type) )

        foreign_attr = self.attributes.get("foreign")
        foreign_symbol = (foreign_attr.expressions[0].value.value
                          if isinstance(foreign_attr, e.TupleExpression)
                          and len(foreign_attr.expressions) == 1
                          and isinstance(foreign_attr.expressions[0].value, e.StringExpression)
                          else None)

        return cg_ir.Function(
            name = self.name,
            params = cg_t.Struct(fields = tuple(parameters)),
            result = self.return_type.generate(resolver),
            stack_vars = cg_t.Struct(fields = tuple(vars)),
            ops = tuple(bundle.operations),
            comment = self.name,
            foreign_symbol = foreign_symbol,
            sync = "sync" in self.attributes,
            tail = "tail" in self.attributes,
            future = "future" in self.attributes,
            inline = self.inline_mode() or cg_ir.InlineMode.AUTO,
            source_file = self.line_ref.filename,
            source_line = self.line_ref.line,
        )
