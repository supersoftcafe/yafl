"""Statement-position control flow: `return` (a block-scoped exit), action
expressions, and the if/elseif/else chain (collapse_else_if folds the parsed
chain into ternaries).
"""
from __future__ import annotations

from functools import reduce
from collections.abc import Sequence
from typing import Callable, Iterable, Any
from dataclasses import dataclass, field
import dataclasses
import pyast.rewrite as rw

from langtools import checked_cast, strongly_connected_components
from parsing.tokenizer import LineRef
from parsing.parselib import Error

import codegen.ops as cg_o
import codegen.param as cg_p
import codegen.typedecl as cg_t

import pyast.resolver as g
import pyast.expression as e
import pyast.typespec as t
import pyast.hints as h

import pyast.utils as u

from pyast.statement.base import Statement, DataStatement
from pyast.statement.lets import BindingStatement, LetStatement
from pyast.statement.function import FunctionStatement


@dataclass
class ReturnStatement(Statement):
    value: e.Expression
    # Per-block ordinal assigned by the `block_exits` lowering pass, making this
    # return's exit-label and value-var names unique among the returns sharing
    # an enclosing block — the block-exit analogue of RecurExpression.index.
    index: int = 0

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        return rw.rewrite(self, replace, resolver,
            value=self.value.search_and_replace(resolver, replace))

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[Statement | None, list[Statement], h.Hints]:
        new_value, statements, hints = self.value.compile(resolver, func_ret_type)
        return dataclasses.replace(self, value=new_value), statements, hints

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list[Error]:
        xtype = self.value.get_type(resolver)
        if xtype is not None and t.trivially_assignable_equals(resolver, func_ret_type, xtype) is False:
            return [Error(self.line_ref, "Incorrect return type")]
        return self.value.check(resolver, func_ret_type)

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        # A `return` never emits a function `Return` — only the function's own
        # tail does that. It branches to the end of the nearest enclosing
        # BlockExpression, supplying its value as one source of that block's end
        # Phi. The value is coerced to the *block's* result type (a narrow value
        # flowing out of a union-typed block is boxed here); the (exit-label,
        # value) pair flows up to the block via exit_sources. Because the block
        # is substituted whole when a call is inlined, this makes an inlined
        # early return behave correctly with no special handling — the jump
        # targets the inlined block, not the surrounding function.
        frame = resolver.get_block_frame()
        assert frame is not None, "ReturnStatement generated outside any BlockExpression"
        # Coerce the value to the block's result type, exactly like the trailing
        # fall-through value and every other recipient (let, parameter, match arm).
        # A narrow value or a subset union flowing into a wider union is widened
        # here — `return` is not special.
        vb = self.value.generate_to(resolver, frame.result_type)
        if vb.operations and not vb.operations[-1].falls_through():
            # The value itself transferred control away (a [tail] recur, an
            # inner return): there is no fall-through to jump from, and the
            # block Phi must not receive a source for this dead edge — the
            # same bottom-handling the ternary and the block fall-through do.
            return g.OperationBundle(
                stack_vars=vb.stack_vars,
                operations=vb.operations,
                result_var=None,
                recur_sources=vb.recur_sources,
                exit_sources=vb.exit_sources)
        exit_label = f"blockexit${frame.tag}${self.index}"
        tail = (cg_o.Label(exit_label), cg_o.Jump(frame.end_label))
        if vb.result_var is None:
            # Unit / control-only block: no value to carry to the merge.
            return g.OperationBundle(
                stack_vars=vb.stack_vars,
                operations=vb.operations + tail,
                result_var=None,
                recur_sources=vb.recur_sources,
                exit_sources=vb.exit_sources + ((exit_label, None),))
        valvar = cg_p.StackVariable(vb.result_var.get_type(), f"blockval${frame.tag}${self.index}")
        return g.OperationBundle(
            stack_vars=vb.stack_vars + (valvar,),
            operations=vb.operations + (cg_o.Move(valvar, vb.result_var),) + tail,
            result_var=None,
            recur_sources=vb.recur_sources,
            exit_sources=vb.exit_sources + ((exit_label, valvar),))


