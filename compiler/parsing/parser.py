from __future__ import annotations

import dataclasses
import re
from functools import reduce

from typing import Any, Generic, TypeVar

import pyast.expression as e
import pyast.resolver as g
import pyast.rewrite as rw
import pyast.match as m
import pyast.statement as s
import pyast.typespec as t
import parsing.parselib as p
import pyast.utils


_INT_PREFIXES = {"0x": 16, "0X": 16, "0b": 2, "0B": 2, "0o": 8, "0O": 8}
_INT_SUFFIXES = (("i8", 8), ("i16", 16), ("i32", 32), ("i64", 64))
_DIGITS = "0123456789abcdef"


def _decode_int(lexeme: str) -> tuple[int, int, str | None]:
    """(value, precision, error) for an integer lexeme: the radix from a
    `0x`/`0b`/`0o` prefix in either case, the precision from an i8/i16/i32/i64
    suffix (0 = bigint), and underscores ignored. Every other character must
    be a digit of the radix, and there must be at least one."""
    radix = _INT_PREFIXES.get(lexeme[:2], 10)
    size, suffix = next(((size, len(sfx)) for sfx, size in _INT_SUFFIXES
                         if lexeme.endswith(sfx)), (0, 0))
    digits = lexeme[0 if radix == 10 else 2:len(lexeme) - suffix].replace("_", "")
    if any(_DIGITS.find(c.lower()) not in range(radix) for c in digits):
        return 0, 0, "invalid digit in integer literal"
    if not digits:
        return 0, 0, "integer literal has no digits"
    return int(digits, radix), size, None


# A float lexeme with its f32/f64 suffix cut: the tokenizer lets any letters
# follow a number, so this is where `1e5e5` and `1.5f16` stop.
_FLOAT_LEXEME = re.compile(r"[0-9_]+(?:\.[0-9_]*)?(?:[eE][+-]?[0-9][0-9_]*)?")


def __integer() -> p.Parser[e.Expression]:
    def _p(tokens: list[p.Token]) -> p.Result[e.IntegerExpression]:
        match tokens:
            case[head, *tail] if head.kind == p.TokenKind.NUMBER:
                # Only integers remain: `__float` is tried first.
                value, size, err = _decode_int(head.value)
                if err is not None:
                    return p.Result.error(err, tail, head.line_ref)
                return p.Result.ok(e.IntegerExpression(head.line_ref, value, size, head.value), tail, head.line_ref)
        return p.Result.none(tokens, tokens[0].line_ref)
    return p.Parser(_p)


def __float() -> p.Parser[e.Expression]:
    def _p(tokens: list[p.Token]) -> p.Result[e.FloatExpression]:
        match tokens:
            case[head, *tail] if head.kind == p.TokenKind.NUMBER:
                value = head.value
                # Hex/bin/oct prefixes are integer literals only (a hex literal
                # may legitimately contain 'e'/'E' as a digit).
                if value.startswith(("0x", "0X", "0b", "0B", "0o", "0O")):
                    return p.Result.none(tokens, tokens[0].line_ref)
                # A token is a float if it has a decimal point, an exponent,
                # or an explicit f32/f64 suffix.
                has_dot = "." in value
                has_exp = "e" in value or "E" in value
                ends_f32 = value.endswith("f32")
                ends_f64 = value.endswith("f64")
                if not (has_dot or has_exp or ends_f32 or ends_f64):
                    return p.Result.none(tokens, tokens[0].line_ref)
                # Strip the precision suffix. An unsuffixed literal carries the
                # `0` "unspecified" sentinel (defaults to float64, but may be
                # narrowed to its context by FloatExpression.compile); an
                # explicit suffix is authoritative.
                if ends_f32:
                    precision, num_str = 32, value[:-3]
                elif ends_f64:
                    precision, num_str = 64, value[:-3]
                else:
                    precision, num_str = 0, value
                if not _FLOAT_LEXEME.fullmatch(num_str):
                    return p.Result.error("invalid float literal", tail, head.line_ref)
                return p.Result.ok(
                    e.FloatExpression(head.line_ref, float(num_str.replace("_", "")), precision,
                                      head.value),
                    tail, head.line_ref)
        return p.Result.none(tokens, tokens[0].line_ref)
    return p.Parser(_p)

_STRING_ESCAPES = {
    'n': '\n', 'r': '\r', 't': '\t', '0': '\0',
    '\\': '\\', '"': '"', "'": "'",
    # `\{` opens no slot in an interpolated string; `\}` is accepted though a
    # `}` outside a slot is plain text anyway. Both decode in plain strings
    # too, so a literal means the same with or without its `$`.
    '{': '{', '}': '}',
}

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

def _codepoint_char(hexpart: str) -> tuple[str, str | None]:
    """Turn a hex codepoint into its single character, rejecting out-of-range
    and surrogate values so the decoded string is always a valid Unicode scalar
    sequence (and therefore valid UTF-8 once encoded)."""
    cp = int(hexpart, 16)
    if cp > 0x10FFFF:
        return "", f"codepoint U+{cp:X} is out of range (max U+10FFFF)"
    if 0xD800 <= cp <= 0xDFFF:
        return "", f"codepoint U+{cp:X} is a UTF-16 surrogate, not a scalar value"
    return chr(cp), None

def _unescape_string(raw: str) -> tuple[str, str | None]:
    """Decode yafl string escapes. Returns (decoded, error) — error is None on
    success. Beyond the simple escapes in `_STRING_ESCAPES`, three forms denote a
    Unicode codepoint (encoded to UTF-8 downstream): `\\xNN` (exactly two hex
    digits, U+0000–U+00FF), `\\uXXXX` (exactly four hex digits), and `\\u{…}`
    (one to six hex digits, the full scalar range)."""
    out: list[str] = []
    i = 0
    while i < len(raw):
        c = raw[i]
        if c != '\\':
            out.append(c)
            i += 1
            continue
        if i + 1 >= len(raw):
            return "", "dangling backslash in string literal"
        nxt = raw[i+1]
        if nxt == 'x':
            hexpart = raw[i+2:i+4]
            if len(hexpart) != 2 or any(ch not in _HEX_DIGITS for ch in hexpart):
                return "", "\\x escape needs exactly two hex digits"
            out.append(chr(int(hexpart, 16)))
            i += 4
            continue
        if nxt == 'u':
            if i + 2 < len(raw) and raw[i+2] == '{':
                close = raw.find('}', i+3)
                if close == -1:
                    return "", "unterminated \\u{…} escape"
                hexpart = raw[i+3:close]
                if not (1 <= len(hexpart) <= 6) or any(ch not in _HEX_DIGITS for ch in hexpart):
                    return "", "\\u{…} escape needs one to six hex digits"
                ch, err = _codepoint_char(hexpart)
                if err is not None:
                    return "", err
                out.append(ch)
                i = close + 1
                continue
            hexpart = raw[i+2:i+6]
            if len(hexpart) != 4 or any(ch not in _HEX_DIGITS for ch in hexpart):
                return "", "\\u escape needs exactly four hex digits (or use \\u{…})"
            ch, err = _codepoint_char(hexpart)
            if err is not None:
                return "", err
            out.append(ch)
            i += 6
            continue
        if nxt not in _STRING_ESCAPES:
            return "", f"unknown string escape: \\{nxt}"
        out.append(_STRING_ESCAPES[nxt])
        i += 2
    return "".join(out), None


def __string() -> p.Parser[e.Expression]:
    def _p(tokens: list[p.Token]) -> p.Result[e.StringExpression]:
        match tokens:
            case[head, *tail] if head.kind == p.TokenKind.STRING:
                value = head.value
                if not value.endswith('"'):
                    return p.Result.error("string missing quote", tail, head.line_ref)
                decoded, err = _unescape_string(value[1:len(value)-1])
                if err is not None:
                    return p.Result.error(err, tail, head.line_ref)
                return p.Result.ok(e.StringExpression(head.line_ref, decoded, head.value), tail, head.line_ref)
        return p.Result.none(tokens, tokens[0].line_ref)
    return p.Parser(_p)


def __char() -> p.Parser[e.Expression]:
    """A single-quote char literal. Decoded exactly like a string (same
    escapes), then required to be exactly one codepoint; its value is that
    codepoint as an Int32 — there is no `char` type, and every Unicode scalar
    fits in Int32. `'A'` is therefore identical to `65i32`."""
    def _p(tokens: list[p.Token]) -> p.Result[e.IntegerExpression]:
        match tokens:
            case[head, *tail] if head.kind == p.TokenKind.CHAR:
                value = head.value
                if len(value) < 2 or not value.endswith("'"):
                    return p.Result.error("char literal missing closing quote", tail, head.line_ref)
                decoded, err = _unescape_string(value[1:len(value)-1])
                if err is not None:
                    return p.Result.error(err, tail, head.line_ref)
                if len(decoded) != 1:
                    return p.Result.error(
                        "char literal must contain exactly one character", tail, head.line_ref)
                # RULED (2026-07-04, superseding an earlier fluid-literals
                # direction): a char literal IS an Int32 literal — 'a' is
                # 97i32, exactly. No literal converts to anything: 37 is Int,
                # 37i32 is Int32, 12.5 is Float64. Type what you mean.
                return p.Result.ok(e.IntegerExpression(head.line_ref, ord(decoded), 32, head.value),
                                   tail, head.line_ref)
        return p.Result.none(tokens, tokens[0].line_ref)
    return p.Parser(_p)


def __regex() -> p.Parser[e.Expression]:
    r"""`re"pattern"` — a RAW regex literal: the pattern between the quotes is
    handed to the engine byte-for-byte (no yafl escape decoding), so `\d`
    is written with one backslash. Validation and interning happen in
    lowering/regexes.py."""
    def _p(tokens: list[p.Token]) -> p.Result[e.RegexExpression]:
        match tokens:
            case[head, *tail] if head.kind == p.TokenKind.REGEX:
                value = head.value
                if not value.endswith('"') or len(value) < 4:
                    return p.Result.error("regex literal missing closing quote", tail, head.line_ref)
                return p.Result.ok(e.RegexExpression(head.line_ref, value[3:-1]), tail, head.line_ref)
        return p.Result.none(tokens, tokens[0].line_ref)
    return p.Parser(_p)


def __interp() -> p.Parser[e.Expression]:
    """`$"text {expr} text {expr, spec}"` — an interpolated string. A literal
    with no slot is an ordinary string literal."""
    def _p(tokens: list[p.Token]) -> p.Result[e.Expression]:
        match tokens:
            case[head, *tail] if head.kind == p.TokenKind.INTERP:
                value = head.value
                if len(value) < 3 or not value.endswith('"'):
                    return p.Result.error("interpolated string missing quote", tail, head.line_ref)
                parts, err = _split_interpolation(value[2:-1], head)
                if err is not None:
                    return p.Result(None, tail, head.line_ref, [err])
                if not any(isinstance(part, e.InterpolationSlot) for part in parts):
                    return p.Result.ok(e.StringExpression(head.line_ref, "".join(parts), value),
                                       tail, head.line_ref)
                return p.Result.ok(e.InterpolatedStringExpression(head.line_ref, parts, value),
                                   tail, head.line_ref)
        return p.Result.none(tokens, tokens[0].line_ref)
    return p.Parser(_p)


