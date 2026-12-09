from __future__ import annotations

from typing import Callable, Generic, List, Optional, Tuple, TypeVar
from dataclasses import dataclass, field
from parsing.tokenizer import LineRef, Token, TokenKind


T = TypeVar('T')
Y = TypeVar('Y')


@dataclass(frozen=True,order=True)
class Error:
    line_ref: LineRef
    message: str
    # "error" fails the build; "warning" is reported and compilation continues.
    # One diagnostic type for both keeps every check() signature unchanged —
    # the partition happens once, at the top of the compile driver.
    severity: str = "error"
    # The -W flag name that gates a warning (e.g. "unused-parameter"); unused
    # for errors. See compiler/warnings.py for the registry these are drawn from.
    category: str = ""

    def __str__(self):
        prefix = "warning: " if self.severity == "warning" else ""
        return f"{self.line_ref} - {prefix}{self.message}"

    @staticmethod
    def warning(line_ref: LineRef, message: str, category: str) -> "Error":
        return Error(line_ref, message, "warning", category)


@dataclass(frozen=True)
class Result(Generic[T]):
    value: Optional[T]
    tokens: List[Token]
    line_ref: LineRef
    errors: List[Error]

    def __bool__(self) -> bool:
        return self.value is not None

    @staticmethod
    def ok(value: T, tokens: list[Token], line_ref: LineRef) -> Result[T]:
        return Result(value, tokens, line_ref, [])

    @staticmethod
    def none(tokens: List[Token], line_ref: LineRef) -> Result[T]:
        return Result(None, tokens, line_ref, [])

    @staticmethod
    def error(message: str, tokens: list[Token], line_ref: LineRef) -> Result[T]:
        return Result(None, tokens, line_ref, [Error(line_ref, message)])


@dataclass(frozen=True)
class Parser(Generic[T]):
    wrapped_parser: Callable[[List[Token]], Result[T]]

    def __call__(self, *arguments, **kwargs):
        return self.wrapped_parser(*arguments, **kwargs)

    def __or__(self, other):
        def p(tokens: List[Token]) -> Result[T]:
            left = self(tokens)
            if left:
                return left
            right = other(tokens)
            if right:
                return right
            # Both alternatives failed. A plain non-match carries no errors; an
            # alternative that matched its prefix and then hit a hard error (a
            # well-formed string with a bad escape, a malformed `match`, …) does.
            # Keep that diagnostic rather than dropping it — preferring, when both
            # carry one, the parse that consumed the most input (most committed).
            # When the failed left is a plain non-match this returns `right`,
            # exactly as before.
            if not left.errors:
                return right
            if not right.errors:
                return left
            return left if len(left.tokens) <= len(right.tokens) else right
        return Parser(p)

    def __and__(self, other):
        def p(tokens: List[Token]) -> Result[T]:
            def as_tuple(a):
                if not isinstance(a, tuple):
                    a = (a,)
                return a
            left = self(tokens)
            if not left:
                return left
            right = other(left.tokens)
            errors = left.errors + right.errors
            if not right:
                return Result(None, right.tokens, left.line_ref, errors)
            value = as_tuple(left.value) + as_tuple(right.value)
            if isinstance(value, Tuple) and len(value) == 1:
                value = value[0]
            return Result(value, right.tokens, left.line_ref, errors)
        return Parser(p)

    def __rshift__(self, other: Callable[[Result[T], List[Token]], Result[Y]]) -> Parser[Y]:
        def p(tokens: List[Token]) -> Result[Y]:
            left = self(tokens)
            if not left:
                return left
            return other(left, tokens)
        return Parser(p)

    def map(self, transform: Callable[[T], Y]) -> Parser[Y]:
        """`>>` for the common case: transform the VALUE and nothing else.

        Most of what `>>` was used for only rewrites `result.value` and then
        hand-copies `tokens`, `line_ref` and `errors` across — three fields
        that must be threaded verbatim, so every callback repeated them and
        every one was a chance to drop an error or a line reference. `map`
        threads them itself, leaving `>>` for the callbacks that genuinely
        need more: adding a diagnostic, or inspecting the tokens.

        A failed parse passes straight through untouched — `transform` is
        never called on a non-match, so it can assume a value.
        """
        def p(tokens: List[Token]) -> Result[Y]:
            left = self(tokens)
            if not left:
                return left
            return Result(transform(left.value), left.tokens,
                          left.line_ref, left.errors)
        return Parser(p)

    def build(self, transform: Callable[[T, LineRef], Y]) -> Parser[Y]:
        """`map` for the usual case: the transform also gets the `line_ref`.

        Nearly every AST node carries a line reference, so most callbacks need
        it alongside the value — `map` alone would leave them on `>>` for the
        sake of one field. Together the two cover everything except the
        callbacks that add a diagnostic or inspect the tokens, which is what
        `>>` is for.
        """
        def p(tokens: List[Token]) -> Result[Y]:
            left = self(tokens)
            if not left:
                return left
            return Result(transform(left.value, left.line_ref), left.tokens,
                          left.line_ref, left.errors)
        return Parser(p)

    def build_from(self, transform: Callable[[T, LineRef, List[Token]], Y]) -> Parser[Y]:
        """`build`, with the tokens the parser was given as well: for a node
        whose position spans several of them, which `line_ref` (the first
        token's) cannot say."""
        def p(tokens: List[Token]) -> Result[Y]:
            left = self(tokens)
            if not left:
                return left
            return Result(transform(left.value, left.line_ref, tokens), left.tokens,
                          left.line_ref, left.errors)
        return Parser(p)

    def __getitem__(self, index) -> Parser[list[T]]:
        #   [:] == any amount
        #   [1:] == 1 or more
        #   [:10] == up to 10
        #   [5] == precisely 5
        if isinstance(index, slice):
            min_count = index.start if index.start is not None else 0
            max_count = index.stop if index.stop is not None else 1000000000
        elif isinstance(index, int):
            min_count = index
            max_count = index
        else:
            raise TypeError("Invalid argument type.")
        def p(tokens: List[Token]) -> Result[list[T]]:
            result_list: list[T] = []
            errors_list: list[Error] = []
            cursor = tokens
            while len(result_list) < max_count and not is_eof(cursor):
                result = self(cursor)
                cursor = result.tokens
                if not result:
                    break
                result_list.append(result.value)
                errors_list.extend(result.errors)
            if len(result_list) < min_count:
                return Result.error("too few occurrences", cursor, tokens[0].line_ref)
            return Result(result_list, cursor, tokens[0].line_ref, [])
        return Parser(p)


