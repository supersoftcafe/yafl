"""Canonical AST dump for parse() results — the PORT 2 validation contract.

One line per node, depth-first, indented by tree depth:

    <Depth spaces>TypeName|line:col:length|salient,fields

The ported parser (bootstrap) must reproduce this byte for byte over the
whole corpus. Field selection is exhaustive over everything parse() decides:
names (with @hash6), attributes, generics, types-as-spelled, literals,
match arms/guards/ranges, tuple entry names/spread, import groups. Values
that only later phases fill (resolved specs, enum caches) are excluded.
"""
from __future__ import annotations

import dataclasses

import pyast.statement as s
import pyast.expression as e
import pyast.match as m
import pyast.typespec as t


def _lr(x) -> str:
    lr = getattr(x, "line_ref", None)
    return f"{lr.line}:{lr.offset}:{lr.length}" if lr is not None else "-"


def _ty(spec) -> str:
    """A type AS SPELLED at parse time, compactly."""
    if spec is None:
        return "-"
    if isinstance(spec, t.NamedSpec):
        args = ",".join(_ty(a) for a in spec.type_params)
        return f"N({spec.name}{'<' + args + '>' if spec.type_params else ''})"
    if isinstance(spec, t.BuiltinSpec):
        return f"B({spec.type_name})"
    if isinstance(spec, t.TupleSpec):
        ents = ",".join(
            f"{en.name or ''}:{_ty(en.type)}{'=D' if en.default is not None else ''}"
            for en in spec.entries)
        return f"T({ents})"
    if isinstance(spec, t.CombinationSpec):
        return "U(" + "|".join(_ty(x) for x in spec.types) + ")"
    if isinstance(spec, t.CallableSpec):
        return f"F({_ty(spec.parameters)}->{_ty(spec.result)})"
    if isinstance(spec, t.GenericPlaceholderSpec):
        return f"G({spec.name})"
    if isinstance(spec, t.ClassSpec):
        args = ",".join(_ty(a) for a in spec.type_params)
        return f"C({spec.name}{'<' + args + '>' if spec.type_params else ''})"
    if isinstance(spec, t.EnumSpec):
        # valid_leaf_names is a frozenset — sorted for a deterministic dump.
        # (`!cx` is gone: it witnessed STAMP consistency, and there are no
        # stamps — is_complex derives from the breaker analysis on demand.)
        return f"E({spec.root_name}:{','.join(sorted(spec.valid_leaf_names))})"
    return type(spec).__name__


def _attrs(attributes: dict) -> str:
    if not attributes:
        return "-"
    parts = []
    for k in attributes:  # declaration order (dict preserves insertion)
        v = attributes[k]
        parts.append(k if v is None else f"{k}=<expr>")
    return ",".join(parts)