def _skip_quoted(body: str, i: int) -> int:
    """`body[i]` opens a string or char literal: the index just past its
    closing quote, or -1 when it has none."""
    quote = body[i]
    i += 1
    while i < len(body):
        if body[i] == '\\':
            i += 2
        elif body[i] == quote:
            return i + 1
        else:
            i += 1
    return -1


def _spec_comma(slot: str) -> int:
    """The index of the comma that starts a slot's spec — the first `,`
    outside brackets and literals — or -1. An expression has no unbracketed
    comma of its own, so nothing in it is ever mistaken for the separator."""
    depth = 0
    i = 0
    while i < len(slot):
        c = slot[i]
        if c in '"\'':
            end = _skip_quoted(slot, i)
            if end < 0:
                return -1
            i = end
            continue
        if c in '([':
            depth += 1
        elif c in ')]':
            depth -= 1
        elif c == ',' and depth == 0:
            return i
        i += 1
    return -1


# The whitespace trimmed from a slot's expression and spec (System::trim's set).
_TRIM = " \t\n\r"


def _split_interpolation(body: str, head: p.Token) -> tuple[list, p.Error | None]:
    """Split an interpolated string's body (between the quotes) into decoded
    text pieces and slots. Each slot's expression is tokenized and parsed on
    its own, its tokens placed at their real columns in the source line."""
    line_ref = head.line_ref
    # The column of body[0]: the token's own column, past `$"`.
    base = line_ref.offset + 2
    def at(index: int, length: int) -> p.LineRef:
        return p.LineRef(line_ref.filename, line_ref.line, base + index, length)

    parts: list = []
    raw: list[str] = []
    def flush() -> p.Error | None:
        if raw:
            decoded, err = _unescape_string("".join(raw))
            if err is not None:
                return p.Error(line_ref, err)
            raw.clear()
            if decoded:
                if parts and isinstance(parts[-1], str):
                    parts[-1] += decoded
                else:
                    parts.append(decoded)
        return None

    i = 0
    while i < len(body):
        c = body[i]
        if c == '\\':
            raw.append(body[i:i+2])
            i += 2
            continue
        if c != '{':
            raw.append(c)
            i += 1
            continue
        if (err := flush()) is not None:
            return parts, err
        # The slot runs to the first `}` outside its string and char literals.
        j = i + 1
        while j < len(body) and body[j] != '}':
            if body[j] in '"\'':
                end = _skip_quoted(body, j)
                if end < 0:
                    return parts, p.Error(at(j, 1), "unterminated literal in interpolation slot")
                j = end
            elif body[j] == '{':
                return parts, p.Error(at(j, 1), "`{` inside an interpolation slot — "
                                             "write `\\{` for a literal brace")
            else:
                j += 1
        if j >= len(body):
            return parts, p.Error(at(i, 1), "unterminated interpolation slot — "
                                         "write `\\{` for a literal brace")
        slot = body[i+1:j]
        comma = _spec_comma(slot)
        text = slot if comma < 0 else slot[:comma]
        spec: str | None = None
        if comma >= 0:
            # The spec is the text after the comma, spaces around it trimmed
            # before its escapes decode (so a written `\t` survives).
            spec_text = slot[comma+1:].strip(_TRIM)
            if not spec_text:
                return parts, p.Error(at(i + 1 + comma, 1), "empty format spec after `,`")
            spec, err = _unescape_string(spec_text)
            if err is not None:
                return parts, p.Error(at(i + 1 + comma + 1, len(slot) - comma - 1), err)
        if not text.strip(_TRIM):
            return parts, p.Error(at(i, j - i + 1), "empty interpolation slot")
        expression, err = _parse_slot(text, at(i + 1, len(text)), head.indent)
        if err is not None:
            return parts, err
        parts.append(e.InterpolationSlot(at(i, j - i + 1), expression, spec, text.strip(_TRIM)))
        i = j + 1
    if (err := flush()) is not None:
        return parts, err
    return parts, None


def _parse_slot(text: str, start: p.LineRef, indent: int) -> tuple[e.Expression | None, p.Error | None]:
    """A slot's expression, tokenized and parsed alone. `start` is where its
    first character sits in the source; every token is moved there."""
    from parsing.tokenizer import tokenize
    tokens = [dataclasses.replace(tok, indent=indent,
                  line_ref=p.LineRef(start.filename, start.line, start.offset + tok.line_ref.offset - 1,
                                     tok.line_ref.length))
              for tok in tokenize(text, start.filename)]
    nested = next((tok for tok in tokens if tok.kind == p.TokenKind.INTERP), None)
    if nested is not None:
        return None, p.Error(nested.line_ref, "an interpolated string inside an interpolation slot — "
                                              "bind it with `let` first")
    result = parse_expression(tokens)
    if result.errors:
        return None, result.errors[0]
    if result.value is None or result.tokens[0].kind != p.TokenKind.EOF:
        where = result.tokens[0].line_ref if result.tokens else start
        return None, p.Error(where, "could not parse the interpolation slot as one expression")
    return result.value, None


def __named() -> p.Parser[e.Expression]:
    def _p(tokens: list[p.Token]) -> p.Result[e.NamedExpression]:
        match tokens:
            case[head, *tail] if head.kind == p.TokenKind.IDENTIFIER:
                return p.Result.ok(e.NamedExpression(head.line_ref, head.value), tail, head.line_ref)
        return p.Result.none(tokens, tokens[0].line_ref)
    return p.Parser(_p)


def __to_flat_list[_T](value: list[list[_T]]) -> list[_T]:
    return [Y for X in value for Y in X]


def __to_dot_op(result: p.Result[e.Expression], tokens: list[p.Token]) -> p.Result:
    # `.name` -> a transformer wrapping its left operand in a DotExpression. The
    # dot target must be an identifier (this was the former __to_dot_path check).
    name = result.value
    if not isinstance(name, e.NamedExpression):
        return p.Result(None, result.tokens, result.line_ref,
                        result.errors + [e.Error(name.line_ref, "Must be an identifier")])
    return p.Result(lambda left: e.DotExpression(name.line_ref, left, name.name),
                    result.tokens, result.line_ref, result.errors)


def __to_named_fully_qualified(value: tuple[e.NamedExpression, list[e.NamedExpression], list[t.TypeSpec]]) -> e.Expression:
    first, path, type_params = value
    # The name as written spans from its first token to its last (`System::length`),
    # when they share a line; a path broken across lines is marked by its first token.
    expression = e.NamedExpression(_span_between(first.line_ref, path[-1].line_ref if path else first.line_ref),
                             "::".join(ne.name for ne in ([first] + path)), type_params=tuple(type_params))
    return expression


def __to_pin_set(result, tokens: list[p.Token]) -> p.Result[e.Expression]:
    # `__builtin_pin_set__(obj, obj.field, value)`: three positional arguments.
    # What they must be is the checker's (PinSetExpression.check).
    params_tuple = result.value
    entries = params_tuple.expressions
    if len(entries) != 3 or any(en.name is not None or en.spread for en in entries):
        return p.Result.error("__builtin_pin_set__ takes three arguments: (obj, obj.field, value)",
                              tokens, params_tuple.line_ref)
    obj, target, value = (en.value for en in entries)
    # The node sits at its first argument; what encloses it (a `match` over it)
    # starts at the `__builtin_pin_set__` token, like any other expression.
    return p.Result(e.PinSetExpression(result.line_ref, obj, target, value),
                    result.tokens, tokens[0].line_ref, result.errors)


def __to_builtin_op(result, tokens: list[p.Token]) -> p.Result[e.Expression]:
    type_spec, params_tuple = result.value
    if not params_tuple.expressions:
        return p.Result.error("__builtin_op__ first parameter must be a string",
                              tokens, params_tuple.line_ref)
    op = params_tuple.expressions[0]
    if not isinstance(op.value, e.StringExpression):
        return p.Result.error("__builtin_op__ first parameter must be a string",
                              tokens, op.value.line_ref)
    # A bare builtin name (`<bool>`, `<int64>`) stays a BuiltinSpec — those
    # identifiers are not YAFL-level names and must not resolve as such. Any
    # other spelling is an ordinary type: an op like new_pinned declares a
    # full `T` result.
    _BUILTINS = {"bigint", "str", "bool", "int8", "int16", "int32", "int64",
                 "float32", "float64"}
    if isinstance(type_spec, t.NamedSpec) and not type_spec.type_params \
            and type_spec.name in _BUILTINS:
        type_spec = t.BuiltinSpec(result.line_ref, type_spec.name)
    expression = e.BuiltinOpExpression(result.line_ref, type_spec, op.value, params_tuple.trim_left(1))
    return p.Result(expression, result.tokens, result.line_ref, result.errors)


def __to_call_op(value: e.Expression, line_ref: p.LineRef):
    # `(arguments)` -> a transformer applying its left operand as the callee.
    arguments = value
    line = line_ref
    return lambda left: e.CallExpression(line, left, arguments)


def __to_index_op(value: e.Expression, line_ref: p.LineRef) -> object:
    # `[i]` -> a transformer lowering to the `[]` operator: ``[]``(left, i),
    # exactly as `left + right` lowers to `+`(left, right). Nothing is
    # auto-generated for arrays here; resolution finds whatever ``[]`` is in
    # scope, like any other operator.
    idx = value
    line = line_ref
    def wrap(left: e.Expression) -> e.Expression:
        return e.CallExpression(line,
            e.NamedExpression(line, "`[]`"),
            e.TupleExpression(line, [
                e.TupleEntryExpression.invented(None, left),
                e.TupleEntryExpression.invented(None, idx)]))
    return wrap


def __to_invokes(value: tuple[e.Expression, list]) -> e.Expression:
    # A primary expression followed by a left-associative chain of postfix
    # operators — `.field`, `(...)`, `[...]` — that interleave freely, so
    # `f().g()`, `a().b`, `m()[0].x` all parse. Each op parsed to an Expr->Expr
    # closure (see __to_dot_op/__to_call_op/__to_index_op), so folding is just
    # left-to-right application — no per-op tag or discrimination needed.
    left_expr, ops = value
    expr = reduce(lambda acc, op: op(acc), ops, left_expr)
    return expr


def __placeholder_entries(function: e.Expression) -> list[int]:
    """Indices of top-level `_` placeholder arguments when `function` is a
    call — the `x |> f(a, _)` stage form. Only the stage call's own argument
    list is searched: a `_` nested deeper is not a placeholder."""
    if not (isinstance(function, e.CallExpression)
            and isinstance(function.parameter, e.TupleExpression)):
        return []
    return [i for i, entry in enumerate(function.parameter.expressions)
            if isinstance(entry.value, e.NamedExpression) and entry.value.name == "_"]


# The name of a pipeline's intermediate: `$pipe@<position hash>`. A name no
# source can spell, so nothing in the piped value can resolve to it.
_PIPE_TEMP_PREFIX = "$pipe@"


def __pipe_stage(last_result: e.Expression, function: e.Expression,
             pipeline_errors: list[p.Error]) -> e.Expression:
    # The parser keeps the pipeline as written; parse() lowers it (lower_pipe).
    # A stage has ONE hole for the piped value to fill.
    if len(__placeholder_entries(function)) > 1:
        pipeline_errors.append(p.Error(function.line_ref,
            "at most one `_` placeholder per pipeline stage"))
        return last_result
    return e.PipeExpression(function.line_ref, last_result, function)