def first_or_none(iterable):
    return next(iter(iterable), None)


def is_eof(tokens: List[Token]) -> bool:
    return tokens[0].kind == TokenKind.EOF


def to_nothing(result: Result, tokens: List[Token]) -> Result[Tuple]:
    return Result((), result.tokens, result.line_ref, result.errors)


def __str_of_kind(kind: TokenKind, w: Optional[str | List[str]]) -> Parser[str]:
    def p(tokens: List[Token]) -> Result[str]:
        match tokens:
            case [head, *tail] if head.kind == kind and (
                    w is None or head.value == w or (isinstance(w, list) and head.value in w)):
                return Result.ok(head.value, tail, head.line_ref)
        return Result.none(tokens, tokens[0].line_ref)
    return Parser(p)


def ident(w: Optional[str | List[str]] = None) -> Parser[str]:
    return __str_of_kind(TokenKind.IDENTIFIER, w)


def sym(w: Optional[str | List[str]] = None) -> Parser[str]:
    return __str_of_kind(TokenKind.SYMBOLS, w)


def imm(w: Optional[str] = None) -> Parser[str]:
    return Parser(lambda tokens: Result(w, tokens, tokens[0].line_ref, []))


def discard_ident(w: Optional[str | List[str]]) -> Parser[Tuple]:
    return ident(w) >> to_nothing


def discard_sym(w: Optional[str | List[str]]) -> Parser[Tuple]:
    return sym(w) >> to_nothing


def close_angle() -> Parser[Tuple]:
    """Consume a single closing `>` of a type-argument list.

    The tokeniser greedily fuses a run of `>` into one token (`>>`, `>>>`) and
    pairs `>=` together, so a nested generic like `A<B<C>>` arrives with its two
    closing brackets as a single `>>`. This peels one `>` off the front of such a
    token and pushes the remainder (`>`, `=`, …) back into the stream for the
    enclosing list to close against, so `A<B<C, D>>` and `A<B<C<D>>>` parse.
    Used only where a type-arg list expects its terminator, so the operator
    readings of `>>`/`>=` elsewhere are untouched."""
    def p(tokens: List[Token]) -> Result[Tuple]:
        head = tokens[0]
        if head.kind == TokenKind.SYMBOLS and head.value.startswith(">"):
            if head.value == ">":
                return Result((), tokens[1:], head.line_ref, [])
            remainder = Token(head.kind, head.value[1:], head.indent,
                              LineRef(head.line_ref.filename, head.line_ref.line,
                                      head.line_ref.offset + 1, head.line_ref.length - 1))
            return Result((), [remainder, *tokens[1:]], head.line_ref, [])
        return Result.none(tokens, head.line_ref)
    return Parser(p)


