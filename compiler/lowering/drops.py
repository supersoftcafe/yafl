"""Affine drop insertion — scope-exit auto-release of unused linear bindings.

A `[linear]` binding that is never referenced in its scope would fail the
linearity check ("never used; must be consumed once"). When the binding's type
has a `Drop` instance in scope, this pass consumes it by policy instead: the
scope's result is bound to a temporary, a `drop(x)` call is appended for each
such binding (scope-EXIT timing — after the value is computed, so anything
read through the handle is complete first), and the temporary is
returned. The rewritten calls then resolve through the ordinary compile
fixpoint (the caller re-converges), and the linearity checker sees plain
consumption — it needs no knowledge of drops at all.

Two granularities, both WHOLE bindings only (params, block lets, destructure
targets); a partially-moved aggregate's leftover field and `_`-named linear
bindings keep today's linearity errors:

1. Scope level: a binding referenced NOWHERE in its scope drops at the
   scope's exit (batched, one `$drop_keep` temporary per scope).
2. Path level: a binding consumed on some control paths but not others gets
   its drop inserted on each abandoning path — the non-consuming branch of a
   ternary or match, and the value of an early `ret` whose path skips the
   consumption. Mirrors the linearity checker's per-path exactly-once merge;
   any shape outside it (double use, a reference under a lambda or match
   guard) bails out and keeps the checker's error.

Droppability is decided HERE, pre-monomorphisation, so error reporting never
moves: a concrete type must have a `[trait]` instance implementing
`System::Drop<T>` in the program; a `[linear] T` placeholder must appear in
the enclosing function's own `where Drop<T>` (current constraint semantics —
the caller then proves it at the call site).
"""
from __future__ import annotations

import dataclasses
import pyast.rewrite as rw

import pyast.expression as e
import pyast.match as m
import pyast.statement as s
import pyast.typespec as t
import pyast.resolver as g
import pyast.utils as u
from lowering.linearity import _Checker
from pyast.source_files import SourceFile, each_file_reporting, root_resolver_of_files


def insert_drops(files: list[SourceFile], base: g.ResolverRoot | None) -> tuple[list[SourceFile], bool]:
    """The files with scope-exit `drop(x)` calls appended for unused droppable
    linear bindings, and whether there was one. `base`: the layers beneath,
    which these files resolve against."""
    resolver = root_resolver_of_files(files, base)

    def dropped_file(statements: list[s.Statement]) -> tuple[list[s.Statement], bool]:
        """One file, statement by statement."""
        inserter = _Inserter(resolver)
        new_statements = [inserter.rewrite_toplevel(statement) for statement in statements]
        return (new_statements, True) if inserter.changed else (statements, False)

    files, reports = each_file_reporting(files, dropped_file)
    return files, any(reports)