def __pipe_binds_subject(function: e.Expression) -> bool:
    """Whether a stage lowers to blocks that bind the piped value (a lambda,
    or a call with one `_` placeholder) rather than to a call of the stage."""
    return isinstance(function, e.LambdaExpression) or len(__placeholder_entries(function)) == 1


def lower_pipe(last_result: e.Expression, function: e.Expression) -> e.Expression:
    """`last_result |> function`, lowered."""
    # `l |> f(a, _)`: the `_` placeholder receives the piped value — a
    # point-free stage. Same capture-avoiding shape as the lambda case
    # below: bind `l` to a fresh path-derived name OUTSIDE the call, then
    # substitute that name for the placeholder.
    holes = __placeholder_entries(function)
    if len(holes) == 1:
        line_ref = function.line_ref
        tmp = f"{_PIPE_TEMP_PREFIX}{line_ref.hash6()}"
        entries = list(function.parameter.expressions)
        entries[holes[0]] = dataclasses.replace(
            entries[holes[0]], value=e.NamedExpression(line_ref, tmp))
        call = dataclasses.replace(function,
            parameter=dataclasses.replace(function.parameter, expressions=entries))
        return e.BlockExpression(line_ref,
            [s.LetStatement(line_ref, tmp, None, {}, (), last_result, None)], call)
    # `l |> (a, b) => body` is a beta-redex: lower it to BLOCKS binding the
    # lambda's parameters from `l` and running the body inline — not a
    # call. No closure is created, a piped TUPLE value binds its entries
    # positionally through the ordinary destructure (the "let without
    # let"), and a linear value pipes through without tripping the
    # nested-function capture rule.
    #
    # Substitution is CAPTURE-AVOIDING: lambda parameters scope to the
    # lambda's body only, so they must not be visible to `l` (the argument
    # belongs to the enclosing scope — `x |> (x) => …` reads the OUTER x).
    # Hence two blocks: the outer binds `l` to a fresh path-derived
    # intermediate (unique by construction — nothing in `l` can resolve to
    # it), the inner binds the parameters from that intermediate.
    if isinstance(function, e.LambdaExpression):
        line_ref = function.line_ref
        tmp = f"{_PIPE_TEMP_PREFIX}{line_ref.hash6()}"
        targets = function.parameters.targets
        binder: s.Statement = (
            dataclasses.replace(targets[0], default_value=e.NamedExpression(line_ref, tmp))
            if len(targets) == 1
            else dataclasses.replace(function.parameters, default_value=e.NamedExpression(line_ref, tmp)))
        inner = e.BlockExpression(line_ref, [binder], function.expression)
        return e.BlockExpression(line_ref,
            [s.LetStatement(line_ref, tmp, None, {}, (), last_result, None)], inner)
    # Wrap last result in a tuple, just-in-case it isn't a tuple already.
    parameter = last_result if isinstance(last_result, e.TupleExpression)\
        else e.TupleExpression(last_result.line_ref, [e.TupleEntryExpression.invented(None, last_result)])
    call = e.CallExpression(function.line_ref, function, parameter)
    return call


# str_concat_n's fixed operand arrays (yafllib/str.c, lowering/string_concat.py).
_CONCAT_CAP = 16


def lower_interpolation(x: e.InterpolatedStringExpression) -> e.Expression:
    """`$"a{x}b{y:s}"`, lowered to `str_concat_n("a", show(x), "b", show(y, "s"))`.

    `show` is resolved where the string is written, as `"a" + show(x)` would
    be. The join is ONE exact-size concatenation, grouped by the runtime's
    operand cap. str_concat_n checks that every operand is a String
    (BuiltinOpExpression.check), so a `show` that answers something else is
    an error, phrased through the call's origin as the slot the user wrote."""
    return _concat_of(x.line_ref, [
        e.StringExpression(x.line_ref, part) if isinstance(part, str) else
        e.CallExpression(part.line_ref, e.NamedExpression(part.line_ref.invented(), "show"),
            e.TupleExpression(part.line_ref,
                [e.TupleEntryExpression.invented(None, part.expression)]
                + ([] if part.spec is None else
                   [e.TupleEntryExpression.invented(None, e.StringExpression(part.line_ref, part.spec))])),
            origin=e.InterpolationOrigin(part.text))
        for part in x.parts])


def _concat_of(line_ref: p.LineRef, operands: list[e.Expression]) -> e.Expression:
    if len(operands) == 1:
        return operands[0]
    if len(operands) > _CONCAT_CAP:
        return _concat_of(line_ref, [_concat_of(line_ref, operands[:_CONCAT_CAP])] + operands[_CONCAT_CAP:])
    count = e.IntegerExpression(line_ref, len(operands), 32)
    return e.BuiltinOpExpression(line_ref, t.BuiltinSpec(line_ref, "str"), e.StringExpression(line_ref, "str_concat_n"),
        e.TupleExpression(line_ref, [e.TupleEntryExpression.invented(None, v) for v in [count] + operands]))


def __invert_operand(expression: e.Expression) -> e.Expression | None:
    """If `expression` is a unary `~x`, return `x`, else None. Used to fold
    `a & ~b` into the single-pass `` `&~`(a, b) `` at parse time."""
    if (isinstance(expression, e.CallExpression)
            and isinstance(expression.function, e.NamedExpression)
            and expression.function.name == "`~`"
            and isinstance(expression.parameter, e.TupleExpression)
            and len(expression.parameter.expressions) == 1):
        return expression.parameter.expressions[0].value
    return None


def __at_line(result: p.Result[str], tokens: list[p.Token]) -> p.Result[tuple[str, p.LineRef]]:
    """An operator with where it is written: its name is a use there. (`&`
    flattens it into the entry: `(op, line, right)`.)"""
    return p.Result((result.value, result.line_ref), result.tokens, result.line_ref, result.errors)


def __operator(w: str | list[str]) -> p.Parser[tuple[str, p.LineRef]]:
    return p.sym(w) >> __at_line


def __to_call_operators(result: p.Result[tuple[e.Expression, list[tuple[str, p.LineRef, e.Expression]]]], tokens: list[p.Token]) -> p.Result[e.Expression]:
    """`a op b` → `op`(a, b). The call is where the expression starts; the
    operator's name is where the operator is written, so each operator of a
    chain is a use of its own."""
    def accumulate(left: e.Expression, entry: tuple[str, p.LineRef, e.Expression]):
        op, op_line, right = entry
        line = tokens[0].line_ref
        # `a & ~b` is `&~` — recognise it here so it lowers to the runtime's
        # single-pass andnot rather than a separate complement then and. AND is
        # commutative, so `~a & b` is `&~`(b, a) too; only fold when exactly
        # one side is `~` (both-inverted is NOR, handled by the right side).
        if op == "&":
            def _andnot(x: e.Expression, y: e.Expression) -> e.Expression:
                return e.CallExpression(line,
                    e.NamedExpression(op_line, "`&~`"),
                    e.TupleExpression(line, [
                            e.TupleEntryExpression.invented(None, x),
                            e.TupleEntryExpression.invented(None, y)
                        ]))
            inner_right = __invert_operand(right)
            if inner_right is not None:
                return _andnot(left, inner_right)          # a & ~b -> `&~`(a, b)
            inner_left = __invert_operand(left)
            if inner_left is not None:
                return _andnot(right, inner_left)          # ~a & b -> `&~`(b, a)
        return e.CallExpression(line,
            e.NamedExpression(op_line, f"`{op}`"),
            e.TupleExpression(line, [
                    e.TupleEntryExpression.invented(None, left),
                    e.TupleEntryExpression.invented(None, right)
                ]))
    left_expr, right_list = result.value
    expr = reduce(accumulate, right_list, left_expr)
    return p.Result(expr, result.tokens, result.line_ref, result.errors)


def __to_bind_or_pipeline(result: p.Result[tuple[e.Expression, list[tuple[str, p.LineRef, e.Expression]]]], tokens: list[p.Token]) -> p.Result[e.Expression]:
    """The shared `?>`/`|>` level: fold left, dispatching per operator —
    `?>` is an ordinary operator call, `|>` is the pipeline stage lowering
    (placeholder substitution / lambda beta-redex, __pipe_stage)."""
    pipeline_errors: list[p.Error] = []

    def accumulate(left: e.Expression, entry: tuple[str, p.LineRef, e.Expression]) -> e.Expression:
        op, op_line, right = entry
        if op == "|>":
            return __pipe_stage(left, right, pipeline_errors)
        line = tokens[0].line_ref
        return e.CallExpression(line,
            e.NamedExpression(op_line, f"`{op}`"),
            e.TupleExpression(line, [
                    e.TupleEntryExpression.invented(None, left),
                    e.TupleEntryExpression.invented(None, right)]))

    left_expr, right_list = result.value
    expression = reduce(accumulate, right_list, left_expr)
    return p.Result(expression, result.tokens, result.line_ref, result.errors + pipeline_errors)


def __to_negate(result: p.Result[e.Expression], tokens: list[p.Token]) -> p.Result[e.Expression]:
    expression = result.value
    if isinstance(expression, (e.IntegerExpression, e.FloatExpression)):
        folded = dataclasses.replace(expression, value=-expression.value, text="-" + expression.text)
        return p.Result(folded, result.tokens, result.line_ref, result.errors)
    line = result.line_ref
    negated = e.CallExpression(line,
        e.NamedExpression(line, "`-`"),
        e.TupleExpression(line, [
            e.TupleEntryExpression.invented(None, expression),
        ]))
    return p.Result(negated, result.tokens, result.line_ref, result.errors)


def __to_not(value: e.Expression, line_ref: p.LineRef) -> e.Expression:
    line = line_ref
    notted = e.CallExpression(line,
        e.NamedExpression(line, "`!`"),
        e.TupleExpression(line, [
            e.TupleEntryExpression.invented(None, value),
        ]))
    return notted


def __to_invert(value: e.Expression, line_ref: p.LineRef) -> e.Expression:
    line = line_ref
    inverted = e.CallExpression(line,
        e.NamedExpression(line, "`~`"),
        e.TupleExpression(line, [
            e.TupleEntryExpression.invented(None, value),
        ]))
    return inverted


def __to_ternery(value: tuple[e.Expression, list[tuple[e.Expression, e.Expression]]]) -> e.Expression:
    def get_right_expr(condition: e.Expression, expressions: list[tuple[e.Expression, e.Expression]]) -> e.Expression:
        if not expressions:
            return condition
        true_expr, false_expr = expressions[0]
        if len(expressions) == 1:
            return e.TernaryExpression(condition.line_ref, condition, true_expr, false_expr)
        else:
            false_expr = get_right_expr(false_expr, expressions[1:])
            return e.TernaryExpression(condition.line_ref, condition, true_expr, false_expr)
    left_expr, right_list = value
    expression = get_right_expr(left_expr, right_list)
    return expression


def __to_coalesce(value: tuple) -> e.Expression:
    # `a ?? b` is the elimination half of the option idiom: a's value when it
    # is not None, else b. Left-associative, so `a ?? b ?? c` tries a, then b,
    # then c. Short-circuit is structural — CoalesceExpression rewrites into a
    # match, and `b` sits in an arm, so it is only evaluated when taken. See
    # pyast/expression/coalesce.py for why this is a node rather than sugar.
    def accumulate(left: e.Expression, right: e.Expression) -> e.Expression:
        return e.CoalesceExpression(left.line_ref, left, right)
    left_expr, right_list = value
    return reduce(accumulate, right_list, left_expr)