def dump(statements) -> str:
    out: list[str] = []

    def line(depth: int, kind: str, node, extra: str):
        out.append(f"{'  ' * depth}{kind}|{_lr(node)}|{extra}")

    def walk_values(values, depth: int):
        for lit in (values or ()):
            if isinstance(lit, m.MatchRange):
                line(depth, "Range", lit, "")
                walk_expr(lit.lo, depth + 1)
                walk_expr(lit.hi, depth + 1)
            else:
                walk_expr(lit, depth)

    def walk_pattern(pos, depth: int):
        line(depth, "Pattern", pos, f"{pos.name or ''}|{_ty(pos.type_spec)}")
        walk_values(pos.values, depth + 1)
        walk_fields(pos.fields, depth + 1)

    def walk_fields(fields, depth: int):
        for f in fields:
            line(depth, "Field", f, f.field or "")
            walk_pattern(f.pattern, depth + 1)

    def walk_expr(x, depth: int):
        if isinstance(x, e.IntegerExpression):
            line(depth, "Int", x, f"{x.value}:{x.precision}:{x.text!r}")
        elif isinstance(x, e.FloatExpression):
            line(depth, "Float", x, f"{x.value}:{x.precision}:{x.text!r}")
        elif isinstance(x, e.StringExpression):
            line(depth, "Str", x, f"{x.value!r}:{x.text!r}")
        elif isinstance(x, e.RegexExpression):
            line(depth, "Regex", x, repr(x.pattern))
        elif isinstance(x, e.NamedExpression):
            tps = ",".join(_ty(tp) for tp in x.type_params)
            line(depth, "Name", x, f"{x.name}|{tps}")
        elif isinstance(x, e.DotExpression):
            line(depth, "Dot", x, x.name if x.index is None else f"{x.name}#{x.index}")
            walk_expr(x.base, depth + 1)
        elif isinstance(x, e.CallExpression):
            line(depth, "Call", x, "")
            walk_expr(x.function, depth + 1)
            walk_expr(x.parameter, depth + 1)
        elif isinstance(x, e.TupleExpression):
            line(depth, "Tuple", x, "")
            for en in x.expressions:
                line(depth + 1, "Entry", en, f"{en.name or ''}|{'*' if en.spread else ''}")
                walk_expr(en.value, depth + 2)
        elif isinstance(x, e.WithExpression):
            line(depth, "With", x, "")
            walk_expr(x.subject, depth + 1)
            walk_expr(x.replacements, depth + 1)
        elif isinstance(x, e.TernaryExpression):
            line(depth, "Ternary", x, "")
            walk_expr(x.condition, depth + 1)
            walk_expr(x.trueResult, depth + 1)
            walk_expr(x.falseResult, depth + 1)
        elif isinstance(x, e.LambdaExpression):
            # return_type IS compared by equality (eqExpr's lamRet), and the
            # lambda-lifting passes read it, so it belongs in the dump — a
            # contract that cannot see it reports two DIFFERENT trees as equal.
            line(depth, "Lambda", x, _ty(x.return_type))
            walk_stmt(x.parameters, depth + 1)
            walk_expr(x.expression, depth + 1)
        elif isinstance(x, e.BlockExpression):
            line(depth, "Block", x, x.tag or "")
            for st in x.statements:
                walk_stmt(st, depth + 1)
            walk_expr(x.value, depth + 1)
        elif isinstance(x, m.MatchExpression):
            line(depth, "Match", x, "")
            walk_expr(x.subject, depth + 1)
            for arm in x.arms:
                line(depth + 1, "Arm", arm, "")
                walk_pattern(arm.pattern, depth + 2)
                if arm.guard is not None:
                    line(depth + 2, "Guard", arm, "")
                    for let in arm.lets:
                        walk_stmt(let, depth + 3)
                    walk_expr(arm.guard, depth + 3)
                walk_expr(arm.body, depth + 2)
        elif isinstance(x, e.BuiltinOpExpression):
            line(depth, "BuiltinOp", x, f"{x.op.value}|{_ty(x.type)}")
            walk_expr(x.params, depth + 1)
        elif isinstance(x, e.PinSetExpression):
            line(depth, "PinSet", x, "")
            walk_expr(x.subject, depth + 1)
            walk_expr(x.target, depth + 1)
            walk_expr(x.value, depth + 1)
        elif isinstance(x, e.NewEnumExpression):
            fields = ",".join(sorted(x.field_args))
            line(depth, "NewEnum", x, f"{x.root_spec_name}|{x.leaf_name}|{fields}")
            for value in x.field_args.values():
                walk_expr(value, depth + 1)
        elif isinstance(x, e.BoolExpression):
            line(depth, "Bool", x, str(x.value))
        elif isinstance(x, e.NewExpression):
            line(depth, "New", x, _ty(x.type))
            walk_expr(x.parameter, depth + 1)
        elif isinstance(x, e.ArrayReadExpression):
            line(depth, "ArrayRead", x, "")
            walk_expr(x.object, depth + 1)
            walk_expr(x.index, depth + 1)
        elif isinstance(x, e.NothingExpression):
            line(depth, "Nothing", x, "")
        elif isinstance(x, e.ConvertExpression):
            # Compile-phase only — the parser never builds one, so this case
            # is exercised by the CONVERGED-tree contract, not the parse one.
            line(depth, "Convert", x, _ty(x.target))
            walk_expr(x.inner, depth + 1)
        elif isinstance(x, e.CoalesceExpression):
            # `a ?? b`, parse-phase only: it dissolves into a match as soon as
            # the subject's type is ground, so the CONVERGED contract never
            # sees one. Subject then fallback, matching the port's order.
            line(depth, "Coalesce", x, "")
            walk_expr(x.subject, depth + 1)
            walk_expr(x.fallback, depth + 1)
        elif isinstance(x, e.LoopExpression):
            # tail_loop lowering only — exercised by the tail-stage contract.
            # The loop-carried params are NamedExpression references.
            line(depth, "Loop", x, "")
            walk_expr(x.body, depth + 1)
            for parameter in x.params:
                walk_expr(parameter, depth + 1)
        elif isinstance(x, e.RecurExpression):
            line(depth, "Recur", x, str(x.index))
            for a in x.args:
                walk_expr(a, depth + 1)
        elif isinstance(x, e.LazyExpression):
            # lower_lazy_lets only — exercised by the lazy-stage contract.
            cap = f"!cap={x.captured_class}" if x.captured_class else ""
            so = "!stub" if x.stub_only else ""
            line(depth, "Lazy", x, f"{x.stub_name}:{_ty(x.target_type)}{cap}{so}")
        else:
            line(depth, type(x).__name__, x, "")

    def walk_stmt(st, depth: int):
        if isinstance(st, s.FunctionStatement):
            gens = ",".join(g.name for g in st.type_params)
            wheres = ",".join(_ty(w) for w in st.trait_params)
            line(depth, "Fun", st,
                 f"{st.name}|{_attrs(st.attributes)}|{gens}|{_ty(st.return_type)}|{wheres}")
            walk_stmt(st.parameters, depth + 1)
            if st.body is not None:
                walk_expr(st.body, depth + 1)
        elif isinstance(st, s.DestructureStatement):
            line(depth, "Destructure", st, f"{st.name}|{_attrs(st.attributes)}|{_ty(st.declared_type)}")
            if st.default_value is not None:
                walk_expr(st.default_value, depth + 1)
            for sub in st.targets:
                walk_stmt(sub, depth + 1)
        elif isinstance(st, s.LetStatement):
            gens = ",".join(g.name for g in st.type_params)
            line(depth, "Let", st,
                 f"{st.name}|{_attrs(st.attributes)}|{gens}|{_ty(st.declared_type)}")
            if st.default_value is not None:
                walk_expr(st.default_value, depth + 1)
        elif isinstance(st, s.ClassStatement):
            kind = "Interface" if st.is_interface else "Class"
            gens = ",".join(g.name for g in st.type_params)
            parents = ",".join(_ty(p) for p in st.implements)
            wheres = ",".join(_ty(w) for w in st.trait_params)
            line(depth, kind, st,
                 f"{st.name}|{_attrs(st.attributes)}|{gens}|{parents}|{wheres}")
            walk_stmt(st.parameters, depth + 1)
            for member in st.statements:
                walk_stmt(member, depth + 1)
        elif isinstance(st, s.TraitInstanceStatement):
            gens = ",".join(g.name for g in st.type_params)
            wheres = ",".join(_ty(w) for w in st.trait_params)
            line(depth, "TraitInstance", st,
                 f"{st.name}|{st.ambient}|{gens}|{_ty(st.pattern)}|{wheres}")
            for member in st.statements:
                walk_stmt(member, depth + 1)
        elif isinstance(st, s.EnumStatement):
            gens = ",".join(g.name for g in st.type_params)
            line(depth, "Enum", st, f"{st.name}|{_attrs(st.attributes)}|{gens}|{st.has_param_list}")
            walk_stmt(st.parameters, depth + 1)
            for v in st.variants:
                walk_stmt(v, depth + 1)
        elif isinstance(st, s.TypeAliasStatement):
            gens = ",".join(g.name for g in st.type_params)
            line(depth, "Typealias", st, f"{st.name}|{gens}|{_ty(st.type)}")
        elif isinstance(st, s.ReturnStatement):
            # index = block_exits' per-return ordinal (0 before that stage).
            line(depth, "Ret", st, str(st.index))
            walk_expr(st.value, depth + 1)
        elif isinstance(st, s.IfStatement):
            line(depth, "If", st, "")
            for let in st.lets:
                walk_stmt(let, depth + 1)
            walk_expr(st.condition, depth + 1)
            for b in st.true_block:
                walk_stmt(b, depth + 1)
            for b in st.false_block:
                walk_stmt(b, depth + 1)
        elif isinstance(st, s.ElseIfStatement):
            line(depth, "ElseIf", st, "")
            for let in st.lets:
                walk_stmt(let, depth + 1)
            walk_expr(st.condition, depth + 1)
            for b in st.body:
                walk_stmt(b, depth + 1)
        elif isinstance(st, s.ElseStatement):
            line(depth, "Else", st, "")
            for b in st.body:
                walk_stmt(b, depth + 1)
        elif isinstance(st, s.ActionStatement):
            line(depth, "Action", st, "")
            walk_expr(st.action, depth + 1)
        elif isinstance(st, s.FieldAssignStatement):
            line(depth, "FieldAssign", st, "")
            walk_expr(st.target, depth + 1)
            walk_expr(st.value, depth + 1)
        else:
            line(depth, type(st).__name__, st, getattr(st, "name", ""))

    for st in statements:
        walk_stmt(st, 0)
    return "\n".join(out) + "\n"
