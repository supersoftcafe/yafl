"""`let` and destructuring bindings — including the untyped-let type refinement
(t.refine) and the constructor-parameter flattening the other kinds build on.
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
import codegen.param as cg_p
import codegen.typedecl as cg_t
import codegen.ir as cg_ir

import pyast.resolver as g
import pyast.expression as e
import pyast.typespec as t
import pyast.hints as h

import pyast.utils as u

from pyast.statement.base import Statement, NamedStatement, DataStatement, ImportGroup


@dataclass
class BindingStatement(DataStatement):
    """A `let`, of one name (LetStatement) or destructuring a tuple into several
    (DestructureStatement): the value, the type of the slot it fills, and what
    the two share."""
    _KNOWN_ATTRIBUTES: ClassVar[frozenset[str]] = frozenset({
        "terminal", "const", "lazy", "trait", "future", "linear", "final",
        "mutable", "ambient", "pinnable", "capacity",
    })

    default_value: e.Expression|None
    declared_type: t.TypeSpec|None
    # True once inference has FILLED an untyped let's type. A declared type is
    # fixed (its holes fill by refinement); an inferred one converges on the RHS
    # and must be free to WIDEN as a match/branch RHS broadens — the same
    # distinction FunctionStatement draws for its return. Provenance, not
    # identity: excluded from equality/hash.
    type_inferred: bool = field(default=False, compare=False, kw_only=True)

    def global_scope(self, root: g.Resolver) -> g.Resolver:
        # A global let's initialiser resolves like a function body: it needs the
        # trait/interface methods (operators) in scope. A function adds them
        # itself, when it compiles its body.
        return self._initialiser_resolver(super().global_scope(root))

    def slot_type(self) -> t.TypeSpec|None:
        """The type of the slot the binding fills: what its RHS converges
        toward and boxes itself against, and what codegen sizes."""
        raise NotImplementedError()

    def to_c_destructure(self, root: cg_p.RValue | None, resolver: g.Resolver = None) -> g.OperationBundle:
        raise NotImplementedError()

    def map_leaf_paths(self, make_leaf, path):
        raise NotImplementedError()

    def is_deferred_init(self) -> bool:
        """True if this let's RHS is wrapped in a closure and its slot holds a
        deferred stub rather than the value: `[lazy]` (evaluated at first
        force, on the forcer) and `[future]` (posted to the worker pool at
        bind time; a read parks until complete — or, when the pool isn't
        accepting, degrades to exactly `[lazy]`).

        Used to keep multiple compiler stages in lock-step:
        `ast_inline` skips statement-level inlining; `lower_lazy_lets`
        wraps the RHS in a `()=>expr` lambda; `NamedExpression.generate`
        returns DataPointer-typed storage (the stub pointer);
        `generate_statements` hoists stub allocation to the scope's entry.
        Any new pass that special-cases deferred lets should consult this
        predicate rather than spelling out the attribute names.
        """
        return "lazy" in self.attributes or "future" in self.attributes

    def is_future_init(self) -> bool:
        """True for `[future]` — the deferred stub whose thunk is posted to
        the worker pool at bind time. Always implies is_deferred_init."""
        return "future" in self.attributes

    def add_namespace(self, path: str):
        return self if self.name == '_' else super().add_namespace(path)

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[BindingStatement | None, list[Statement], h.Hints]:
        # A generic trait-instance let (`let [trait] _x<S,T>: … where Box<S,T>`)
        # carries a `where` clause that must be compiled. The generic scope
        # itself (S/T) is supplied by the caller via _initialiser_resolver
        # (see compiler.__stmt_scope_resolver), so do NOT re-wrap here — that
        # would shadow each placeholder and make references ambiguous.
        trts, trts_glb = u.flatten_lists(tp.compile(resolver) for tp in self.trait_params)
        dv, dv_glb, hints = self.default_value.compile(resolver, self.slot_type()) if self.default_value else (None, [], {})
        dt, dt_glb = self.declared_type.compile(resolver) if self.declared_type else (None, [])
        # A DECLARED type is fixed (refine only fills its holes); an UNTYPED let
        # converges on the RHS and must be free to widen as a match/branch RHS
        # broadens (`A`, then `A|None`) — the shared receiver-convergence step.
        declared = self.declared_type is not None and not self.type_inferred
        new_type_inferred = self.type_inferred
        # A value that cannot say all it will yet (a name in it did not
        # resolve this pass) must not be stored: its type is only the part
        # that did, and refinement only ever widens, so it would latch.
        if dv is not None and h.UNSETTLED not in hints:
            if declared:
                dt = t.refine(dt, resolver, lambda: dv.get_type(resolver))
            else:
                new_type_inferred = True
                dt = t.refine_widening(dt, resolver, lambda: dv.get_type(resolver))
        statement = dataclasses.replace(self, default_value=dv, declared_type=dt, trait_params=tuple(trts),
                                   type_inferred=new_type_inferred)
        return statement, dv_glb+dt_glb+trts_glb, hints

    def check(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> list[Error]:
        # Generic scope (S/T) is supplied by _initialiser_resolver, as in compile.
        if self.default_value and self.declared_type:
            xtype = self.default_value.get_type(resolver)
            if xtype is not None and t.assignable_in_scope(resolver, self.declared_type, xtype) is False:
                return [Error(self.line_ref, "Incorrect type")]
        err1 = self.default_value.check(resolver, self.declared_type) if self.default_value else []
        err2 = self.declared_type.check(resolver) if self.declared_type else []
        const_err: list[Error] = []
        if "const" in self.attributes:
            if self.attributes.get("const") is not None:
                const_err.append(Error(self.line_ref, "[const] takes no arguments"))
            if not e.is_literal_value(self.default_value):
                const_err.append(Error(self.line_ref, "[const] requires a literal value"))
        lazy_err: list[Error] = []
        if "lazy" in self.attributes:
            if self.attributes.get("lazy") is not None:
                lazy_err.append(Error(self.line_ref, "[lazy] takes no arguments"))
            if self.default_value is None:
                lazy_err.append(Error(self.line_ref, "[lazy] requires an initialiser"))
        if "future" in self.attributes:
            if self.attributes.get("future") is not None:
                lazy_err.append(Error(self.line_ref, "[future] takes no arguments"))
            if self.default_value is None:
                lazy_err.append(Error(self.line_ref, "[future] requires an initialiser"))
            if "lazy" in self.attributes:
                lazy_err.append(Error(self.line_ref,
                    "[lazy] and [future] are mutually exclusive — a future IS "
                    "lazy when the worker pool is busy; pick one"))
        where_err = [e for x in self.trait_params for e in x.check(resolver)]
        return (err1 + err2 + const_err + lazy_err + where_err
                + self.unknown_attribute_errors("a let"))

    def generate_lazy_alloc(self, resolver: g.Resolver) -> g.OperationBundle:
        """Stub allocation half of a `[lazy]` local let — emit at block
        entry so forward references inside other lazies see the stub
        slot pointing at a real heap object.

        Allocates the `Lazy$<irmangle>` stub, clears `flag` and `closure`
        to zero.  Closure population happens later via `generate_lazy_populate`
        at the let's original textual position.
        """
        import lowering.lazy_thunks as lt

        ir_t = self.declared_type.generate(resolver)
        lt._ir_mangle(ir_t)
        cls = lt.stub_class_name(ir_t)

        sv_stub   = cg_p.StackVariable(cg_t.DataPointer(), self.name)
        flag_f    = cg_p.ObjectField(cg_t.DataPointer(), sv_stub, cls, "flag",    None, fresh=True)
        closure_f = cg_p.ObjectField(cg_t.FunctionPointer(), sv_stub, cls, "closure", None, fresh=True)
        return g.OperationBundle(
            stack_vars=(sv_stub,),
            operations=(
                cg_o.NewObject(cls, sv_stub),
                cg_o.Move(flag_f,    cg_p.NullPointer()),
                cg_o.Move(closure_f, cg_p.ZeroOf(cg_t.FunctionPointer())),
            ),
            result_var=None,
        )

    def generate_lazy_populate(self, resolver: g.Resolver) -> g.OperationBundle:
        """Closure-population half of a `[lazy]` local let — emit at the
        let's original textual position.

        Pre-condition: `lower_lazy_lets` has wrapped the RHS in a
        `() => expr` LambdaExpression, the lambdas pass has converted it
        to a fun_t-valued expression (`DotExpression(NewExpression(...))`
        for capturing closures, `NamedExpression` for captureless ones),
        and `generate_lazy_alloc` has already emitted the stub allocation
        at block entry — so the stub stack var is bound and the slot
        points at a real heap object by the time we get here.
        """
        import lowering.lazy_thunks as lt

        ir_t = self.declared_type.generate(resolver)
        cls  = lt.stub_class_name(ir_t)

        closure_bundle = self.default_value.generate(resolver).with_prefix("closure")
        sv_stub   = cg_p.StackVariable(cg_t.DataPointer(), self.name)
        closure_f = cg_p.ObjectField(cg_t.FunctionPointer(), sv_stub, cls, "closure", None)
        ops: tuple = (cg_o.Move(closure_f, closure_bundle.result_var),)
        stack_vars: tuple = ()
        if self.is_future_init():
            # `[future]`: hand the populated stub to the worker pool. The
            # runtime helper posts a task whose callback is the per-type
            # runner bound to the stub — or does nothing when the pool is
            # saturated, degrading this binding to exactly `[lazy]`. Must
            # follow the closure Move: a worker may fire immediately.
            sv_discard = cg_p.StackVariable(cg_t.DataPointer(), "$sv_future_discard")
            post = cg_p.RuntimeInvoke(
                "future_post",
                cg_p.NewStruct((("cb", cg_p.GlobalFunction(lt.future_runner_name(ir_t), sv_stub)),)),
                cg_t.DataPointer())
            ops += (cg_o.Move(sv_discard, post, keep=True),)
            stack_vars += (sv_discard,)
        return closure_bundle + g.OperationBundle(
            stack_vars=stack_vars,
            operations=ops,
            result_var=None,
        )

    def global_codegen(self, resolver: g.Resolver) -> tuple[list[cg_ir.Global], list[cg_ir.Function]]:
        if self.is_deferred_init():
            return self.__global_codegen_lazy(resolver)

        # Non-`[lazy]` globals reach here only when `lower_lazy_lets` did
        # *not* auto-promote them — meaning `static_global_plan` (the SAME
        # routine, so decision and emission cannot disagree) produced a
        # constant emission plan: literal scalars/strings, tuples of
        # literals, and constant object GRAPHS (each nested constructor an
        # anonymous static referencing its children by address).
        if self.default_value is not None:
            plan = self.static_global_plan(resolver)
            if plan is not None:
                return plan, []

        xtype = self.get_type().generate(resolver)
        rparam: cg_p.RValue | None = None
        if self.default_value is not None:
            init = self.default_value.generate_to(resolver, self.declared_type)
            if init.operations or init.stack_vars or init.result_var is None:
                raise RuntimeError(
                    f"non-lazy global {self.name!r} produced a non-trivial "
                    f"init bundle — lower_lazy_lets should have auto-promoted "
                    f"it to [lazy].")
            rparam = init.result_var
        return [cg_ir.Global(self.name, xtype, rparam)], []

    def static_global_plan(self, resolver: g.Resolver,
                           _chasing: frozenset[str] = frozenset()) -> list[cg_ir.Global] | None:
        """The compile-time-constant emission plan for this global let: the
        Global(s) it becomes when its initialiser is a constant tree —
        nested constructors become anonymous static instances (emitted
        first, so C sees each `_data` struct before it is referenced), and
        the let's own global comes last. None when any part needs runtime
        work; the let is then `[lazy]`-promoted.

        This is BOTH the promotion predicate (lower_lazy_lets) and the
        emitter (global_codegen). Keep it one routine: the generic
        emission path cannot handle a non-trivial init, so a predicate
        that accepts more than the emitter is a codegen crash.

        `_chasing` carries the lets currently being planned further up the
        chase, so mutually-referencing globals terminate: a cycle falls back
        to the lazy path rather than recursing forever. (Cyclic STATICS are
        actually expressible in C — the tentative `_data` declarations allow
        it — but committing to one requires knowing every plan in the cycle
        succeeds, a two-phase scheme we don't need yet.)"""
        # Deferred: lets ← classdef would be an import cycle (a class's fields
        # are LetStatements); this only runs long after both initialise.
        from pyast.statement.classdef import ClassStatement
        from pyast.expression.conversion import ConvertExpression, emit_conversion
        from pyast.expression.new import NewExpression

        if self.default_value is None or self.declared_type is None:
            return None
        if self.name in _chasing:
            return None
        _chasing = _chasing | {self.name}
        out: list[cg_ir.Global] = []

        def leaf_ok(rp: cg_p.RValue) -> bool:
            # Everything a C static initialiser can hold. A GlobalVariable READ is
            # not a constant expression (its value is only known at runtime),
            # so a reference that survives to a leaf disqualifies the plan.
            if isinstance(rp, cg_p.NewStruct):
                return all(leaf_ok(v) for _, v in rp.values)
            return isinstance(rp, (cg_p.Integer, cg_p.Float, cg_p.String,
                                   cg_p.NullPointer, cg_p.ZeroOf, cg_p.StaticObjectReference))

        def instance(cls: "ClassStatement", args: list[e.Expression], hint: str) -> cg_p.StaticObjectReference | None:
            if cls.is_interface or cls.array_field(resolver) is not None:
                return None
            field_defs = list(cls.parameters.flatten())
            if len(args) != len(field_defs):
                return None
            pairs: list[tuple[str, cg_p.RValue]] = []
            for i, (arg, fd) in enumerate(zip(args, field_defs)):
                rp = rec(arg, f"{hint}$f{i}")
                if rp is None or not leaf_ok(rp):
                    return None
                pairs.append((fd.name, rp))
            out.append(cg_ir.Global(hint, cg_t.DataPointer(),
                                    cg_p.NewStruct(tuple(pairs)), object_name=cls.name))
            return cg_p.StaticObjectReference(hint)

        def rec(expr: e.Expression, hint: str) -> cg_p.RValue | None:
            # A constructor call (pre-inline) or the construction node itself
            # (post-inline) → an anonymous static instance.
            if (isinstance(expr, e.CallExpression)
                    and isinstance(expr.function, e.NamedExpression)
                    and isinstance(expr.parameter, e.TupleExpression)):
                found = resolver.find_type(expr.function.name)
                if len(found) == 1 and isinstance(found[0].statement, ClassStatement):
                    return instance(found[0].statement,
                                    [en.value for en in expr.parameter.expressions], hint)
                return None
            if (isinstance(expr, NewExpression)
                    and isinstance(expr.type, t.ClassSpec)
                    and isinstance(expr.parameter, e.TupleExpression)):
                found = resolver.find_type(expr.type.name)
                if len(found) == 1 and isinstance(found[0].statement, ClassStatement):
                    return instance(found[0].statement,
                                    [en.value for en in expr.parameter.expressions], hint)
                return None
            # A conversion (boxing into a union slot): convert the constant
            # value; only a PURE emission (no ops — e.g. a pointer variant
            # into a nullable-pointer union, None into null) stays static.
            if isinstance(expr, ConvertExpression):
                inner = rec(expr.inner, hint)
                if inner is None:
                    return None
                b = emit_conversion(inner, expr.inner.get_type(resolver), expr.target, resolver)
                if b.operations or b.stack_vars or b.result_var is None:
                    return None
                return b.result_var
            # A reference to another global let: chase its own plan. An
            # integer/float constant global ($integers::… — every bigint
            # literal becomes one) inlines its constant; a static class
            # instance is referenced by address (so user statics can
            # reference each other). Strings stay a GlobalVariable read (inlining
            # would duplicate the interned data) and fail leaf_ok at the use
            # site, as before.
            if isinstance(expr, e.NamedExpression):
                datas = resolver.find_data(expr.name)
                if (len(datas) == 1
                        and isinstance(datas[0].statement, LetStatement)
                        and datas[0].statement is not self
                        and not datas[0].statement.is_deferred_init()):
                    sub = datas[0].statement.static_global_plan(resolver, _chasing)
                    if sub is not None and sub[-1].init is not None and isinstance(
                            sub[-1].init, (cg_p.Integer, cg_p.Float, cg_p.StaticObjectReference)):
                        # The referenced let emits these globals itself; we
                        # only borrow the constant / the address.
                        return sub[-1].init
            # Anything else must generate to a single pure RValue: literals,
            # tuples of constants, unit refs (validated at the use site).
            try:
                b = expr.generate(resolver)
            except Exception:
                return None
            if b.operations or b.stack_vars or b.result_var is None:
                return None
            return b.result_var

        rp = rec(self.default_value, f"{self.name}$static")
        if rp is None or not leaf_ok(rp):
            return None
        try:
            xtype = self.get_type().generate(resolver)
        except Exception:
            # An unresolvable declared type (a NamedSpec surviving a
            # single-file compile) cannot be emitted as a static — fall back
            # to the lazy path, the same recovery rec() applies to an
            # ungenerable RHS above.
            return None
        out.append(cg_ir.Global(self.name, xtype, rp))
        return out

    def __global_codegen_lazy(self, resolver: g.Resolver) -> tuple[list[cg_ir.Global], list[cg_ir.Function]]:
        """`[lazy]` global lowering — emit a static `Lazy$<irmangle>`
        instance whose `closure` points at the lifted init function.

        Pre-condition: `lower_lazy_lets` has wrapped the RHS in a
        `() => expr` LambdaExpression, and the lambdas pass has converted
        it to a fun_t-valued NamedExpression of the lifted captureless
        function (globals can't reference function-locals, so the
        closure is always captureless).
        """
        import lowering.lazy_thunks as lt

        if self.default_value is None:
            raise ValueError(f"[lazy] global {self.name!r} requires an initialiser")

        xtype = self.get_type().generate(resolver)
        lt._ir_mangle(xtype)  # raise NotImplementedError early for unsupported types
        stub_cls = lt.stub_class_name(xtype)

        init = self.default_value.generate(resolver)
        if init.operations or init.stack_vars:
            raise ValueError(
                f"[lazy] global {self.name!r}: closure expression must reduce "
                f"to a single fun_t value — lambdas pass should have lifted "
                f"the captureless lambda.  Got default_value={type(self.default_value).__name__!r}, "
                f"ops={len(init.operations)}, stack_vars={len(init.stack_vars)}")
        closure_value = init.result_var
        assert closure_value is not None

        stub_init = cg_p.NewStruct((
            ("flag",    cg_p.NullPointer()),
            ("closure", closure_value),
            ("value",   cg_p.ZeroOf(xtype)),
        ))
        return [cg_ir.Global(
            name=self.name,
            type=cg_t.DataPointer(),
            init=stub_init,
            object_name=stub_cls,
        )], []

    def flatten(self) -> list[LetStatement]:
        return self.map_leaf_paths(lambda path: path[-1], [])


@dataclass
class LetStatement(BindingStatement):
    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        return rw.rewrite(self, replace, resolver,
            default_value=rw.opt(self.default_value, resolver, replace),
            declared_type=rw.opt(self.declared_type, resolver, replace),
            trait_params=rw.seq(self.trait_params, resolver, replace))

    def get_type(self) -> t.TypeSpec|None:
        return self.declared_type

    def slot_type(self) -> t.TypeSpec|None:
        """A plain let's slot: the declared (or inferred) type. (A
        destructure's is its TARGETS' tuple type.)"""
        return self.declared_type

    def to_c_destructure(self, root: cg_p.RValue | None, resolver: g.Resolver = None) -> g.OperationBundle:
        if root:
            # Leaf node, move the value into a stack var
            var = cg_p.StackVariable(self.get_type().generate(resolver), self.name)
            return g.OperationBundle(
                stack_vars=(var,),
                operations=(cg_o.Move(var, root),),
                result_var=None)
        else:
            # Just a value, no work, caller does it
            return g.OperationBundle()

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        # `[lazy]` lets are handled out-of-band by `generate_statements`
        # (control.py), which every scope's statements go through: it hoists
        # `generate_lazy_alloc` to the scope's entry and emits
        # `generate_lazy_populate` at the let's place.  Any other call site is
        # a bug — silently emitting only the closure-population half would
        # leave the stub unallocated and crash at force.  Surface the bug
        # instead of papering over it.
        if self.is_deferred_init():
            raise RuntimeError(
                f"[lazy] let {self.name!r} reached LetStatement.generate "
                f"directly — a scope's statements must be generated by "
                f"generate_statements, which emits a deferred let in two parts.")
        expr_bundle = self.default_value.generate_to(resolver, self.declared_type).with_prefix("expr")
        sv = cg_p.StackVariable(self.declared_type.generate(resolver), self.name)
        init_bundle = g.OperationBundle(
            stack_vars=(sv,),
            operations=(cg_o.Move(sv, expr_bundle.result_var),),
            result_var=None
        )
        unpack_bundle = self.to_c_destructure(None).with_prefix("unpack")
        return expr_bundle + init_bundle + unpack_bundle

    def map_leaf_paths(self, make_leaf, path):
        return [make_leaf(path + [self])]


@dataclass
class DestructureStatement(BindingStatement):
    targets: list[BindingStatement]

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Statement:
        return rw.rewrite(self, replace, resolver,
            default_value=rw.opt(self.default_value, resolver, replace),
            declared_type=rw.opt(self.declared_type, resolver, replace),
            targets=rw.seq(self.targets, resolver, replace))

    def get_type(self) -> t.TupleSpec:
        # A target's initialiser is the field's DEFAULT in the tuple type
        # (a function parameter's `= literal` surfaces here, into the
        # CallableSpec every call site sees).
        return t.TupleSpec(self.line_ref, [t.TupleEntrySpec(x.name, x.get_type(), x.default_value) for x in self.targets])

    def to_c_destructure(self, root: cg_p.RValue | None, resolver: g.Resolver = None) -> g.OperationBundle:
        if not root:
            # The first attempt should declare the root var
            root = cg_p.StackVariable(self.get_type().generate(resolver), self.name)
        bundles = [
            target.to_c_destructure(cg_p.StructField(root, f"_{index}"), resolver).with_prefix(f"f{index}")
            for index, target in enumerate(self.targets)
        ]
        return reduce(lambda a, b: a + b, bundles) if bundles else g.OperationBundle()

    def generate(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> g.OperationBundle:
        # The widening into the slot is an explicit ConvertExpression inserted
        # by lowering/boxing.py (generate never coerces); this only sizes the
        # slot to match.
        slot_type = self.slot_type()
        expr_bundle = self.default_value.generate_to(resolver, slot_type).with_prefix("expr")
        sv = cg_p.StackVariable(slot_type.generate(resolver), self.name)
        init_bundle = g.OperationBundle(
            stack_vars=(sv,),
            operations=(cg_o.Move(sv, expr_bundle.result_var),),
            result_var=None
        )
        # `sv` is at the un-prefixed root of init_bundle; pass it directly as
        # the destructure root rather than predicting a renamed name.
        unpack_bundle = self.to_c_destructure(sv, resolver).with_prefix("unpack")
        return expr_bundle + init_bundle + unpack_bundle

    def add_namespace(self, path: str):
        x: DestructureStatement = checked_cast(DestructureStatement, super().add_namespace(path))
        return dataclasses.replace(x, targets=[l.add_namespace(path) for l in self.targets])

    def slot_type(self) -> t.TypeSpec|None:
        # The TARGETS' tuple type, not the RHS's own: an annotated target may be
        # WIDER than its entry (`(s: String|None, n) = (None, 7)`, the shape a
        # |>-lambda binds) — each RHS node boxes itself toward it. Only once
        # every target is typed: while a target still infers, the parent type
        # is being derived FROM the RHS and must not be fed back as its
        # expected, so the declared type stands in.
        slot = self.get_type()
        if any(entry.type is None for entry in slot.entries):
            return self.declared_type
        return slot

    def compile(self, resolver: g.Resolver, func_ret_type: t.TypeSpec | None) -> tuple[DestructureStatement, list[Statement], h.Hints]:
        statement, stmt_glb, hints = super().compile(resolver, func_ret_type)
        # Propagate the parent tuple's entry types onto the targets. A target
        # with no type adopts the entry's (which may itself still be a generic
        # placeholder, needed inside a generic body) and is thereafter INFERRED:
        # it keeps tracking the entry via t.refine_widening, so a hole keeps
        # filling AND a late field-wise broaden (`A`, then `A|None`) propagates.
        # A target with its own ANNOTATION keeps it — refined only (holes fill),
        # never overwritten, never widened.
        parent_type = statement.declared_type
        targets = statement.targets
        if isinstance(parent_type, t.TupleSpec) and len(parent_type.entries) == len(targets):
            def _refine(tgt, entry):
                if entry.type is None:
                    return tgt
                if tgt.declared_type is None:
                    # Adopting the entry's type IS inference: mark it, so the
                    # target keeps tracking the entry if it later WIDENS (a
                    # field-wise broadened tuple settling a pass late).
                    return dataclasses.replace(tgt, declared_type=entry.type, type_inferred=True)
                new_dt = (t.refine_widening(tgt.declared_type, resolver, lambda: entry.type)
                          if tgt.type_inferred
                          else t.refine(tgt.declared_type, resolver, lambda: entry.type))
                if new_dt is not tgt.declared_type:
                    return dataclasses.replace(tgt, declared_type=new_dt)
                return tgt
            targets = [_refine(tgt, entry) for tgt, entry in zip(targets, parent_type.entries)]
            statement = dataclasses.replace(statement, targets=targets)
        results = [x.compile(resolver, None) for x in statement.targets]
        tgts = [x[0] for x in results]
        tgts_glb = [g for x in results for g in x[1]]
        statement = dataclasses.replace(statement, targets=tgts)
        return checked_cast(DestructureStatement, statement), stmt_glb+tgts_glb, h.merge(hints, *(x[2] for x in results))

    def map_leaf_paths(self, make_leaf, path):
        return [make_leaf(path + [entry]) for target in self.targets for entry in target.flatten()]