def many(parser: Parser[T], skip: Optional[Callable[[List[Token]],Result]] = None) -> Parser[list[T]]:
    def p(tokens: List[Token]) -> Result[list[T]]:
        items = []
        errors = []
        line_ref = None
        while not is_eof(tokens):
            item = parser(tokens)
            errors += item.errors
            if line_ref is None:
                line_ref = item.line_ref
            if not item:
                if not skip:
                    break
                tokens_after = skip(tokens).tokens
                errors.append(Error(line_ref, "Skipped tokens"))
                tokens = tokens_after
            else:
                items.append(item.value)
                tokens = item.tokens
        return Result(items, tokens, tokens[0].line_ref if line_ref is None else line_ref, errors)
    return Parser(p)


def maybe(parser: Parser[T]) -> Parser[list[T]]:
    def p(tokens: List[Token]) -> Result[list[T]]:
        item = parser(tokens)
        if not item:
            return Result([], tokens, item.line_ref, [])
        return Result([item.value], item.tokens, item.line_ref, item.errors)
    return Parser(p)


def maybe_requires(left: Parser[T], right: Parser[Y], message: str) -> Parser[list[Y]]:
    """An optional part introduced by `left`: `maybe(requires(left, right,
    message))`, except that once `left` matches the part is committed, so a
    failure of `right` fails the parse rather than reading as an absent part.
    `let f = 12x` reports the literal; under `maybe` it was dropped and the
    statement failed later, somewhere else. Use it where `left` cannot begin
    anything else (`=`, `:`, `where`); `<` is also less-than, so generics stay
    under `maybe`."""
    committed = requires(left, right, message)
    def p(tokens: List[Token]) -> Result[list[Y]]:
        if not left(tokens):
            return Result([], tokens, tokens[0].line_ref, [])
        r = committed(tokens)
        if not r:
            return r
        return Result([r.value], r.tokens, r.line_ref, r.errors)
    return Parser(p)


_OPENERS = frozenset(("(", "["))
_CLOSERS = frozenset((")", "]"))


def block(parser: Parser[T], ends_at_closer: bool = False) -> Parser[T]:
    """`parser` over the tokens of one block: from the first token to the
    first line indented no deeper than it. With `ends_at_closer`, the block
    also ends at a closing bracket it did not open — that bracket belongs to
    what encloses the block. A match arm is such a block, so the bracket
    closing around a multi-line match ends its last arm (#77)."""
    def p(tokens: List[Token]) -> Result[T]:
        index = 0
        indent = tokens[0].indent
        line = tokens[0].line_ref.line
        depth = 0

        while index < len(tokens) and not tokens[index].kind == TokenKind.EOF:
            tk = tokens[index]
            if not tk or (tk.line_ref.line > line and tk.indent <= indent):
                break
            if ends_at_closer and tk.kind == TokenKind.SYMBOLS:
                if tk.value in _OPENERS:
                    depth += 1
                elif tk.value in _CLOSERS:
                    if depth == 0:
                        break
                    depth -= 1
            index += 1

        result = parser(tokens[:index] + [Token(TokenKind.EOF, "", 0, tokens[index].line_ref.point())])

        # Only fall back to the generic leftover-tokens message when the inner
        # parser MATCHED and nothing more specific was reported — a real
        # diagnostic (bad escape, orphan `else`, …) explains the failure
        # better than "extra unexpected characters". A NON-match stays a
        # clean non-match: a speculative block attempt (e.g. `many` probing
        # for one more match arm when the next line is a ternary's `: …`
        # continuation) must not leave a ghost error behind on the parse
        # that then legitimately consumes those tokens.
        errors = []
        if result and not is_eof(result.tokens) and not result.errors:
            errors = [Error(result.tokens[0].line_ref, "extra unexpected characters")]

        return Result(result.value, tokens[index:], result.line_ref, result.errors + errors)

    return Parser(p)


def delimited_list(parser: Parser[T], seperator: str|List[str]) -> Parser[list[T]]:
    def xlate(result: Result[Tuple[list[T], list[T]]], tokens: List[Token]) -> Result[list[T]]:
        items = result.value[0] + result.value[1]
        return Result(items, result.tokens, result.line_ref, result.errors)
    return (many(parser & discard_sym(seperator)) & maybe(parser)) >> xlate


def requires(left: Parser[T], right: Parser[Y], message: str) -> Parser[Y]:
    def p(tokens: List[Token]) -> Result[Y]:
        l = left(tokens)
        if not l:
            return Result(None, tokens, tokens[0].line_ref, [])
        r = right(l.tokens)
        errors = l.errors + r.errors
        if not r:
            if not errors:
                errors = [Error(l.tokens[0].line_ref, message)]
            return Result(None, r.tokens, r.line_ref, errors)
        return Result(r.value, r.tokens, r.line_ref, errors)
    return Parser(p)