class _Inserter:
    def __init__(self, resolver: g.Resolver):
        self.resolver = resolver
        self.checker = _Checker(resolver)
        found = resolver.find_type("System::Drop")
        # None when the program has no Drop interface at all (no stdlib):
        # nothing is droppable and every unused linear binding keeps its error.
        self._drop_name: str | None = (
            found[0].statement.name if len(found) == 1 else None)
        self.drop_instances = self.__drop_instances()
        self.changed = False

    def __drop_instances(self) -> tuple[t.TraitInstance, ...]:
        """Every `[trait]` instance whose witness implements System::Drop<T>,
        as its interface over the instance's own type-parameter names: a
        generic instance (`<T> Drop<ListBuilder<T>>`) covers every
        instantiation of its `T`, a ground one exactly its type."""
        if self._drop_name is None:
            return ()
        out: list[t.TraitInstance] = []

        def add(names, iface) -> None:
            if (isinstance(iface, t.ClassSpec) and iface.name == self._drop_name
                    and len(iface.type_params) == 1):
                out.append(t.TraitInstance(frozenset(p.name for p in names), iface))

        # PRE-LOWERING first-class instances: the pattern is the interface.
        for inst in self.resolver.get_trait_instances():
            add(inst.type_params, inst.pattern)
        for st in self.resolver.get_traits():
            dt = st.declared_type
            if not isinstance(dt, t.ClassSpec):
                continue
            found = self.resolver.find_type(dt.name)
            if len(found) != 1 or not isinstance(found[0].statement, s.ClassStatement):
                continue
            cls = found[0].statement
            if cls._all_parents is None:
                continue
            for parent in cls._all_parents:
                add(cls.type_params, parent)
        return tuple(out)

    # ── droppability ──────────────────────────────────────────────────────

    def __droppable(self, spec: t.TypeSpec | None,
                    fn_trait_params: tuple[t.TypeSpec, ...]) -> bool:
        if spec is None or not self.checker.carries_linearity(spec):
            return False
        # A generic placeholder is droppable iff the enclosing function itself
        # declares `where Drop<T>` for it (current constraint semantics).
        if isinstance(spec, t.GenericPlaceholderSpec):
            return self._drop_name is not None and any(
                isinstance(wc, t.ClassSpec) and wc.name == self._drop_name
                and len(wc.type_params) == 1
                and isinstance(wc.type_params[0], t.GenericPlaceholderSpec)
                and wc.type_params[0].name == spec.name
                for wc in fn_trait_params)
        # The binding's own placeholders (an enclosing generic's `T` in a
        # `ListBuilder<T>`) are real types where it is declared.
        wanted = t.with_opaque_placeholders(spec, self.resolver)
        uid = wanted.as_unique_id_str()
        if uid is None:
            return False

        def instantiates(inst: t.TraitInstance) -> bool:
            pattern = inst.interface.type_params[0]
            mapping = t.pattern_binding(pattern, wanted, inst.param_names, self.resolver)
            return (mapping is not None and uid ==
                    t.substitute_placeholders(pattern, mapping, self.resolver).as_unique_id_str())

        return any(instantiates(inst) for inst in self.drop_instances)

    # ── rewriting ─────────────────────────────────────────────────────────

    def rewrite_toplevel(self, statement: s.Statement) -> s.Statement:
        if isinstance(statement, (s.ClassStatement, s.TraitInstanceStatement)):
            return dataclasses.replace(statement, statements=[
                self.__rewrite_fn(m) if isinstance(m, s.FunctionStatement) else m
                for m in statement.statements])
        if isinstance(statement, s.FunctionStatement):
            return self.__rewrite_fn(statement)
        return statement

    def __rewrite_fn(self, fn: s.FunctionStatement) -> s.FunctionStatement:
        if fn.body is None or "foreign" in fn.attributes:
            return fn
        body = self.__rewrite_expr(fn.body, fn.trait_params)
        return self.__rewrite_fn_params(fn, body, fn.trait_params)

    def __rewrite_fn_params(self, fn: s.FunctionStatement, body: e.Expression,
                            fn_trait_params: tuple[t.TypeSpec, ...]) -> s.FunctionStatement:
        # Unused droppable parameters drop at the body's exit.
        params = fn.parameters.flatten()
        referenced = u.referenced_names(body)
        drops = self.__unused_droppable(params, referenced, fn_trait_params)
        if drops:
            body = self.__with_drops(body, drops)
            self.changed = True
        for let in self.__partially_used_droppable(params, referenced, fn_trait_params):
            body = self.__balance(body, let)
        return dataclasses.replace(fn, body=body) if body is not fn.body else fn

    def __rewrite_expr(self, expression: e.Expression,
                       fn_trait_params: tuple[t.TypeSpec, ...]) -> e.Expression:
        def visit(_, thing):
            if isinstance(thing, e.BlockExpression):
                return self.__rewrite_block(thing, fn_trait_params)
            if isinstance(thing, s.IfStatement) and thing.lets:
                return self.__rewrite_if(thing, fn_trait_params)
            if isinstance(thing, e.LambdaExpression):
                return self.__rewrite_lambda(thing, fn_trait_params)
            if isinstance(thing, s.FunctionStatement):
                return self.__rewrite_nested_fn(thing, fn_trait_params)
            return rw.UNCHANGED
        return rw.resolved(expression.search_and_replace(None, visit), expression)

    def __rewrite_nested_fn(self, fn: s.FunctionStatement,
                            fn_trait_params: tuple[t.TypeSpec, ...]) -> s.FunctionStatement:
        # A nested function is a function, so its params drop as a top-level
        # one's do (its body is already rewritten: search_and_replace is
        # bottom-up). It has no `where` of its own; it inherits its owner's
        # lexically, exactly as a lambda does.
        if fn.body is None or "foreign" in fn.attributes:
            return fn
        return self.__rewrite_fn_params(fn, fn.body, fn_trait_params)

    def __rewrite_block(self, block: e.BlockExpression,
                        fn_trait_params: tuple[t.TypeSpec, ...]) -> e.BlockExpression:
        # (children are already rewritten: search_and_replace is bottom-up)
        lets = u.binding_lets(block.statements)
        referenced: set[str] = set()
        for statement in block.statements:
            referenced |= u.referenced_names(statement)
        referenced |= u.referenced_names(block.value)
        drops = self.__unused_droppable(lets, referenced, fn_trait_params)
        if drops:
            self.changed = True
            block = self.__with_drops(block, drops)
        for let in self.__partially_used_droppable(lets, referenced, fn_trait_params):
            block = self.__balance(block, let)
        return block

    def __rewrite_if(self, statement: s.IfStatement,
                     fn_trait_params: tuple[t.TypeSpec, ...]) -> s.IfStatement:
        """An `if`'s own lets. One nothing reads drops as each branch starts:
        nothing reads it, so there is nothing to drain first. One read on some
        paths is balanced over the branches. Nothing after the `if` sees them."""
        lets = u.binding_lets(statement.lets)
        referenced = u.referenced_names(statement)
        drops = self.__unused_droppable(lets, referenced, fn_trait_params)
        if drops:
            self.changed = True
            calls = [self.__drop_call(let) for let in drops]
            statement = dataclasses.replace(statement, true_block=calls + statement.true_block,
                                            false_block=calls + statement.false_block)
        for let in self.__partially_used_droppable(lets, referenced, fn_trait_params):
            statement = self.__balance(statement, let)
        return statement

    def __rewrite_lambda(self, lam: e.LambdaExpression,
                         fn_trait_params: tuple[t.TypeSpec, ...]) -> e.LambdaExpression:
        parameters = lam.parameters.flatten()
        referenced = u.referenced_names(lam.expression)
        expression = lam.expression
        drops = self.__unused_droppable(parameters, referenced, fn_trait_params)
        if drops:
            self.changed = True
            expression = self.__with_drops(expression, drops)
        for let in self.__partially_used_droppable(parameters, referenced, fn_trait_params):
            expression = self.__balance(expression, let)
        return (dataclasses.replace(lam, expression=expression)
                if expression is not lam.expression else lam)

    def __eligible(self, let: s.LetStatement,
                   fn_trait_params: tuple[t.TypeSpec, ...]) -> bool:
        return (not g.bare_name(let.name).startswith("_")
                and g.bare_name(let.name) != "this"
                and "terminal" not in let.attributes
                and not let.is_deferred_init()
                and self.__droppable(let.declared_type, fn_trait_params))

    def __unused_droppable(self, lets: list[s.LetStatement], referenced: set[str],
                           fn_trait_params: tuple[t.TypeSpec, ...]) -> list[s.LetStatement]:
        return [let for let in lets
                if let.name not in referenced and self.__eligible(let, fn_trait_params)]

    def __partially_used_droppable(self, lets: list[s.LetStatement], referenced: set[str],
                                   fn_trait_params: tuple[t.TypeSpec, ...]) -> list[s.LetStatement]:
        return [let for let in lets
                if let.name in referenced and self.__eligible(let, fn_trait_params)]

    def __drop_call(self, let: s.LetStatement) -> s.Statement:
        # A plain `drop(x)`: a concrete binding resolves through the type's
        # `instance [ambient]` (the use site binds a generic instance's own
        # params); a `[linear] T` binding resolves through the enclosing
        # fn's `where Drop<T>`. (Historical note: this briefly emitted a
        # `dropIndirect` trampoline while generic-instance member calls
        # couldn't bind the instance's params — the instance statement and
        # ambient resolution made that machinery redundant.)
        return s.ActionStatement(let.line_ref, e.CallExpression(
            let.line_ref,
            e.NamedExpression(let.line_ref, "drop"),
            e.TupleExpression(let.line_ref, [
                e.TupleEntryExpression.invented(None, e.NamedExpression(let.line_ref, let.name))])))

    def __with_drops(self, body: e.Expression,
                     drops: list[s.LetStatement]) -> e.BlockExpression:
        """`body` extended so each of `drops` is released at scope exit: the
        original value is computed FIRST (a derived non-linear view of a
        dropped handle must be drained before the close), then the drops run,
        then the saved value is the result."""
        line_ref = body.line_ref
        statements = list(body.statements) if isinstance(body, e.BlockExpression) else []
        value = body.value if isinstance(body, e.BlockExpression) else body
        keep = f"$drop_keep@{line_ref.hash6()}"
        statements = (statements
                 + [s.LetStatement(line_ref, keep, None, {}, (), value, None)]
                 + [self.__drop_call(let) for let in drops])
        return e.BlockExpression(line_ref, statements, e.NamedExpression(line_ref, keep))

    # ── path-level balancing ──────────────────────────────────────────────

    def __balance(self, body: e.Expression | s.IfStatement, let: s.LetStatement) -> e.Expression | s.IfStatement:
        """`body`'s scope references droppable `let` on SOME paths: insert a
        drop on each path that abandons it, so every path consumes it exactly
        once (the linearity checker's merge rule). Anything outside that shape
        — double use, a reference under a lambda or a match guard — bails out
        unchanged, keeping the checker's error. `body` is a function's,
        lambda's or block's body, or an `if` whose own let `let` is."""
        name = let.name
        did = [False]

        def refs(node) -> bool:
            return node is not None and name in u.referenced_names(node)

        def refs_any(statements) -> bool:
            return any(refs(st) for st in statements)

        def dropped(expr: e.Expression) -> e.Expression:
            did[0] = True
            return self.__with_drops(expr, [let])

        # Divergence INSIDE an expression: ternary/match branches. Bottom-up,
        # so a fixed inner branch counts as consumption for its parent.
        def visit(_, thing):
            # A reference under a lambda or nested function is a capture;
            # keep the checker's error.
            if isinstance(thing, (e.LambdaExpression, s.FunctionStatement)) and refs(thing):
                raise _Bail()
            if isinstance(thing, e.TernaryExpression):
                return fix_ternary(thing)
            if isinstance(thing, m.MatchExpression):
                return fix_match(thing)
            return rw.UNCHANGED

        def fix_expr(expr: e.Expression) -> e.Expression:
            return rw.resolved(expr.search_and_replace(None, visit), expr)

        def fix_stmt(st: s.Statement) -> s.Statement:
            return rw.resolved(st.search_and_replace(None, visit), st)

        def fix_ternary(tern: e.TernaryExpression):
            if refs(tern.condition):
                if refs(tern.trueResult) or refs(tern.falseResult):
                    raise _Bail()   # condition consumed it; branch re-use is an error
                return rw.UNCHANGED
            t_refs, f_refs = refs(tern.trueResult), refs(tern.falseResult)
            if t_refs == f_refs:
                return rw.UNCHANGED
            if t_refs:
                return dataclasses.replace(tern, falseResult=dropped(tern.falseResult))
            return dataclasses.replace(tern, trueResult=dropped(tern.trueResult))

        def fix_match(match: m.MatchExpression):
            if any(refs(arm.guard) or refs_any(arm.lets) for arm in match.arms):
                raise _Bail()   # a guard and its lets run on fall-through paths too
            if refs(match.subject):
                if any(refs(arm.body) for arm in match.arms):
                    raise _Bail()
                return rw.UNCHANGED
            arm_refs = [refs(arm.body) for arm in match.arms]
            if all(arm_refs) or not any(arm_refs):
                return rw.UNCHANGED
            return dataclasses.replace(match, arms=[
                arm if consumed else dataclasses.replace(arm, body=dropped(arm.body))
                for arm, consumed in zip(match.arms, arm_refs)])

        # Path accounting through a statement list. `tail_consumes` says the
        # caller's continuation consumes on fall-through. Every path must
        # total exactly one consumption.
        def ensure_stmts(statements: list[s.Statement], value: e.Expression | None,
                         tail_consumes: bool) -> tuple[list[s.Statement], e.Expression | None]:
            out: list[s.Statement] = []
            consumed = False
            for i, st in enumerate(statements):
                later = refs_any(statements[i + 1:]) or refs(value) or tail_consumes
                if isinstance(st, s.ReturnStatement):
                    # This path exits the function here; the tail never runs.
                    need = 1 - int(consumed) - int(refs(st.value))
                    if need < 0:
                        raise _Bail()
                    new_value = fix_expr(st.value) if refs(st.value) else st.value
                    if need == 1:
                        new_value = dropped(new_value)
                    out.append(dataclasses.replace(st, value=new_value)
                               if new_value is not st.value else st)
                    out.extend(statements[i + 1:])   # unreachable; keep as-is
                    return out, value
                if isinstance(st, s.IfStatement):
                    out.append(ensure_if(st, consumed, later))
                    # Falling branches were made to consume exactly when
                    # nothing before or after this `if` does.
                    if not (_Checker._terminates(st.true_block)
                            and _Checker._terminates(st.false_block)):
                        consumed = consumed or not later
                    continue
                if refs(st):
                    if consumed:
                        raise _Bail()
                    out.append(fix_stmt(st))
                    consumed = True
                else:
                    out.append(st)
            need = 1 - int(consumed) - int(refs(value)) - int(tail_consumes)
            if need < 0:
                raise _Bail()
            new_value = fix_expr(value) if refs(value) else value
            if need == 1:
                if new_value is None:
                    out.append(self.__drop_call(let))
                    did[0] = True
                else:
                    new_value = dropped(new_value)
            return out, new_value

        def ensure_if(st: s.IfStatement, consumed: bool, later: bool) -> s.IfStatement:
            # The leading lets and the condition run on every path through the `if`.
            head = [let for let in st.lets if refs(let)] + ([st.condition] if refs(st.condition) else [])
            if head:
                if (len(head) > 1 or consumed or later
                        or refs_any(st.true_block) or refs_any(st.false_block)):
                    raise _Bail()
                return dataclasses.replace(st,
                    lets=[fix_stmt(let) if refs(let) else let for let in st.lets],
                    condition=fix_expr(st.condition) if refs(st.condition) else st.condition)
            def branch(blk: list[s.Statement]) -> list[s.Statement]:
                terminates = _Checker._terminates(blk)
                # A terminating branch never reaches the tail; a falling one does.
                need = 1 - int(consumed) - (0 if terminates else int(later))
                if need < 0:
                    raise _Bail()
                if need == 0:
                    if refs_any(blk):
                        raise _Bail()
                    return blk
                new_blk, _ = ensure_stmts(blk, None, tail_consumes=False)
                return new_blk
            true_block = branch(st.true_block)
            false_block = branch(st.false_block)
            if true_block is st.true_block and false_block is st.false_block:
                return st
            return dataclasses.replace(st, true_block=true_block, false_block=false_block)

        if isinstance(body, s.IfStatement):
            # An `if`'s own let is held from the `if` on, and seen by nothing
            # after it.
            try:
                balanced = ensure_if(body, consumed=False, later=False)
            except _Bail:
                return body
            if not did[0]:
                return body
            self.changed = True
            return balanced

        statements = list(body.statements) if isinstance(body, e.BlockExpression) else []
        value = body.value if isinstance(body, e.BlockExpression) else body
        # A block binding exists from its declaring statement on: a path that
        # leaves before it (an early `ret`) never held it, so the accounting
        # starts after it. A parameter has no declaring statement — it is
        # held from the top.
        start = next((i + 1 for i, st in enumerate(statements)
                      if any(b.name == name for b in u.binding_lets([st]))), 0)
        try:
            new_stmts, new_value = ensure_stmts(statements[start:], value, tail_consumes=False)
        except _Bail:
            return body
        if not did[0]:
            return body
        self.changed = True
        return e.BlockExpression(body.line_ref, statements[:start] + new_stmts, new_value)


class _Bail(Exception):
    """Path-level balancing met a shape outside the exactly-once rule; the
    binding keeps its linearity-checker error."""