def __to_logical_and(value: tuple[e.Expression, list[e.Expression]]) -> e.Expression:
    # `a && b` is short-circuit sugar for `a ? b : false` — guaranteed control
    # flow, not a function call, so the right operand is never evaluated when the
    # left is false. Left-associative; `&` stays the eager both-operands bool op.
    def accumulate(left: e.Expression, right: e.Expression) -> e.Expression:
        return e.TernaryExpression(left.line_ref, left, right, e.BoolExpression(left.line_ref, False))
    left_expr, right_list = value
    expression = reduce(accumulate, right_list, left_expr)
    return expression


def __to_logical_or(value: tuple[e.Expression, list[e.Expression]]) -> e.Expression:
    # `a || b` is short-circuit sugar for `a ? true : b`; mirrors __to_logical_and.
    def accumulate(left: e.Expression, right: e.Expression) -> e.Expression:
        return e.TernaryExpression(left.line_ref, left, e.BoolExpression(left.line_ref, True), right)
    left_expr, right_list = value
    expression = reduce(accumulate, right_list, left_expr)
    return expression


def __to_is(result: p.Result, tokens: list[p.Token]) -> p.Result[e.Expression]:
    # `L is R` / `L !is R` — a type test. R is a TYPE, so this is sugar for the
    # variant match `match(L) (_: R) => true; () => false` (negated for `!is`),
    # reusing the same subset dispatch a hand-written match would. The right
    # operand is a type, so this never chains: at most one `[!] is R` per L.
    left, clause = result.value
    if not clause:
        return p.Result(left, result.tokens, result.line_ref, result.errors)
    bang, _is_kw, rtype = clause[0]
    neg = len(bang) > 0
    line_ref = left.line_ref
    arms = [
        m.MatchArm(line_ref, m.MatchPattern(line_ref, None, rtype), e.BoolExpression(line_ref, not neg)),  # (_: R) => true / false
        m.MatchArm(line_ref, m.MatchPattern(line_ref, None, None), e.BoolExpression(line_ref, neg)),       # ()     => false / true
    ]
    return p.Result(m.MatchExpression(line_ref, left, arms), result.tokens, result.line_ref, result.errors)


def __to_expr_tuple_entry(value: tuple[list[str], e.Expression], line_ref: p.LineRef,
                          tokens: list[p.Token]) -> e.TupleEntryExpression:
    # The entry is where its first token is: the name when it has one.
    name, value = value
    return e.TupleEntryExpression(line_ref, p.first_or_none(name), value)


def __to_spread_entry(value: e.Expression, line_ref: p.LineRef) -> e.TupleEntryExpression:
    # `*expr` — splice the tuple value's fields into this tuple, positionally.
    return e.TupleEntryExpression(line_ref, None, value, spread=True)


def __to_expr_tuple(value: list[e.TupleEntryExpression], line_ref: p.LineRef) -> e.Expression:
    items = value
    return e.TupleExpression(line_ref, items)


def __to_paren_expr(value: e.Expression) -> e.Expression:
    """`( expr )` as a primary expression: a single un-named entry is just a
    parenthesised expression, so collapse the 1-tuple wrap. `()`, `(a, b)` and
    `(name = value)` are left as TupleExpressions."""
    value = value
    if (isinstance(value, e.TupleExpression)
            and len(value.expressions) == 1
            and value.expressions[0].name is None):
        value = value.expressions[0].value
    return value


def __let_scoped(lets: list[s.Statement], expression: e.Expression) -> e.Expression:
    """A body written with leading lets: the block that binds them for the
    expression after them. With none, the expression itself."""
    return e.BlockExpression(lets[0].line_ref, lets, expression) if lets else expression


def __to_let_scoped(value: tuple[list[s.Statement], e.Expression]) -> e.Expression:
    lets, expression = value
    return __let_scoped(lets, expression)


def __to_expr_lambda(result: p.Result[tuple[list[s.LetStatement], e.Expression]], tokens: list[p.Token]) -> p.Result[e.Expression]:
    parameters, expression = result.value
    params2 = s.DestructureStatement(result.line_ref, '_', None, {}, (), None, None, parameters)
    return p.Result(e.LambdaExpression(tokens[0].line_ref, params2, expression, None), result.tokens, result.line_ref, result.errors)


def __expression_start(x: e.Expression) -> p.LineRef:
    """Where an expression starts, read from its shape: a call at its callee,
    or at its own position when that comes first (an operator is written
    between its operands, and `a op b` sits where it starts, a leading bracket
    included); a dot at its base, a
    ternary at its condition, a match at its subject, a pipeline where its
    lowering starts — at the piped value when the stage binds it, else at the
    stage it calls; anything else at its own position. The port has the same
    rule (startLine, bootstrap/parse/builders.yafl)."""
    match x:
        case e.CallExpression():
            return __earlier(__expression_start(x.function), x.line_ref)
        case e.DotExpression():
            return __expression_start(x.base)
        case e.TernaryExpression():
            return __expression_start(x.condition)
        case m.MatchExpression():
            return __expression_start(x.subject)
        case e.PipeExpression():
            return __expression_start(x.subject if __pipe_binds_subject(x.stage) else x.stage)
        case _:
            return x.line_ref


def __earlier(a: p.LineRef, b: p.LineRef) -> p.LineRef:
    return a if (a.line, a.offset) <= (b.line, b.offset) else b


def __statement_start(x: e.Expression, tokens: list[p.Token], parse_start: p.LineRef) -> p.LineRef:
    """Where a statement placed at its expression sits (`ret`, a bare
    expression, `if` and `else if` at their condition): at a leading unary
    operator's own token — a folded `-1` keeps only its digit's position — and
    otherwise at the expression's start (__expression_start). Not the parse's
    first kept token: a bracketed group drops its `(`, so `if (a) == b` sat at
    the `a`, inside the bracket, while its own `==` sat at the bracket. The
    port's stmtExprStart is the same rule (bootstrap/parse/parser.yafl)."""
    first = tokens[0] if tokens else None
    if first is not None and first.kind == p.TokenKind.SYMBOLS and first.value in ("-", "!", "~"):
        return parse_start
    return __expression_start(x)


def __placed_at_its_expression(build, expression=lambda value: value):
    """A parse action: `build(value, start)`, where `start` is the statement
    start (__statement_start) of `expression(value)` — the parsed value itself,
    or the condition of a (condition, body) pair."""
    def action(result: p.Result, tokens: list[p.Token]) -> p.Result:
        start = __statement_start(expression(result.value), tokens, result.line_ref)
        return p.Result(build(result.value, start), result.tokens, result.line_ref, result.errors)
    return action


def __condition(value):
    return value[1]


def __if_start(lets: list[s.Statement], at: p.LineRef) -> p.LineRef:
    """An `if` or `else if` sits at what is written first after its keyword:
    its first leading let, else its condition (`at`)."""
    return lets[0].line_ref if lets else at


__to_ret_statement = __placed_at_its_expression(lambda value, at: s.ReturnStatement(at, value))
__to_action_statement = __placed_at_its_expression(lambda value, at: s.ActionStatement(at, value))
__to_if_statement = __placed_at_its_expression(
    lambda value, at: s.IfStatement(__if_start(value[0], at), value[1], value[2], [], lets=value[0]), __condition)
# An `else if`'s leading lets, condition and body, with the position it sits at.
__with_condition_start = __placed_at_its_expression(lambda value, at: (value, __if_start(value[0], at)), __condition)


def __to_else_if_statement(result: p.Result, tokens: list[p.Token]) -> p.Result[s.ElseIfStatement]:
    """An `else if` sits where an `if` does (folding makes it one), but also
    keeps its `else` keyword: an orphan is reported there, where
    an orphan `else` is."""
    (lets, cond, body), line_ref = result.value
    return p.Result(s.ElseIfStatement(line_ref, cond, body, tokens[0].line_ref, lets=lets),
                    result.tokens, result.line_ref, result.errors)


def __to_else_statement(result: p.Result[list[s.Statement]], tokens: list[p.Token]) -> p.Result[s.ElseStatement]:
    """An `else` sits at its keyword: it has no condition to place it, as an
    `if` or `else if` has, so an orphan is reported where it is written."""
    return p.Result(s.ElseStatement(tokens[0].line_ref, result.value),
                    result.tokens, result.line_ref, result.errors)


def __to_let_statement(result: p.Result[tuple[dict[str, e.Expression|None], str|list[s.LetStatement], list[t.TypeSpec], list[str], list[e.Expression]]], tokens: list[p.Token]) -> p.Result[s.LetStatement]:
    attributes, target, dtype, array_marker, value = result.value
    errors = result.errors
    declared_type = p.first_or_none(dtype)
    # `name: Elem[lengthField]` — wrap the element type as the trailing array.
    if array_marker:
        if declared_type is None:
            errors = errors + [p.Error(result.line_ref, "an array field needs an element type, e.g. `name: Elem[lengthField]`")]
        else:
            declared_type = t.ArrayFieldSpec(result.line_ref, declared_type, array_marker[0])
    if isinstance(target, str):
        statement = s.LetStatement(tokens[0].line_ref, f"{target}@{result.line_ref.hash6()}", None, attributes or {}, (), p.first_or_none(value), declared_type)
    elif isinstance(target, list):
        statement = s.DestructureStatement(tokens[0].line_ref, '_', None, attributes, (), p.first_or_none(value), declared_type, target)
    else:
        raise ValueError("invalid target type")
    return p.Result(statement, result.tokens, result.line_ref, errors)


def __to_generic_let_statement(result: p.Result, tokens: list[p.Token]) -> p.Result[s.LetStatement]:
    """A single-name `let` that may carry generic params and a `where` clause —
    the form used to declare a GENERIC trait instance, e.g.
    `let [trait] _box_wrap<S,T>: _BoxWrap<S,T> = _BoxWrap() where Box<S,T>`.
    Destructuring `let (a,b) = …` falls through to __to_let_statement."""
    attributes, ident, generics, dtype, array_marker, value, where_traits = result.value
    errors = result.errors
    declared_type = p.first_or_none(dtype)
    if array_marker:
        if declared_type is None:
            errors = errors + [p.Error(result.line_ref, "an array field needs an element type, e.g. `name: Elem[lengthField]`")]
        else:
            declared_type = t.ArrayFieldSpec(result.line_ref, declared_type, array_marker[0])
    statement = s.LetStatement(
        tokens[0].line_ref, f"{ident}@{result.line_ref.hash6()}", None, attributes or {},
        tuple(generics), p.first_or_none(value), declared_type,
        trait_params=tuple(where_traits))
    return p.Result(statement, result.tokens, result.line_ref, errors)


def __match_values(compared: list) -> tuple:
    """A pattern's `*` values: none, or the first and the rest."""
    if not compared:
        return ()
    first, rest = compared[0]
    return (first, *rest)


def __to_match_pattern_values(result: p.Result, tokens: list[p.Token]) -> p.Result[m.MatchPattern]:
    """`*v | …`: the value compared, bound to nothing. The pattern is where its
    `*` is, as every other pattern is where its first token is."""
    pattern = m.MatchPattern(tokens[0].line_ref, None, None, values=__match_values([result.value]))
    return p.Result(pattern, result.tokens, tokens[0].line_ref, result.errors)