@dataclass
class ActionStatement(Statement):
    action: e.Expression

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        return rw.rewrite(self, replace, resolver,
            action=self.action.search_and_replace(resolver, replace))

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[Statement | None, list[Statement], h.Hints]:
        new_action, statements, hints = self.action.compile(resolver, None)
        return dataclasses.replace(self, action = new_action), statements, hints

    def check(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list[Error]:
        errors = self.action.check(resolver, None)
        # No value vanishes silently: a statement-position expression discards
        # its result. Unit (None, the empty tuple) carries nothing and is fine;
        # anything else — often an error union like `IOError|None` — warns.
        # `let _ = expr` is the explicit discard.
        xtype = self.action.get_type(resolver)
        if xtype is not None and not (isinstance(xtype, t.TupleSpec) and not xtype.entries):
            errors = errors + [Error.warning(
                self.line_ref, "statement value is discarded — bind it to '_' to discard explicitly",
                "discarded-value")]
        return errors

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        return self.action.generate(resolver)


def written_field(resolver: g.Resolver, target: e.DotExpression, what: str):
    """(class statement, data statement) of the field `target` names, for a
    write after construction (`what` is the form, for the message), or an
    error message. Only a field of a class-typed subject can be written."""
    btype = target.base.get_type(resolver)
    if not isinstance(btype, t.ClassSpec):
        return f"{what} assigns a field of a class instance"
    from pyast.statement.classdef import ClassStatement
    found = resolver.find_type(btype.name)
    if not found or len(found) > 1 or not isinstance(found[0].statement, ClassStatement):
        return f"{what} assigns a field of a class instance"
    cdecl = found[0].statement
    datas = cdecl.find_data(resolver, target.name)
    if not datas:
        return f"Could not find a field named {target.name}"
    if len(datas) > 1:
        return f"Ambiguous reference to field named {target.name}"
    if isinstance(datas[0].statement, FunctionStatement):
        return f"'{target.name}' is a method, not a field"
    return cdecl, datas[0].statement


def late_write_errors(line_ref: LineRef, cdecl, what: str) -> list[Error]:
    """A write after construction needs a class that admits one."""
    if "pinnable" in cdecl.attributes or "mutable" in cdecl.attributes:
        return []
    return [Error(line_ref,
        f"{what} writes a field after construction, so it needs a [pinnable] or "
        f"[mutable] class; '{g.bare_name(cdecl.name)}' is neither")]


def _element_target(target: e.Expression):
    """(subject, array field name, index) when `target` is written as an
    element of an array field — `subject.items(i)`, a call on a field with one
    unnamed argument — else None."""
    if (isinstance(target, e.CallExpression) and isinstance(target.function, e.DotExpression)
            and isinstance(target.parameter, e.TupleExpression)
            and len(target.parameter.expressions) == 1
            and target.parameter.expressions[0].name is None
            and not target.parameter.expressions[0].spread):
        return target.function.base, target.function.name, target.parameter.expressions[0].value
    return None


def _array_class(resolver: g.Resolver, subject: e.Expression):
    """The class statement of `subject`'s type when it is an array class, else None."""
    stype = subject.get_type(resolver)
    if not isinstance(stype, t.ClassSpec):
        return None
    from pyast.statement.classdef import ClassStatement
    found = resolver.find_type(stype.name)
    if len(found) != 1 or not isinstance(found[0].statement, ClassStatement):
        return None
    cdecl = found[0].statement
    return cdecl if cdecl.array_field(resolver) is not None else None


@dataclass
class FieldAssignStatement(Statement):
    """`subject.field := value` — store into a field of a `[pinnable]` or
    `[mutable]` object. Also `subject.items(i) := value`, an element of the
    array field `items`: compile turns that left side into an
    ArrayReadExpression once the subject's class is known, and the index is
    checked against the class's `[capacity]` field when it has one — the
    storage holds that many elements, past the length — else the length. The only write the language has: every other object is
    immutable once built, and these two classes are the ones whose fields are
    written AFTER construction (a write-once slot published under a pin; a
    mutable cell), so the check refuses anything else.

    A STATEMENT, never an expression: the store is an effect, and effects are
    statements. The compiler checks that the class admits the write, NOT that
    a pin is held — holding it is the caller's lock, taken with
    `System::Internal::pin` and released with `System::Internal::unpin`. The field is named in
    YAFL and resolved here, so the runtime never looks a field up by layout.

    Emitted as an ordinary non-fresh field store: the GC barriers a heap store
    owes are the same ones any other store makes, since the target object was
    built long before, across safe points.
    """
    target: e.Expression      # a DotExpression on a class-typed subject
    value: e.Expression

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        return rw.rewrite(self, replace, resolver,
            target=self.target.search_and_replace(resolver, replace),
            value=self.value.search_and_replace(resolver, replace))

    def __field(self, resolver: g.Resolver):
        if isinstance(self.target, e.ArrayReadExpression):
            cdecl = _array_class(resolver, self.target.object)
            if cdecl is None:
                return "':=' writes an element of an array field of a class instance"
            return cdecl, None
        element = _element_target(self.target)
        if element is not None:
            cdecl = _array_class(resolver, element[0])
            stype = element[0].get_type(resolver)
            if cdecl is None and not isinstance(stype, t.ClassSpec):
                return "':=' writes an element of an array field of a class instance"
            name = g.bare_name(cdecl.name if cdecl is not None else stype.name)
            return f"'{element[1]}' is not an array field of '{name}'"
        if not isinstance(self.target, e.DotExpression):
            return "the left of ':=' must be a field, as in 'subject.field := value'"
        return written_field(resolver, self.target, "':='")

    def __compile_target(self, resolver: g.Resolver):
        """The left side compiled. An element target keeps its call shape —
        subject and index compiled, never the call itself — until the
        subject's class is known to have that array field; then it is the
        element's ArrayReadExpression."""
        element = _element_target(self.target)
        if element is None:
            return self.target.compile(resolver, None)
        base, name, index = element
        new_base, base_stmts, base_hints = base.compile(resolver, None)
        new_index, index_stmts, index_hints = index.compile(resolver, t.BuiltinSpec(self.line_ref, "int32"))
        statements, hints = list(base_stmts) + list(index_stmts), h.merge(base_hints, index_hints)
        cdecl = _array_class(resolver, new_base)
        if cdecl is not None and g.name_matches(cdecl.array_field(resolver).name, name):
            return e.ArrayReadExpression(self.target.line_ref, new_base, new_index), statements, hints
        call = dataclasses.replace(self.target,
            function=dataclasses.replace(self.target.function, base=new_base),
            parameter=dataclasses.replace(self.target.parameter, expressions=[
                dataclasses.replace(self.target.parameter.expressions[0], value=new_index)]))
        return call, statements, hints

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[Statement | None, list[Statement], h.Hints]:
        new_target, target_stmts, target_hints = self.__compile_target(resolver)
        # The value is received by the FIELD's type, so a narrower value
        # converts into a wider slot (a Node into a `Node|None`).
        field_type = new_target.get_type(resolver)
        new_value, value_stmts, value_hints = self.value.compile(resolver, field_type)
        return (dataclasses.replace(self, target=new_target, value=new_value),
                list(target_stmts) + list(value_stmts), h.merge(target_hints, value_hints))

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list[Error]:
        errors = self.target.check(resolver, None) + self.value.check(resolver, None)
        found = self.__field(resolver)
        if isinstance(found, str):
            return errors + [Error(self.line_ref, found)]
        cdecl, _ = found
        errors.extend(late_write_errors(self.line_ref, cdecl, "':='"))
        field_type = self.target.get_type(resolver)
        vtype = self.value.get_type(resolver)
        what = "element" if isinstance(self.target, e.ArrayReadExpression) else "field"
        if (field_type is not None and vtype is not None
                and t.trivially_assignable_equals(resolver, field_type, vtype) is False):
            errors.append(Error(self.line_ref, f"Incorrect type assigned to the {what}"))
        return errors

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        cdecl, data = self.__field(resolver)
        if isinstance(self.target, e.ArrayReadExpression):
            return self.__generate_element(resolver, cdecl)
        base_b = self.target.base.generate(resolver)
        field_type = self.target.get_type(resolver)
        val_b = self.value.generate_to(resolver, field_type).with_prefix("fas")
        place = cg_p.ObjectField(data.get_type().generate(resolver), base_b.result_var,
                                 cdecl.name, data.name, None)
        # NOT fresh: the object was built long before this store, across safe
        # points.
        return base_b + val_b + g.OperationBundle((), (cg_o.Move(place, val_b.result_var),), None)

    def __generate_element(self, resolver: g.Resolver, cdecl) -> g.OperationBundle:
        """The element store: the index checked against the bound
        (array_index_check), then an ordinary NON-fresh element store — the
        barriers any late store owes."""
        af_spec = checked_cast(t.ArrayFieldSpec, cdecl.array_field(resolver).declared_type)
        capacity = cdecl.capacity_field(resolver)
        bound = capacity.name if capacity is not None else next(
            f.name for f in cdecl.get_fields(resolver) if g.name_matches(f.name, af_spec.length_field))
        base_b = self.target.object.generate(resolver).with_prefix("eab")
        idx_b = self.target.index.generate(resolver).with_prefix("eai")
        val_b = self.value.generate_to(resolver, af_spec.element).with_prefix("eav")
        base_var = cg_p.StackVariable(cg_t.DataPointer(), "eabase")
        idx_var = cg_p.StackVariable(cg_t.Int(32), "eaindex")
        checked = cg_p.RuntimeInvoke("array_index_check", cg_p.NewStruct((
            ("index", idx_b.result_var),
            ("bound", cg_p.ObjectField(cg_t.Int(32), base_var, cdecl.name, bound, None)))),
            cg_t.Int(32))
        place = cg_p.ObjectField(af_spec.element.generate(resolver), base_var, cdecl.name, "array", idx_var)
        return base_b + idx_b + val_b + g.OperationBundle(
            stack_vars=(base_var, idx_var),
            operations=(cg_o.Move(base_var, base_b.result_var),
                        cg_o.Move(idx_var, checked),
                        cg_o.Move(place, val_b.result_var)),
            result_var=None)


@dataclass
class IfStatement(Statement):
    """A first-class conditional statement.

    Branches are pure scopes — any `let`s inside a branch are branch-local
    and do not escape. There is no required structure (per the "only
    ambiguity is an error" principle): a branch may contain anything,
    including nothing. A branch ending in `ret` exits the function;
    otherwise control falls through to the statements after the `if`.

    `lets` are the lets written before the condition, `if let x = f(y); x > 0`.
    They are evaluated when the `if` is reached, before its condition, and are
    seen by the condition and both branches: so by every `else if` and `else`
    after it, which folding nests in its false branch. Nothing after the `if`
    sees them.
    """
    condition: e.Expression
    true_block: list[Statement]
    false_block: list[Statement]   # empty when there is no `else`
    lets: list[Statement] = field(default_factory=list)

    def scope(self, resolver: g.Resolver) -> g.Resolver:
        """What the condition and both branches see: the leading lets. Every
        pass that walks an `if` with a scope builds it here."""
        return g.ResolverData(resolver, local_finder(self.lets)) if self.lets else resolver

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        scope = self.scope(resolver)
        true_block, false_block = inner_functions_marked(self.true_block), inner_functions_marked(self.false_block)
        true_resolver = g.ResolverData(scope, local_finder(true_block))
        false_resolver = g.ResolverData(scope, local_finder(false_block))
        return rw.rewrite(self, replace, resolver,
            lets=rw.seq(self.lets, scope, replace),
            condition=self.condition.search_and_replace(scope, replace),
            true_block=rw.seq(true_block, true_resolver, replace),
            false_block=rw.seq(false_block, false_resolver, replace))

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[Statement | None, list[Statement], h.Hints]:
        new_lets, lets_globals, lets_hints = compile_scoped(self.lets, resolver, func_ret_type)
        scope = g.ResolverData(resolver, local_finder(new_lets)) if new_lets else resolver
        new_cond, cond_glb, cond_hints = self.condition.compile(scope, t.BuiltinSpec(self.line_ref, "bool"))

        def compile_branch(stmts: list[Statement]) -> tuple[list[Statement], list[Statement], h.Hints]:
            new_stmts, glbs, hints = compile_scoped(
                collapse_else_if(inner_functions_marked(stmts)), scope, func_ret_type)
            locals_ = {let.name for let in u.binding_lets(new_stmts)}
            return new_stmts, glbs, h.without(hints, locals_)

        new_true, true_glb, true_hints = compile_branch(self.true_block)
        new_false, false_glb, false_hints = compile_branch(self.false_block)
        hints = h.merge(lets_hints, cond_hints, true_hints, false_hints)
        return dataclasses.replace(self, lets=new_lets, condition=new_cond,
                                    true_block=new_true,
                                    false_block=new_false), \
            lets_globals + cond_glb + true_glb + false_glb, \
            h.without(hints, {let.name for let in u.binding_lets(new_lets)})

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list[Error]:
        scope = self.scope(resolver)
        errors: list[Error] = [err for let in self.lets for err in let.check(scope, func_ret_type)]
        errors += self.condition.check(scope, t.BuiltinSpec(self.line_ref, "bool"))
        cond_type = self.condition.get_type(scope)
        if cond_type is not None and not t.trivially_assignable_equals(
                scope, t.BuiltinSpec(self.line_ref, "bool"), cond_type):
            errors.append(Error(self.condition.line_ref, "if condition must be Bool"))
        for statements in (inner_functions_marked(self.true_block), inner_functions_marked(self.false_block)):
            nested = g.ResolverData(scope, local_finder(statements))
            for x in statements:
                errors += x.check(nested, func_ret_type)
            errors += unevaluable_let_errors(statements, [], [])
            errors += local_let_errors(statements)
        errors += local_let_errors(self.lets)
        errors += unevaluable_let_errors(self.lets, [*self.true_block, *self.false_block], [self.condition])
        errors += unused_binding_warnings(self.lets, [*self.lets, *self.true_block, *self.false_block], [self.condition])
        return errors

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        scope = self.scope(resolver)
        lets_bundle = generate_statements(self.lets, scope, func_ret_type, "L")
        cond_bundle = self.condition.generate(scope).with_prefix("cond")

        def gen_branch(stmts: list[Statement], prefix: str) -> g.OperationBundle:
            nested = g.ResolverData(scope, local_finder(stmts))
            return generate_statements(stmts, nested, func_ret_type, prefix)

        true_bundle = gen_branch(self.true_block, "T")
        false_bundle = gen_branch(self.false_block, "F")

        return (
            lets_bundle
            + cond_bundle
            + g.OperationBundle(operations=(
                cg_o.JumpIf("T_branch", cond_bundle.result_var),
                cg_o.Label("F_branch"),
            ))
            + false_bundle
            + g.OperationBundle(operations=(
                cg_o.Jump("if_end"),
                cg_o.Label("T_branch"),
            ))
            + true_bundle
            + g.OperationBundle(operations=(
                cg_o.Label("if_end"),
            ))
        )


@dataclass
class ElseIfStatement(Statement):
    """Parsed as a standalone statement; `collapse_else_if` folds proper
    `if`/`else if`/`else` sequences into nested `IfStatement`s. A surviving
    ElseIfStatement is an orphan (no preceding `if`) and `check()` reports it,
    at `keyword`: the `else`, where an orphan `else` is reported too.
    (`line_ref` is where an `if` would sit, which the folded `IfStatement`
    takes.)"""
    condition: e.Expression
    body: list[Statement]
    keyword: LineRef = dataclasses.field(compare=False)
    lets: list[Statement] = field(default_factory=list)   # as IfStatement's

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        return rw.rewrite(self, replace, resolver,
            lets=rw.seq(self.lets, resolver, replace),
            condition=self.condition.search_and_replace(resolver, replace),
            body=rw.seq(self.body, resolver, replace))

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[Statement | None, list[Statement], h.Hints]:
        return self, [], {}

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list[Error]:
        return [Error(self.keyword, "`else if` without a matching preceding `if`")]

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        raise AssertionError("ElseIfStatement reached generate(); check() should have rejected it")


@dataclass
class ElseStatement(Statement):
    """See ElseIfStatement — same orphan-or-folded story."""
    body: list[Statement]

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        return rw.rewrite(self, replace, resolver,
            body=rw.seq(self.body, resolver, replace))

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[Statement | None, list[Statement], h.Hints]:
        return self, [], {}

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list[Error]:
        return [Error(self.line_ref, "`else` without a matching preceding `if`")]

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        raise AssertionError("ElseStatement reached generate(); check() should have rejected it")


def collapse_else_if(stmts: list[Statement]) -> list[Statement]:
    """Fold `IfStatement` followed by zero or more `ElseIfStatement`s and
    at most one `ElseStatement` into a single right-nested `IfStatement`.
    Orphan `ElseIfStatement`/`ElseStatement` are passed through unchanged;
    their `check()` will report the error.

    Idempotent: if an `IfStatement` has no following `else if`/`else` it
    is passed through unchanged, preserving any `false_block` populated by
    a previous pass."""
    result: list[Statement] = []
    i = 0
    while i < len(stmts):
        stmt = stmts[i]
        if not isinstance(stmt, IfStatement):
            result.append(stmt)
            i += 1
            continue
        chain: list[ElseIfStatement] = []
        else_body: list[Statement] | None = None
        i += 1
        while i < len(stmts):
            nxt = stmts[i]
            if isinstance(nxt, ElseIfStatement):
                chain.append(nxt)
                i += 1
            elif isinstance(nxt, ElseStatement):
                else_body = nxt.body
                i += 1
                break
            else:
                break
        if not chain and else_body is None:
            result.append(stmt)
            continue
        tail: list[Statement] = else_body if else_body is not None else []
        for else_if in reversed(chain):
            tail = [IfStatement(else_if.line_ref, else_if.condition, else_if.body, tail, lets=else_if.lets)]
        result.append(dataclasses.replace(stmt, false_block=tail))
    return result


# ── statement sequences ──────────────────────────────────────────────────────
# A block's statements, and each branch of an if, bind names for the whole
# sequence: a let or a nested function is visible to its siblings.

def local_finder(statements: Sequence[Statement]) -> Callable[[str], list[g.Resolved[DataStatement]]]:
    """The names a statement sequence binds: its lets (destructures flattened)
    and its nested functions."""
    def finder(query: str) -> list[g.Resolved[DataStatement]]:
        lets = [g.Resolved(let.name, let, g.ResolvedScope.LOCAL)
                for x in statements if isinstance(x, BindingStatement)
                for let in x.flatten() if g.name_matches(let.name, query)]
        funs = [g.Resolved(fun.name, fun, g.ResolvedScope.LOCAL)
                for fun in statements if isinstance(fun, FunctionStatement) and g.name_matches(fun.name, query)]
        return lets + funs
    return finder


def inner_functions_marked(statements: list[Statement]) -> list[Statement]:
    """A scope inside a function, its functions marked INNER: each establishes
    no trait scope of its own (it carries no `where`) and inherits its owner's
    lexically. A block and each branch of an `if` are such scopes, and never
    top level. Idempotent."""
    return [dataclasses.replace(x, is_nested=True, is_global=False)
            if isinstance(x, FunctionStatement) and not x.is_nested else x
            for x in statements]


def compile_scoped(stmts: list[Statement], resolver: g.Resolver, func_ret_type: t.TypeSpec | None
                   ) -> tuple[list[Statement], list[Statement], h.Hints]:
    """Compile a statement sequence in order, each statement against its
    earlier siblings as compiled in THIS pass and the rest (itself included)
    as they were (#188). A let's inferred type so reaches the lets after it at
    once: were every statement to see the sequence as it stood at the start
    of the pass, each hop down a chain of dependent lets would cost a whole
    pass over the program. A forward reference (a nested function calling a
    later one, a `[lazy]` let) still reads the previous pass's version.
    Returns the compiled statements, the globals they made and their hints."""
    compiled: list[Statement] = []
    glbs: list[Statement] = []
    hints: list[h.Hints] = []
    for i, stmt in enumerate(stmts):
        new, new_glbs, new_hints = stmt.compile(
            g.ResolverData(resolver, local_finder(compiled + stmts[i:])), func_ret_type)
        if new is not None:
            compiled.append(new)
        glbs += new_glbs
        hints.append(new_hints)
    return compiled, glbs, h.merge(*hints)


def generate_statements(stmts: Sequence[Statement], resolver: g.Resolver,
                        func_ret_type: t.TypeSpec | None, prefix: str) -> g.OperationBundle:
    """A scope's statements, in order. A deferred-init (`[lazy]`/`[future]`)
    let's stub is allocated at the scope's entry, so a reference to it from a
    statement before it — a capture in another deferred let, say — finds the
    slot already holding a real heap object; at its own place the let only
    fills the stub. Block-local: a deferred-init let inside an `if` branch is
    allocated only when that branch runs."""
    def deferred(stmt: Statement) -> bool:
        return (isinstance(stmt, LetStatement) and stmt.is_deferred_init()
                and stmt.declared_type is not None)

    bundle = g.OperationBundle()
    for i, stmt in enumerate(stmts):
        if deferred(stmt):
            bundle = bundle + stmt.generate_lazy_alloc(resolver).with_prefix(f"alloc_{prefix}s{i}")
    for i, stmt in enumerate(stmts):
        part = (stmt.generate_lazy_populate(resolver) if deferred(stmt)
                else stmt.generate(resolver, func_ret_type))
        bundle = bundle + part.with_prefix(f"{prefix}s{i}")
    return bundle


def local_let_errors(statements: Sequence[Statement]) -> list[Error]:
    """The lets of a scope inside a function. A let is a binding, so it has a
    value; and only a global declaration takes type parameters: a let inside
    a function inherits the enclosing function's, as an inner function does."""
    errors: list[Error] = []
    for statement in statements:
        if not isinstance(statement, BindingStatement):
            continue
        if statement.default_value is None:
            errors.append(Error(statement.line_ref, "a let inside a function must have a value"))
        if statement.type_params:
            errors.append(Error(statement.line_ref,
                "only a global declaration takes type parameters — a let inside a function "
                "inherits the enclosing function's"))
    return errors


def unused_binding_warnings(statements: Sequence[Statement], readers: Iterable[Statement],
                            values: Iterable[e.Expression]) -> list[Error]:
    """No value vanishes silently: a binding `statements` declare that none of
    `readers` and `values` reads discards its value into the ether. In a pure
    language that is dead computation, and for an effect-carrying value
    possibly a lost error. A `_`-prefixed name is the explicit opt-out."""
    declared = [(let.name, let.line_ref) for let in u.binding_lets(statements)
                if not g.bare_name(let.name).startswith("_")]
    if not declared:
        return []
    referenced: set[str] = set()
    for reader in [*readers, *values]:
        referenced |= u.referenced_names(reader)
    return [Error.warning(line_ref, f"'{g.bare_name(name)}' is never used", "unused-variable")
            for name, line_ref in declared if name not in referenced]


def unevaluable_let_errors(statements: Sequence[Statement], readers: Iterable[Statement],
                           values: Iterable[e.Expression]) -> list[Error]:
    """A let whose value needs itself on every evaluation can never produce
    one: `let a = a + 1`, or `let a = b` beside `let b = a`. Only reads that
    happen on every path count (`u.names_always_read`): one inside a lambda, a
    branch or a match arm may never run, and a cycle through it is promoted to
    `[lazy]` by the let-order pass and may well work.

    Like an ambiguous name, such a let is an error only where it is read: a
    cycle that nothing outside it reads is never evaluated. Each read from
    outside the cycle — a sibling statement, a nested scope, and `readers` and
    `values`, the statements and expressions beyond the sequence that see it
    (a block's value, an `if`'s condition and branches) — is reported."""
    names: dict[str, int] = {}
    for i, stmt in enumerate(statements):
        if isinstance(stmt, BindingStatement):
            for let in stmt.flatten():
                names[let.name] = i
    if not names:
        return []
    edges: dict[str, list[str]] = {}
    for i, stmt in enumerate(statements):
        reads = u.names_always_read(stmt) if isinstance(stmt, BindingStatement) else set()
        edges[str(i)] = sorted({str(names[n]) for n in reads if n in names}, key=int)

    errors: list[Error] = []
    for scc in strongly_connected_components([str(i) for i in range(len(statements))], edges):
        if len(scc) == 1 and scc[0] not in edges[scc[0]]:
            continue
        members = {int(i) for i in scc}
        cycle_names = {let.name for i in members if isinstance(statements[i], BindingStatement)
                       for let in statements[i].flatten()}
        written = sorted(g.bare_name(n) for n in cycle_names)
        outside = [statement for i, statement in enumerate(statements) if i not in members]
        for reader in [*outside, *readers, *values]:
            for ref in u.name_references(reader, cycle_names):
                others = [w for w in written if w != g.bare_name(ref.name)]
                through = f", through {', '.join(repr(w) for w in others)}" if others else ""
                errors.append(Error(ref.line_ref,
                                    f"'{g.bare_name(ref.name)}' can never be evaluated: "
                                    f"its value needs itself{through}"))
    return errors