def __to_match_pattern_unmarked(result: p.Result, tokens: list[p.Token]) -> p.Result[m.MatchPattern]:
    """A literal written without `*`: every comparison is marked."""
    pattern = m.MatchPattern(result.line_ref, None, None, values=__match_values([result.value]))
    return p.Result(pattern, result.tokens, result.line_ref, result.errors + [
        p.Error(tokens[0].line_ref, "a value in a pattern is compared with `*`: write `*` before it")])


def __to_match_pattern_entries(value: list[tuple[str | None, m.MatchPattern, p.LineRef]],
                               line_ref: p.LineRef) -> m.MatchPattern:
    """`(entry, …)`: the fields of the value's own type. A tuple of one unnamed
    entry is that entry, as `(x)` is `x`; `()` tests nothing."""
    if len(value) == 1 and value[0][0] is None:
        return value[0][1]
    return m.MatchPattern(line_ref, None, None, fields=__match_fields(value))


def __to_match_pattern_binding(value: tuple[str, list, list], line_ref: p.LineRef) -> m.MatchPattern:
    """`name`, `name: Type` or `name: Type(entry, …)`, each perhaps followed by
    `*` values; `_` binds nothing."""
    name, typed, compared = value
    type_spec, entries = typed[0] if typed else (None, [])
    return m.MatchPattern(line_ref, None if name == "_" else name, type_spec, values=__match_values(compared),
                          fields=__match_fields(p.first_or_none(entries) or []))


def __to_match_pattern_typed(value: tuple[t.TypeSpec, list, list], line_ref: p.LineRef) -> m.MatchPattern:
    """`:Type` or `:Type(entry, …)`, perhaps followed by `*` values: a type
    test binding nothing."""
    type_spec, entries, compared = value
    return m.MatchPattern(line_ref, None, type_spec, values=__match_values(compared),
                          fields=__match_fields(p.first_or_none(entries) or []))


def __match_fields(entries: list[tuple[str | None, m.MatchPattern, p.LineRef]]) -> tuple[m.MatchField, ...]:
    return tuple(m.MatchField(line_ref, field, pattern) for field, pattern, line_ref in entries)


def __to_match_entry(value: tuple[list[str], m.MatchPattern],
                     line_ref: p.LineRef) -> tuple[str | None, m.MatchPattern, p.LineRef]:
    field, pattern = value
    return p.first_or_none(field), pattern, line_ref


def __entry_order_errors(entries: list[tuple[str | None, m.MatchPattern, p.LineRef]]) -> list[p.Error]:
    """Positional entries come first, named ones after, as in a call."""
    named = False
    for field, _pattern, line_ref in entries:
        if field is not None:
            named = True
        elif named:
            return [p.Error(line_ref, "a positional entry cannot follow a named one")]
    return []


def __to_match_entries(result: p.Result[list], tokens: list[p.Token]) -> p.Result[list]:
    return p.Result(result.value, result.tokens, result.line_ref,
                    result.errors + __entry_order_errors(result.value))


def __to_match_arm(value: tuple[m.MatchPattern, list[tuple[list[s.Statement], e.Expression]], e.Expression],
                   line_ref: p.LineRef) -> m.MatchArm:
    pattern, guard, body = value
    lets, condition = guard[0] if guard else ([], None)
    return m.MatchArm(line_ref, pattern, body, guard=condition, lets=lets)


def __to_match_expression(value: tuple[e.Expression, list[m.MatchArm]], line_ref: p.LineRef) -> m.MatchExpression:
    subject, arms = value
    return m.MatchExpression(line_ref, subject, arms)


def __to_import_statement(value: list[str], line_ref: p.LineRef) -> s.ImportStatement:
    return s.ImportStatement(line_ref, '::'.join(value))


def __to_namespace_statement(value: list[str], line_ref: p.LineRef) -> s.NamespaceStatement:
    return s.NamespaceStatement(line_ref, '::'.join(value))


def _path_span(tokens: list[p.Token], count: int) -> p.LineRef:
    """The position of a name written as `count` tokens (`a`, `::`, `b`, ...):
    from the first to the end of the last, when they share a line, else the
    first token's own."""
    return _span_between(tokens[0].line_ref, tokens[count - 1].line_ref)


def _span_between(first: p.LineRef, last: p.LineRef) -> p.LineRef:
    """From the start of `first` to the end of `last`, when they share a line,
    else `first`'s own."""
    span = last.offset + last.length - first.offset if last.line == first.line else first.length
    return p.LineRef(first.filename, first.line, first.offset, span)


def __to_named_spec(value: tuple[list[str], str, list[t.TypeSpec]], line_ref: p.LineRef,
                    tokens: list[p.Token]) -> t.NamedSpec:
    path, name, generics = value
    # The name is the path's identifiers and the `::` between them; any type
    # arguments follow it and are not part of it.
    ns = t.NamedSpec(_path_span(tokens, 2 * len(path) + 1), '::'.join(path + [name]), tuple(generics))
    return ns


def __to_builtin_spec(value: str, line_ref: p.LineRef) -> t.NamedSpec:
    name = value
    return t.BuiltinSpec(line_ref, name)


def __to_named_tuple_entry(result: p.Result[tuple[str, list[t.TypeSpec], list[e.Expression]]],
                           tokens: list[p.Token]) -> p.Result[t.TupleEntrySpec]:
    """A named entry of a tuple type. Without a type it is an error, reported
    here because nothing later can tell a missing type from one not inferred
    yet: `(Int, Int)`, two untyped entries NAMED `Int`, is easy to write for
    the pair of Ints `(:Int, :Int)`. The entry is kept as written, so the tree
    is still the source (the formatter prints it)."""
    name, e_type, default_expr = result.value
    entry = t.TupleEntrySpec(name, p.first_or_none(e_type), p.first_or_none(default_expr))
    untyped = [] if entry.type else [p.Error(result.line_ref,
        f"Tuple entry '{name}' has no type (an entry that is only a type is written ':{name}')")]
    return p.Result(entry, result.tokens, result.line_ref, result.errors + untyped)


def __to_type_only_tuple_entry(value: t.TypeSpec) -> t.TupleEntrySpec:
    return t.TupleEntrySpec(None, value, None)


def __to_tuple_or_callable_spec(value: tuple[list[t.TupleEntrySpec],list[t.TypeSpec]], line_ref: p.LineRef) -> t.TypeSpec:
    entries, callable_result = value
    result_type = t.TupleSpec(line_ref, entries)
    if callable_result:
        result_type = t.CallableSpec(line_ref, result_type, callable_result[0])
    return result_type


def __to_tagged_spec_or_simple_type(result: p.Result[list[t.TypeSpec]], tokens: list[p.Token]) -> p.Result[t.TypeSpec]:
    entries: list[t.TypeSpec] = result.value
    if len(entries) == 0:
        # No member parsed at all: this is "no type here", not an empty union.
        return p.Result.none(tokens, result.line_ref)
    if len(entries) == 1:
        return p.Result(entries[0], result.tokens, result.line_ref, result.errors)
    return p.Result(t.CombinationSpec(result.line_ref, entries), result.tokens, result.line_ref, result.errors)


def __to_function(value: tuple[dict[str, e.Expression|None], str, list[s.TypeAliasStatement], list[s.LetStatement], list[t.TypeSpec], list[t.TypeSpec], list[s.Statement]], line_ref: p.LineRef) -> s.FunctionStatement:
    attributes, name, generics, parameters, dtype, where_traits, body_stmts = value
    if body_stmts and isinstance(body_stmts[-1], s.ReturnStatement):
        body = e.BlockExpression(line_ref, list(body_stmts[:-1]), body_stmts[-1].value)
    elif body_stmts:
        body = e.BlockExpression(line_ref, list(body_stmts), e.NothingExpression(line_ref))
    else:
        body = None
    statement = s.FunctionStatement(
        line_ref, f"{name}@{line_ref.hash6()}", None, attributes or {}, generics,
        s.DestructureStatement(line_ref, '_', None, {}, (), None, None, parameters),
        body, p.first_or_none(dtype), trait_params=where_traits)
    return statement


def __to_function_oneliner(value, line_ref: p.LineRef) -> s.FunctionStatement:
    attributes, name, generics, parameters, dtype, where_traits, lets, expression = value
    body = e.BlockExpression(line_ref, lets, expression)
    statement = s.FunctionStatement(
        line_ref, f"{name}@{line_ref.hash6()}", None, attributes or {}, generics,
        s.DestructureStatement(line_ref, '_', None, {}, (), None, None, parameters),
        body, p.first_or_none(dtype), trait_params=where_traits)
    return statement


def __flatten_inheritance(implements: list[t.TypeSpec]) -> list[t.TypeSpec]:
    """In an inheritance clause, `: A | B` means "implements BOTH A and B" — a
    list of interfaces that happens to be spelled with `|`, not the union *type*
    A-or-B. Flatten it here so a class's `implements` is a flat list of
    individual interfaces from the moment it is parsed: no later pass has to
    unpack a CombinationSpec that never should have been one, and the trait
    search never meets a union parent."""
    return [member for entry in implements
            for member in (entry.types if isinstance(entry, t.CombinationSpec) else [entry])]


def __to_class(value: tuple[dict[str, e.Expression|None], str, list[s.TypeAliasStatement], list[s.LetStatement], list[t.TypeSpec], list[t.TypeSpec], list[s.Statement]], line_ref: p.LineRef) -> s.ClassStatement:
    attributes, name, generics, parameters, implements, where_traits, body = value
    statement = s.ClassStatement(
        line_ref, f"{name}@{line_ref.hash6()}", None, attributes or {}, generics,
        s.DestructureStatement(line_ref, '_', None, {}, (), None, None, parameters),
        body, __flatten_inheritance(implements), False, trait_params=where_traits)
    return statement


def __to_interface(value: tuple[dict[str, e.Expression|None], str, list[s.TypeAliasStatement], list[t.TypeSpec], list[t.TypeSpec], list[s.Statement]], line_ref: p.LineRef) -> s.ClassStatement:
    attributes, name, generics, implements, where_traits, body = value
    statement = s.ClassStatement(
        line_ref, f"{name}@{line_ref.hash6()}", None, attributes or {}, generics,
        s.DestructureStatement(line_ref, '_', None, {}, (), None, None, []),
        body, __flatten_inheritance(implements), True, trait_params=where_traits)
    return statement


def __to_instance(value, line_ref: p.LineRef) -> s.Statement:
    # A first-class TraitInstanceStatement: anonymous at the surface — the
    # synthesized `instance$<tag>` name exists only for statement indexing
    # and never appears in diagnostics. Lowered to witness class + record
    # let AFTER checking, by lowering/instances.py.
    attributes, generics, pattern, where_traits, members = value
    statement = s.TraitInstanceStatement(
        line_ref, f"instance${line_ref.hash6()}", None,
        attributes or {}, tuple(generics),
        trait_params=tuple(where_traits),
        pattern=pattern, ambient='ambient' in (attributes or {}),
        statements=members)
    return statement


def __to_type_alias(value: tuple[dict, str, list[s.TypeAliasStatement], t.TypeSpec], line_ref: p.LineRef) -> s.TypeAliasStatement:
    # A typealias is purely a name for a type: no `where` clause (the old
    # `typealias [where]` conditional-instance channel was replaced by
    # `instance [ambient]`).
    attributes, name, generics, typespec = value
    statement = s.TypeAliasStatement(line_ref, f"{name}@{line_ref.hash6()}", None,
                                     attributes or {}, tuple(generics), typespec)
    return statement

def __to_attributes(value: list[tuple[str, list[e.Expression]]]) -> dict[str, e.Expression|None]:
    d = {key: (value[0] if value else None) for key, value in value[0]} if value else {}
    return d

def __to_generic_placeholder(value: tuple[dict[str, e.Expression|None], str], line_ref: p.LineRef) -> s.TypeAliasStatement:
    attributes, ident = value
    name = f"{ident}@{line_ref.hash6()}"
    is_linear = "linear" in attributes
    statement = s.TypeAliasStatement(line_ref, name, None, attributes, (),
                                     t.GenericPlaceholderSpec(line_ref, name, is_linear))
    return statement

def __to_flat_type_list(result: p.Result[list[t.TypeSpec]], tokens: list[p.Token]) -> p.Result[list[t.TypeSpec]]:
    if len(result.value) == 0:
        return p.Result([], result.tokens, result.line_ref, result.errors)
    xtype = result.value[0]
    if isinstance(xtype, t.CombinationSpec):
        return p.Result(list(xtype.types), result.tokens, result.line_ref, result.errors)
    return p.Result([xtype], result.tokens, result.line_ref, result.errors)

def parse_type(tokens: list[p.Token]) -> p.Result[t.TypeSpec]:
    return __parse_type_any(tokens)
__parse_type = p.Parser(parse_type)


def parse_expression(tokens: list[p.Token]) -> p.Result[e.Expression]:
    return __parse_ternery(tokens) # Real function allows recursion
__parse_expression = p.Parser(parse_expression)


def parse_statement(tokens: list[p.Token]) -> p.Result[s.Statement]:
    return __parse_statement_any(tokens) # Real function allows recursion
__parse_statement = p.Parser(parse_statement)


def parse_leading_lets(tokens: list[p.Token]) -> p.Result[list[s.Statement]]:
    return __parse_leading_lets_any(tokens) # Real function allows recursion
# The lets that may open an `if` or `else if` condition, a match guard, and the
# body of a lambda, a match arm or a one-line function, each ended by `;`:
# `if let x = f(y); x > 0`. A let is a statement, not an expression, so these
# are the only places one is written inside an expression.
__parse_leading_lets = p.Parser(parse_leading_lets)


############
## TypeSpecs

__parse_maybe_colon_type = p.maybe_requires(p.sym(":"), __parse_type, "missing type")
__parse_maybe_equal_expr = p.maybe_requires(p.sym("="), __parse_expression, "missing default value")

__parse_maybe_generic_spec = p.maybe(p.requires(
    p.sym("<"), p.delimited_list(__parse_type, ",") & p.close_angle(),
    "missing generics")).map(__to_flat_list)

__parse_type_builtin = (p.discard_sym("__builtin_type__") & p.discard_sym("<") & p.ident() & p.discard_sym(">")).build(__to_builtin_spec)
__parse_type_named = (p.many(p.ident() & p.discard_sym("::")) & p.ident() & __parse_maybe_generic_spec).build_from(__to_named_spec)
# A tuple-type entry: the colon PRECEDES the type, always. `name: Type[=
# default]` is a named field and `:Type` an unnamed one. So `(:Int, :Int)` is
# the unnamed pair-of-Ints, and `(Int, Int)` two fields NAMED `Int` with no
# type: it parses, as the function-parameter model would, but a field without
# a type is an error (__to_named_tuple_entry).
__parse_type_tuple_entry = (
      ((p.ident() & __parse_maybe_colon_type & __parse_maybe_equal_expr) >> __to_named_tuple_entry)
    | ((p.discard_sym(":") & __parse_type).map(__to_type_only_tuple_entry)))
__parse_type_tuple_or_callable = p.requires(
    p.discard_sym("("),
      ((p.delimited_list(__parse_type_tuple_entry, ",") & p.discard_sym(")") & __parse_maybe_colon_type).build(__to_tuple_or_callable_spec)),
    "incomplete structured type")
__parse_type_grouped = p.requires(
    p.discard_sym("("),
    __parse_type & p.discard_sym(")"),
    "incomplete grouped type")
__parse_type_any2 = __parse_type_tuple_or_callable | __parse_type_grouped | __parse_type_builtin | __parse_type_named
__parse_type_any = p.delimited_list(__parse_type_any2, "|") >> __to_tagged_spec_or_simple_type


##############
## Expressions

def __parse_attr_tuple(tokens: list[p.Token]) -> p.Result:
    return __parse_expr_tuple(tokens)

__parse_attr_name = p.ident() | p.sym(["where", "let", "fun", "class", "interface", "ret", "import", "namespace"])
__parse_attr_value = (p.discard_sym("=") & (__string() | __integer())) | p.Parser(__parse_attr_tuple)
__parse_attributes = p.maybe(p.discard_sym("[") & p.delimited_list(
    __parse_attr_name & p.maybe(__parse_attr_value)
    , ",") & p.discard_sym("]")).map(__to_attributes)

def parse_target_type_expr(tokens: list[p.Token]) -> p.Result[s.LetStatement]:
    return __parse_target_type_expr_any(tokens)
__parse_target_type_expr = p.Parser(parse_target_type_expr)

# A field declared `name: Elem[lengthField]` is its class's trailing
# variable-length array — `[lengthField]` names the Int32 length field. Parsed
# here (not in the type grammar) so `[` is only special in a field declaration,
# which keeps the type grammar simple and the errors local. The field may appear
# in any position; ClassStatement.check enforces exactly one (plus [final] and a
# valid length field), and codegen moves it to the end of the object.
__parse_maybe_array_marker = p.maybe(p.discard_sym("[") & p.ident() & p.discard_sym("]"))
__parse_destructure_parts = p.discard_sym('(') & p.delimited_list(__parse_target_type_expr, ',') & p.discard_sym(')')
__parse_maybe_destructure_parts = p.maybe(__parse_destructure_parts).map(__to_flat_list)
__parse_target_type_expr_any = (__parse_attributes & (p.ident()|__parse_destructure_parts) & __parse_maybe_colon_type & __parse_maybe_array_marker & __parse_maybe_equal_expr) >> __to_let_statement

__parse_maybe_type_params = p.maybe(p.requires(
    p.sym("<"), p.delimited_list(__parse_type, ",") & p.close_angle(),
    "missing generics")).map(__to_flat_list)

__parse_expr_tuple_entry = (((p.discard_sym("*") & __parse_expression).build(__to_spread_entry))
                            | ((p.maybe(p.ident() & p.discard_sym("=")) & __parse_expression).build_from(__to_expr_tuple_entry)))
__parse_expr_tuple = p.requires(p.sym("("), p.delimited_list(__parse_expr_tuple_entry, ",") & p.discard_sym(")"), "invalid tuple").build(__to_expr_tuple)
# A body: its leading lets, then its value.
__parse_body_expression = (__parse_leading_lets & __parse_expression).map(__to_let_scoped)
__parse_lambda = (__parse_destructure_parts & p.discard_sym("=>") & __parse_body_expression) >> __to_expr_lambda
__parse_builtin_op = p.requires(p.sym("__builtin_op__"), p.discard_sym("<") & __parse_type & p.discard_sym(">") & __parse_expr_tuple, "invalid use of __builtin_op__") >> __to_builtin_op
__parse_pin_set = p.requires(p.sym("__builtin_pin_set__"), __parse_expr_tuple, "invalid use of __builtin_pin_set__") >> __to_pin_set
__parse_named_fully_qualified = (__named() & p.many(p.discard_sym("::") & __named()) & __parse_maybe_type_params).map(__to_named_fully_qualified)

# match arm: a pattern (see __parse_match_pattern below), optionally guarded
# by `if cond`, then "=>" expr. A value compared may be an inclusive
# integer/char/float range `lo .. hi` (floats parse first, as in the
# expression grammar: `1.5` is a NUMBER token __integer would reject).
__parse_signed_integer = ((p.discard_sym("-") & __integer()) >> __to_negate) | __integer()
__parse_signed_float   = ((p.discard_sym("-") & __float())   >> __to_negate) | __float()


def __to_match_range(value: tuple[e.Expression, e.Expression], line_ref: p.LineRef) -> m.MatchRange:
    lo, hi = value
    return m.MatchRange(line_ref, lo, hi)


__parse_match_bound = __parse_signed_float | __parse_signed_integer | __char() | __parse_named_fully_qualified
__parse_match_range = (__parse_match_bound & p.discard_sym("..") & __parse_match_bound).build(__to_match_range)
__parse_match_value = __parse_match_range | __parse_match_bound | __string()
__parse_match_alternatives = __parse_match_value & p.many(p.discard_sym("|") & __parse_match_value)
__parse_match_values = p.requires(p.sym("*"), __parse_match_alternatives, "expected a value to compare with after `*`")
__parse_maybe_arm_guard = p.maybe_requires(
    p.discard_sym("if"), __parse_leading_lets & __parse_expression, "missing guard expression")

# A match pattern, recursive all the way down:
#   pattern := "*" values                        the value compared
#            | entries                           the fields of the value's own type
#            | name [":" type [entries]] ["*" values]
#                                                a binding (`_`: none), a type test,
#                                                the fields of that type, and a comparison
#            | ":" type [entries] ["*" values]   a type test binding nothing
#   values  := value ("|" value)*                any of them
#   value   := bound [".." bound] | string       a bound: a number, a char or a name
#   entries := "(" [entry ("," entry)*] ")"
#   entry   := [field "="] pattern               positional, then named, as in a call
# Alternatives are separated by `|`, NOT by commas: a comma is POSITIONAL
# everywhere, so `(*0, *1)` is "position 0 is 0 and position 1 is 1", and
# `(*'a' | 'b')` is "either value, one position". A bare name is always a
# binding; a comparison always starts with `*`. An arm is the entries of the
# match's subjects.
def parse_match_pattern(tokens: list[p.Token]) -> p.Result[m.MatchPattern]:
    return __parse_match_pattern_any(tokens) # Real function allows recursion
__parse_match_pattern = p.Parser(parse_match_pattern)

__parse_match_entry = (p.maybe(p.ident() & p.discard_sym("=")) & __parse_match_pattern).build(__to_match_entry)
__parse_match_entries = ((p.discard_sym("(") & p.delimited_list(__parse_match_entry, ",") & p.discard_sym(")"))
                         >> __to_match_entries)
__parse_match_pattern_any = (
    (__parse_match_values >> __to_match_pattern_values)
    | __parse_match_entries.build(__to_match_pattern_entries)
    | (p.ident() & p.maybe(p.discard_sym(":") & __parse_type & p.maybe(__parse_match_entries))
       & p.maybe(__parse_match_values)).build(__to_match_pattern_binding)
    | (p.discard_sym(":") & __parse_type & p.maybe(__parse_match_entries)
       & p.maybe(__parse_match_values)).build(__to_match_pattern_typed)
    | (__parse_match_alternatives >> __to_match_pattern_unmarked))

# An arm's entry list is a pattern like any other: the match's value is its
# subject, or the tuple of its subjects.
__parse_match_arm = p.block((__parse_match_entries.build(__to_match_pattern_entries) & __parse_maybe_arm_guard
                             & p.discard_sym("=>") & __parse_body_expression).build(__to_match_arm),
                            ends_at_closer=True)
# The subjects are a tuple, collapsing like any other: `match(x)` matches x.
__parse_match_subject = __parse_expr_tuple.map(__to_paren_expr)
__parse_match = p.requires(p.discard_sym("match"), __parse_match_subject & p.many(__parse_match_arm), "invalid match expression").build(__to_match_expression)

__parse_paren_expr = __parse_expr_tuple.map(__to_paren_expr)
__parse_terminal = __float() | __integer() | __char() | __string() | __interp() | __regex() | __parse_builtin_op | __parse_pin_set | __parse_match | __parse_named_fully_qualified | __parse_lambda | __parse_paren_expr

# Postfix operators form ONE left-associative chain so dot/call/index interleave
# freely: `f().g()`, `a().b`, `m()[0].x`. `.` is only ever member access (floats
# tokenise their own `.`), so consuming it greedily here is unambiguous.
__parse_postfix_dot   = (p.discard_sym(".") & __parse_terminal) >> __to_dot_op
__parse_postfix_call  = __parse_expr_tuple.build(__to_call_op)
__parse_postfix_index = p.requires(p.discard_sym("["), __parse_expression & p.discard_sym("]"), "invalid index expression").build(__to_index_op)
__parse_invoke  = (__parse_terminal & p.many(__parse_postfix_dot | __parse_postfix_call | __parse_postfix_index)).map(__to_invokes)
def __to_with(value, line_ref: p.LineRef):
    # `with subject(name = value, …)` parses as `with` + an ordinary invoke:
    # the invoke is naturally Call(subject, named-tuple), and the builder
    # REINTERPRETS it. Anything else (no call, no replacements) still builds
    # the node — the shape rules are CHECK errors per the ruling, not parse
    # errors.
    expression = value
    if isinstance(expression, e.CallExpression) and isinstance(expression.parameter, e.TupleExpression):
        statement = e.WithExpression(line_ref, expression.function, expression.parameter)
    else:
        statement = e.WithExpression(line_ref, expression,
                                     e.TupleExpression(line_ref, []))
    return statement


__parse_unary   = (((p.discard_sym("with") & __parse_invoke).build(__to_with))
                 | (p.discard_sym("-") & __parse_invoke) >> __to_negate
                 | (p.discard_sym("!") & __parse_invoke).build(__to_not)
                 | (p.discard_sym("~") & __parse_invoke).build(__to_invert)
                 | __parse_invoke)
__parse_divmul  = (__parse_unary    & p.many(__operator(["%", "/", "*"]) & __parse_unary     )) >> __to_call_operators
__parse_addsub  = (__parse_divmul   & p.many(__operator(["+", "-"])      & __parse_divmul    )) >> __to_call_operators
# Shifts bind looser than +/- but tighter than the bitwise/comparison ops
# (C order: `a + b << c` is `(a + b) << c`).
__parse_shift   = (__parse_addsub   & p.many(__operator(["<<", ">>"])    & __parse_addsub    )) >> __to_call_operators
# Bitwise operators bind tighter than comparison (so `a & b == c` is
# `(a & b) == c`, avoiding C's footgun) with the usual & > ^ > | order.
__parse_bitand  = (__parse_shift    & p.many(__operator("&")             & __parse_shift     )) >> __to_call_operators
__parse_bitxor  = (__parse_bitand   & p.many(__operator("^")             & __parse_bitand    )) >> __to_call_operators
__parse_bitor   = (__parse_bitxor   & p.many(__operator("|")             & __parse_bitxor    )) >> __to_call_operators
__parse_compare = (__parse_bitor    & p.many(__operator(["<", "==", ">", "!=", "<=", ">="]) & __parse_bitor)) >> __to_call_operators
# `is`/`!is` type test: binds looser than the comparison operators, tighter than
# `?>`/`&&`/`||`. The right operand is a TYPE (so `is` is a contextual keyword —
# an identifier in operator position — needing no tokeniser change).
__parse_is      = (__parse_compare  & p.maybe(p.maybe(p.sym("!")) & p.ident("is") & __parse_type)) >> __to_is
# `|>` and `?>` share ONE level so mixed chains fold strictly left-to-right.
# The pipe lives here — LOOSER than the arithmetic/comparison operators (like
# every ML-family pipe), so `n - 1 |> f` pipes `n - 1`, not `1`; it once sat
# between unary and `*`, which silently turned `n - 1 |> (m) => self(m, …)`
# into `n - self(1, …)` — a non-tail self-call.
__parse_bind    = (__parse_is       & p.many(__operator(["?>", "|>"])     & __parse_is        )) >> __to_bind_or_pipeline
# Short-circuit logical operators: `&&` binds tighter than `||`, both looser than
# the comparison/bind level and tighter than the ternary `?:`. They are parse-time
# sugar for the ternary (see __to_logical_and/__to_logical_or), so short-circuit
# is a guaranteed semantic rather than an optimiser artefact.
__parse_coalesce= (__parse_bind     & p.many(p.discard_sym("??")     & __parse_bind      )).map(__to_coalesce)
__parse_logand  = (__parse_coalesce & p.many(p.discard_sym("&&")     & __parse_coalesce  )).map(__to_logical_and)
__parse_logor   = (__parse_logand   & p.many(p.discard_sym("||")     & __parse_logand    )).map(__to_logical_or)
__parse_ternery = (__parse_logor    & p.many(p.discard_sym("?") & __parse_logor & p.discard_sym(":") & __parse_logor)).map(__to_ternery)


#############
## Statements

__parse_maybe_where_constraints = p.maybe_requires(
    p.sym("where"), __parse_type,
    "missing type constraints") >> __to_flat_type_list

__parse_maybe_generic_statement = p.maybe(p.requires(
    p.sym("<"), p.delimited_list((__parse_attributes & p.ident()).build(__to_generic_placeholder), ",") & p.discard_sym(">"),
    "missing generics")).map(__to_flat_list)

__parse_action = p.block(
    __parse_expression >> __to_action_statement)

# `subject.field := value`. Tried before the plain action: both start with an
# expression, and only the `:=` after it tells them apart.
__to_field_assign = __placed_at_its_expression(
    lambda value, at: s.FieldAssignStatement(at, value[0], value[1]), lambda value: value[0])
__parse_field_assign = p.block(
    (__parse_expression & p.discard_sym(":=") & __parse_expression) >> __to_field_assign)

__parse_ret = p.block(p.requires(
    p.discard_sym("ret"),
    __parse_expression >> __to_ret_statement,
    "missing return value"))

__parse_fun = p.block(p.requires(
    p.discard_sym("fun"),
    (__parse_attributes & p.ident() & __parse_maybe_generic_statement & __parse_destructure_parts & __parse_maybe_colon_type & __parse_maybe_where_constraints & p.discard_sym("=>") & __parse_leading_lets & __parse_expression).build(__to_function_oneliner)
    | (__parse_attributes & p.ident() & __parse_maybe_generic_statement & __parse_destructure_parts & __parse_maybe_colon_type & __parse_maybe_where_constraints & p.many(__parse_statement)).build(__to_function),
    "invalid function statement"))

__parse_class = p.block(p.requires(
    p.discard_sym("class"),
    (__parse_attributes & p.ident() & __parse_maybe_generic_statement & __parse_maybe_destructure_parts & __parse_maybe_colon_type & __parse_maybe_where_constraints & p.many(__parse_statement)).build(__to_class),
    "invalid class statement"))

__parse_interface = p.block(p.requires(
    p.discard_sym("interface"),
    (__parse_attributes & p.ident() & __parse_maybe_generic_statement                             & __parse_maybe_colon_type & __parse_maybe_where_constraints & p.many(__parse_statement)).build(__to_interface),
    "invalid interface statement"))

# A single-name let may carry generic params and a trailing `where` (generic
# trait instances); the destructuring form falls through to the plain target
# parser. The generic form is tried first — for a plain `let x = …` it matches
# with empty generics/where and yields the same statement.
__parse_let_generic = (__parse_attributes & p.ident() & __parse_maybe_generic_statement
                       & __parse_maybe_colon_type & __parse_maybe_array_marker & __parse_maybe_equal_expr
                       & __parse_maybe_where_constraints) >> __to_generic_let_statement

__parse_let = p.block(p.requires(
    p.discard_sym("let"),
    __parse_let_generic | __parse_target_type_expr,
    "invalid let statement"))

__parse_leading_lets_any = p.many(p.requires(
    p.discard_sym("let"),
    (__parse_let_generic | __parse_target_type_expr) & p.discard_sym(";"),
    "invalid let: a let before an expression ends with `;`"))

# Anonymous: attributes, optional generics, ONE interface pattern (a type),
# optional `where`, then the member functions — a TraitInstanceStatement.
__parse_instance = p.block(p.requires(
    p.discard_sym("instance"),
    (__parse_attributes & __parse_maybe_generic_statement & __parse_type
     & __parse_maybe_where_constraints & p.many(__parse_statement)).build(__to_instance),
    "invalid instance statement"))

__parse_type_alias = p.block(p.requires(
    p.discard_sym("typealias"),
    (__parse_attributes & p.ident() & __parse_maybe_generic_statement & p.discard_sym(":")
     & __parse_type).build(__to_type_alias),
    "invalid typealias statement"))

__parse_import = p.block(p.requires(
    p.discard_sym("import"),
    p.delimited_list(p.ident(), "::").build(__to_import_statement),
    "invalid import statement"))

__parse_namespace = p.block(p.requires(
    p.discard_sym("namespace"),
    p.delimited_list(p.ident(), "::").build(__to_namespace_statement),
    "invalid namespace statement"))

# `if`, `else if`, `else` parse as independent sibling statements at the
# same indent. `collapse_else_if` (in pyast/statement.py) folds proper
# sequences into a single right-nested `IfStatement` during compile;
# orphan `else`/`else if` are reported by their `check()`.
__parse_if = p.block(p.requires(
    p.discard_sym("if"),
    (__parse_leading_lets & __parse_expression & p.many(__parse_statement)) >> __to_if_statement,
    "invalid if statement"))

__parse_else_if = p.block(p.requires(
    p.discard_sym("else") & p.discard_sym("if"),
    (__parse_leading_lets & __parse_expression & p.many(__parse_statement)) >> __with_condition_start,
    "invalid else-if statement")) >> __to_else_if_statement

__parse_else = p.block(p.requires(
    p.discard_sym("else"),
    p.many(__parse_statement),
    "invalid else statement")) >> __to_else_statement

# Sentinel for "no constructor parameter list was written" (distinct from an
# empty `()`, which is the empty list). Must be non-None so the Result stays
# truthy (Result.__bool__ is `value is not None`) and non-tuple so the `&`
# combinator keeps it as a single sequence element.
__NO_ENUM_PARAMS = object()

def __to_enum_params(value):
    # `p.maybe` yields [] when no parens were written and [fields] when a `(...)`
    # list was (fields possibly empty for `()`). Preserve that distinction
    # rather than flattening both to [] like __parse_maybe_destructure_parts.
    parts = value
    value = __NO_ENUM_PARAMS if not parts else parts[0]
    return value
__parse_enum_params = p.maybe(__parse_destructure_parts).map(__to_enum_params)


def __to_enum(value, line_ref: p.LineRef) -> s.EnumStatement:
    attributes, name, generics, parameters, variants = value
    type_params = tuple(generics) if generics else ()
    has_param_list = parameters is not __NO_ENUM_PARAMS
    fields = [] if parameters is __NO_ENUM_PARAMS else parameters
    statement = s.EnumStatement(
        line_ref, f"{name}@{line_ref.hash6()}", None, attributes, type_params,
        s.DestructureStatement(line_ref, '_', None, {}, (), None, None, fields),
        variants,
        has_param_list=has_param_list)
    return statement


def parse_enum(tokens: list[p.Token]) -> p.Result[s.EnumStatement]:
    return __parse_enum_any(tokens)
__parse_enum = p.Parser(parse_enum)

# Attributes come BEFORE the name (`enum [hashed] Foo`), exactly as for class.
__parse_enum_any = p.block(p.requires(
    p.discard_sym("enum"),
    (__parse_attributes & p.ident() & __parse_maybe_generic_statement & __parse_enum_params & p.many(__parse_enum)).build(__to_enum),
    "invalid enum statement"))


def _create_enum_leaf_constructors(root: s.EnumStatement, ancestors: list[s.EnumStatement], import_group: s.ImportGroup) -> list[s.Statement]:
    results: list[s.Statement] = []
    all_ancestors = ancestors + [root]
    if not root.variants and not root.has_param_list:
        return results  # uninhabited empty type (e.g. Never): no constructor
    if not root.variants:
        all_params = [let for anc in all_ancestors for let in anc.parameters.flatten()]
        true_root = ancestors[0] if ancestors else root
        root_name = true_root.name
        leaf_name = root.name
        type_params = true_root.type_params
        # A construction builds exactly one variant, so the constructor
        # returns the LEAF type (USER RULING 2026-08-24). Representation is
        # unchanged — a leaf-typed value carries the root's struct — so this
        # is a type-system fact: fresh constructions feed leaf-typed
        # positions, and widening to the root is free. Generic enums carry
        # the type params on the leaf reference exactly as they did on the
        # root's.
        if type_params:
            return_type_params = tuple(tp.type for tp in type_params)
            return_type = t.NamedSpec(root.line_ref, leaf_name, type_params=return_type_params)
        else:
            return_type = t.NamedSpec(root.line_ref, leaf_name)
        field_args = {let.name: e.NamedExpression(let.line_ref, let.name) for let in all_params}
        destr = s.DestructureStatement(root.line_ref, '_', None, {}, (), None, None, all_params)
        new_enum_type_params = tuple(tp.type for tp in type_params) if type_params else ()
        new_enum_expr = e.NewEnumExpression(root.line_ref, root_name, leaf_name, field_args, type_params=new_enum_type_params)
        body = e.BlockExpression(root.line_ref, [], new_enum_expr)
        constructor = s.FunctionStatement(
            root.line_ref, root.name, import_group, {}, type_params, destr, body, return_type)
        results.append(constructor)
    else:
        for v in root.variants:
            results += _create_enum_leaf_constructors(v, all_ancestors, import_group)
    return results


__parse_statement_any = p.block(
    __parse_class | __parse_interface | __parse_instance | __parse_fun | __parse_let
    | __parse_type_alias | __parse_import | __parse_namespace | __parse_ret
    | __parse_field_assign | __parse_action | __parse_enum
    | __parse_if | __parse_else_if | __parse_else)



__parse = p.many(p.block(__parse_statement), skip=p.block(p.imm(None)))


def __split_tuple_destructure(statement: s.Statement) -> list[s.Statement] | None:
    """`let (a, b) = (1, 2)` as `let a = 1` and `let b = 2`: a destructure
    whose value is a tuple written out, one plain entry per target, binds
    each name to its own entry, which leaves the optimiser less to see
    through. Each let keeps the destructure's attributes and its own written
    type, or else the matching entry of the destructure's written tuple type;
    a nested target splits again. An entry that reads a name the destructure
    binds reads that binding either way, since a scope's names are visible
    throughout it. None when the statement is not split."""
    if not (isinstance(statement, s.DestructureStatement)
            and isinstance(statement.default_value, e.TupleExpression)):
        return None
    entries = statement.default_value.expressions
    declared = statement.declared_type
    if (len(entries) != len(statement.targets)
            or any(entry.spread or entry.name is not None for entry in entries)
            or declared is not None and not (isinstance(declared, t.TupleSpec)
                                             and len(declared.entries) == len(entries))):
        return None

    # A target with no written type of its own takes its entry of the
    # destructure's written tuple type.
    targets = statement.targets if declared is None else [
        target if target.declared_type is not None else dataclasses.replace(target, declared_type=entry.type)
        for target, entry in zip(statement.targets, declared.entries)]
    return [part for target, entry in zip(targets, entries)
            for part in __tuple_parts(dataclasses.replace(
                target, attributes={**statement.attributes, **target.attributes}, default_value=entry.value))]


def __tuple_parts(statement: s.Statement) -> list[s.Statement]:
    """The statement, split as __split_tuple_destructure splits it."""
    split = __split_tuple_destructure(statement)
    return [statement] if split is None else split


def __split_tuple_destructures(statements: list[s.Statement]) -> list[s.Statement]:
    """__split_tuple_destructure in every statement list below the top level
    (pyast.utils.rewrite_statement_scopes)."""
    def split(scope: list[s.Statement]) -> list[s.Statement] | None:
        if all(__split_tuple_destructure(statement) is None for statement in scope):
            return None
        return [part for statement in scope for part in __tuple_parts(statement)]

    def visit(_resolver: g.Resolver, thing: Any) -> Any:
        return pyast.utils.rewrite_statement_scopes(thing, split)

    root = g.ResolverRoot([])
    return [rw.resolved(statement.search_and_replace(root, visit), statement) for statement in statements]


def __split_top_level_destructure(statement: s.Statement) -> list[s.Statement]:
    """A top-level destructure becomes plain global lets, so the global index
    finds each name it binds: a holder for the whole value, keeping the
    destructure's attributes and declared type, then a let per name reading
    its field from the holder by position. A `[lazy]` or `[future]` holder
    makes each name `[lazy]`, as lower_lazy_lets does for a destructure in a
    block; a nested target splits again. The holder is named after the names
    it binds, which no other statement in the namespace may bind."""
    if not isinstance(statement, s.DestructureStatement):
        return [statement]
    line = statement.line_ref
    name = "$destructure$" + "$".join(g.bare_name(leaf.name) for leaf in statement.flatten())
    holder = s.LetStatement(line, f"{name}@{line.hash6()}", statement.imports, dict(statement.attributes), (),
                            statement.default_value, statement.declared_type)
    deferring = {"lazy": None} if statement.is_deferred_init() else {}
    fields = [dataclasses.replace(target, attributes={**target.attributes, **deferring},
                                  default_value=e.DotExpression(line, e.NamedExpression(line, name),
                                                                target.name, index))
              for index, target in enumerate(statement.targets)]
    return [holder] + [part for field in fields for part in __split_top_level_destructure(field)]


def parse(tokens: list[p.Token]) -> p.Result[list[s.Statement]]:
    result = __parse(tokens)

    # Fix up namespace and import elements
    statements = result.value
    if not statements:
        return result

    # Block-scoped visibility (USER RULING 2026-08-23): a statement sees its
    # own namespace block — the block's self-import (members reference their
    # siblings unqualified) plus the imports written in that block, wherever
    # they sit within it — and nothing else. Declaring a namespace earlier
    # in the file grants NO access to it, and imports do not pool across
    # blocks; anything further afield needs an `import` or a fully
    # qualified name. Blocks are delimited by `namespace` declarations;
    # statements before the first one form the default block (namespace
    # Main, no self-import — unchanged behaviour).
    block_imports: list[list[s.ImportStatement]] = [[]]
    for statement in statements:
        if isinstance(statement, s.NamespaceStatement):
            block_imports.append([s.ImportStatement(statement.line_ref, statement.path)])
        elif isinstance(statement, s.ImportStatement):
            block_imports[-1].append(statement)
    block_groups = [s.ImportGroup(imports=tuple(b)) for b in block_imports]

    errors = result.errors
    new_statements = []
    current_namespace = "Main::"
    block = 0
    import_group = block_groups[0]

    for statement in (piece for whole in result.value for part in __tuple_parts(whole)
                      for piece in __split_top_level_destructure(part)):
        match statement:
            case s.ImportStatement(): # Discard as it was processed earlier
                pass
            case s.NamespaceStatement(line_ref, path): # Note value and discard
                current_namespace = f"{path}::"
                block += 1
                import_group = block_groups[block]
            case s.FunctionStatement() | s.BindingStatement() | s.TypeAliasStatement() | s.ClassStatement() | s.TraitInstanceStatement(): # Rename and add to list
                # A member is a vtable slot: its signature is the interface
                # declaration with the OWNER's type args substituted, so a
                # member function declares no `where` clause (constraints
                # belong on the class/instance). The TYPE PARAMETER half of the
                # rule is FunctionStatement's own check, on `is_global`; a
                # member's `where` cannot be asked there because the owner
                # grafts its clause onto each member before that check runs.
                if isinstance(statement, (s.ClassStatement, s.TraitInstanceStatement)):
                    for m in statement.statements:
                        if isinstance(m, s.FunctionStatement) and m.trait_params:
                            errors = errors + [p.Error(m.line_ref,
                                "a member function declares no `where` clause — "
                                "constraints belong on the class or instance")]
                statement = statement.add_namespace(current_namespace)
                statement = dataclasses.replace(statement, imports=import_group)
                if isinstance(statement, s.ClassStatement) and not statement.is_interface:
                    statement = pyast.utils.create_array_accessor(statement)
                new_statements.append(statement)
                if isinstance(statement, s.ClassStatement) and not statement.is_interface:
                    new_statements.append(pyast.utils.create_constructor(statement))
            case s.EnumStatement():
                statement = statement.add_namespace(current_namespace)
                statement = dataclasses.replace(statement, imports=import_group)
                new_statements.append(statement)
                new_statements += _create_enum_leaf_constructors(statement, [], import_group)

            case _: # Discard and report an error
                errors.append(p.Error(statement.line_ref, f"unexpected statement {type(statement)}"))

    return p.Result(__split_tuple_destructures(__lower_parse_forms(new_statements)), result.tokens, result.line_ref,
                    errors)


def __lower_parse_forms(statements: list[s.Statement]) -> list[s.Statement]:
    """The forms that exist only as the parser read them, lowered: every
    PipeExpression (lower_pipe) and InterpolatedStringExpression
    (lower_interpolation), innermost first — the order the parser itself once
    lowered pipes in. A pipe inside a slot is lowered before the string that
    holds it."""
    def replace(_resolver: g.Resolver, x: Any) -> Any:
        if isinstance(x, e.PipeExpression):
            return lower_pipe(x.subject, x.stage)
        if isinstance(x, e.InterpolatedStringExpression):
            return lower_interpolation(x)
        return rw.UNCHANGED
    root = g.ResolverRoot([])
    return [lowered if (lowered := st.search_and_replace(root, replace)) is not rw.UNCHANGED else st
            for st in statements]






