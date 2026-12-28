# Compiler internals — theory of operation

This document explains the *ideas* the compiler is built on, for someone reading
the code for the first time. `architecture.md` covers the runtime and the big
external decisions (C backend, thread pool, task-based async); this covers how
`compiler/` itself thinks. The module map below says which file holds what.

The pipeline:

```
source (.yafl)
  → tokenize()            parsing/tokenizer.py
  → parse()               parsing/parser.py      (produces the pyast/ AST)
  → compile fixpoint      compiler.py            (types refine until stable)
  → check                 every node's check()   (errors only, no rewriting)
  → AST lowering          lowering/*             (generics, lambdas, tail loops…)
  → global_codegen        pyast/*                (AST → IR OperationBundles)
  → IR lowering           lowering/*             (inline, sync-infer, async…)
  → C emission            codegen/gen.py         (piped through clang)
```

Everything up to C emission is written in a deliberately functional style:
immutable dataclasses, `dataclasses.replace` for every change, read-only
context flowing down, results flowing up. There is no global mutable state.
Learn that discipline once and every module reads the same way.

A pipeline `x |> f` (`PipeExpression`, lowered by `lower_pipe`) and an
interpolated string `$"a{x}b"` (`InterpolatedStringExpression`, lowered by
`lower_interpolation` to a `str_concat_n` over the text pieces and one `show`
call per slot) exist only between the parser and the end of `parse()`
(`__lower_parse_forms`). The port mirrors both (`PipeExpression` / `InterpolatedStringExpression`, lowered
by `lowerParseForms` in `fixupProgram`), and the port's formatter prints them
from the tree before that lowering. `str_concat_n` checks that its operands
are Strings, which is what type-checks a slot's `show`.

A lowered call the user never wrote carries an **origin record**
(`CallExpression.origin`, in both compilers): what it was lowered
from — today an interpolation slot's source text. Type checking runs after
lowering and sees only the call (and the join it feeds); `check()` reads the
origin to phrase the errors about that call in the user's terms (`cannot interpolate `x`: …`) at the
slot's position. The origin is not part of a call's identity. In the port the
field has no default, so every site that builds or rebuilds a call has to
state what becomes of it.

### Module map

Paths are under `compiler/`. The port in `bootstrap/` has the same stages under its own folders (`parse/`,
`resolve/`, `types/`, `lower/`, `ir/`, `codegen/`, `driver/`).

**`pyast/`** — The typed AST used throughout compilation (§1):
- `statement/` — `Statement` hierarchy, one kind per submodule: `base.py` (protocol + shared bases), `function.py`, `classdef.py`, `lets.py`, `types.py`, `control.py`. Statements have `compile()`, `check()`, and `generate()` methods.
- `expression/` — Expression nodes, same one-kind-per-submodule layout.
- `typespec/` — The type system: `specs.py` (representations: `BuiltinSpec`, `NamedSpec`, `TupleSpec`, `CombinationSpec`, `CallableSpec`, `ClassSpec`, `GenericPlaceholderSpec`) and `algebra.py` (`merge` — the one directional type merge, docs/type-merge-design.md — `refine`, `pattern_binding`, `substitute_placeholders`, `solve_trait_constraint`).
- `resolver.py` — Name resolution (`Resolver`, `ResolverRoot`, `AddScopeResolution`, `OperationBundle`).
- `source_files.py` — The program as its source files (`SourceFile`, `program_statements`, `each_file`,
  `each_file_reporting`, `each_file_with`, `scan_each_file`, `scan_each_file_to_list`, `scan_each_file_to_set`,
  `root_resolver_of_files`): every stage from the parse to the end of AST lowering takes and returns a list of files,
  and a root resolver is the files' own indexes merged (#253). A lowering that needs only a file's own statements takes
  them and the driver maps it over the files; one that reads the rest of the program or reports something takes the
  files and builds what it reads itself. What it gathers from the whole program it finds in each file on its own, and
  joins in file order.

**`lowering/`** — the transformation passes, one file each; §6 lists them in order.

**`codegen/`** — IR and C emission:
- `gen.py` — `Application` holds a file's (or the program's) functions/objects/globals; `gen` makes each file's C
  and merges it into the final C.
- `application_files.py` — the program as its files from codegen on (`ApplicationFile`, `each_file`, `each_function`,
  `scan_each_file`, `entity_files`): the same two shapes of pass as in `source_files.py`, and what belongs to no one
  file is in the program's own, the last.
- `ir.py` — `Function`, `Object`, `Global` IR nodes.
- `typedecl.py` — C-level types: `Int`, `Struct`, `DataPointer`, etc.
- `ops.py` — Operation IR (`Call`, `Return`, `Label`, etc.).
- `param.py` — Parameter/variable IR (`StackVariable`, `GlobalFunction`, `NewStruct`, etc.).
- `perfecthash.py` — Used for vtable dispatch.

**`compiler.py`** — Orchestrates the full pipeline. `compile_project()` is the entry point `main.py` uses. `__converge()` re-runs `stmt.compile()` on each statement until the AST converges; `__iterate_and_compile()` then runs the checks and the AST lowering passes, and `__create_c_code()` the codegen and IR passes.

**`parsing/`** — `parselib.py`, the parser combinator library (`Parser`, `Result`, `Error`); `tokenizer.py` (`Token`, `TokenKind`); `parser.py`.


## 1. The node protocol

Every AST node — `Statement` and `Expression` alike — is a frozen-ish dataclass
with the same four methods:

| method | contract |
|---|---|
| `compile(resolver, …)` | One *rewrite step* toward a fixpoint. Returns a NEW node (never mutates) plus a list of statements to hoist to the top level. Must be **idempotent once stable**: compiling an already-resolved node returns an equal node. |
| `check(resolver, …)` | Errors only. Never rewrites. Runs once, after the fixpoint converges. |
| `generate(resolver)` / `generate_to(…)` | Emit IR (`OperationBundle`). Only runs on a fully-resolved tree; unresolved anything here is an upstream bug, not something to coerce around. |
| `search_and_replace(resolver, fn)` | Structural rewrite/visit. The one generic traversal; used by lowering passes and by read-only scans (pass a visitor that returns its argument). |

`generate_to` is `generate` for a sink with an expected type: it threads the
type down where a shared slot needs sizing (ternary/match merges, block
values) and **asserts** that no conversion is needed — it never coerces.
Representation changes (union boxing/widening, tuple rebuilds) exist in the
tree as explicit `ConvertExpression` nodes that each value node inserts over
ITSELF during its own `compile`, when its ground type cannot meet the
receiver's expected type (`conversion.converted` — a no-op on non-ground
types, so a generic template body wraps only a tuple whose fields bind out of
place, which its field names decide and its types do not; monomorphisation
re-enters the compile fixpoint so instance bodies place the rest). Every node owns its own
convergence; there is no conversion-insertion pass. `ConvertExpression`'s
`generate` is the only caller of the `pyast/expression/conversion.py`
emission machinery.


## 2. The compile fixpoint

`compiler.py::__converge` is the heart (the port's `converge`, in
`frontend/converge.yafl`). The program is a list of source files from the parse
onward (#253), and a pass takes each file on its own:

```python
indexes = [index_statements(file.statements) for file in files]
for passes in range(1, _MAX_COMPILE_ITERATIONS + 1):
    resolver = root_resolver_of_indexes(indexes, base)
    outcomes = each_file_with(files, indexes, lambda file, index: file_pass(resolver, file, index))
    if not any(outcome.changed for outcome in outcomes):
        return ...
    ...                                    # the cycle watch's bookkeeping
    files = [outcome.file for outcome in outcomes]
    indexes = [outcome.index for outcome in outcomes]
```

`file_pass` is the whole of a pass for one file: it compiles each of the
file's statements against `resolver` — the program as the pass began — reports
whether that changed the file, and indexes what it made; a file the pass left
alone keeps the index it had. What is left between passes is bookkeeping:
merge the files' indexes into the next pass's resolver (`merge_indexes`, in
file order, which is the index one walk over every statement would build), and
decide whether to go on. In the port each file is a task of its own, and so is
each statement within it.

Each pass rewrites every statement once; the loop stops when a whole pass
changes nothing. There is no dependency ordering and no "phases" — a node that
cannot make progress this pass (a name that doesn't resolve yet, a generic
argument still unknown) simply returns itself unchanged and tries again next
pass, when some other node's progress may have unblocked it. No statement sees
another's output within a pass, in its own file or any other.

**A fixpoint that never settles is usually the PROGRAM's problem.** Two
parameters can chase each other: each `match` arm is a narrow lower bound for
its own parameter, and each forwarding call makes the other parameter's
current type an upper bound, so both narrow, then both widen when those
answers disagree, for ever. The loop watches for that with Brent's cycle
detection — one retained tree (the tortoise), which the hare jumps to whenever
it has travelled the current window, the window doubling each time — so a
cycle of any period closes against it, not merely period 2. The watch starts
at `_CYCLE_WATCH_FROM` passes, because the comparison it costs is a walk of
every file and anything still moving that late is not settling (the port
itself converges in 15).

On a repeat, the two consecutive trees are walked in lockstep and every
INFERRED declaration whose type differs is reported against its own line:

```
Parameter 'x' of 'Test::fa' alternates between 'SA' and 'Sp' across compile passes — declare it
```

The two types are sorted, so the message never leaks which pass caught the
cycle. A cycle with no inferred declaration flipping means a `compile()` that
is not idempotent — the compiler's own bug, and reported as such, as is
exhausting `_MAX_COMPILE_ITERATIONS` without repeating.

**The converged AST is the absolute source of truth for program correctness.**
Between the compile fixpoint (plus its check phase) and the generate stage, the
AST must yield no errors: every name resolved, every type ground where codegen
needs it, every semantically-required conversion present as an explicit node.
Downstream stages — lowering passes and `generate` — make **no semantic
decisions**: they do not resolve, infer, or coerce. In particular `generate`
never coerces: either the types already match, or a conversion node
(`ConvertExpression`) was inserted during compile because the conversion is
semantically correct there. A mismatch reaching `generate` is an upstream bug
and must fail loudly, not be papered over at emission time.

Two further consequences a newcomer must internalise:

**Statement equality is the termination test.** Each file's
`statements == file.statements` is ordinary dataclass `==`. Therefore every
field participating in equality is part of "program identity", and every field
excluded with `compare=False` is declaring *"changes to me must not keep the
loop spinning"*. Excluding a field
is a convergence-contract decision, not a style choice — each such field
carries a comment saying why.

**Types only ever refine.** A stored type starts as a hole and monotonically
gains information; nothing overwrites ground facts. The three primitives:

- `merge(left, right, bindings)` — the one directional type merge
  (docs/type-merge-design.md): LEFT receives RIGHT. Holes fill from the other
  side, a value lifts to the receiver's ancestor, generic arguments are
  invariant, callable parameters reverse; named holes (`bindings`) are a
  use site's type parameters. Returns the best answer, the bindings learned,
  and every contradiction — the caller collects them and carries on.
- `refine(current, resolver, infer)` — THE rule for any statement that stores
  an inferred type across passes (an untyped `let`, an undeclared function
  return type). Gate: refinable only while `current` is missing or carries an
  out-of-scope placeholder. Threshold: adopt only a *concrete* inferred view
  (placeholder blanks may cross a statement boundary and fill later; unresolved
  names may not). The stored type RECEIVES the inference (`merge`, views
  widening). **If you add a new statement kind that caches
  a type, use `refine` — do not hand-roll a latch.** Both historical hand-rolled
  latches were bugs.
- `pattern_binding(pattern, concrete, names)` — does `concrete` fit an
  instance's `pattern` (its own params the holes)? The one question every
  instance lookup asks; partial results are kept and completed on later
  passes.


## 3. Type-system vocabulary

`pyast/typespec/specs.py` holds the spec classes; the algorithms over them
(`merge`, `refine`, `pattern_binding`, `substitute_placeholders`,
`solve_trait_constraint`, …) are the *type algebra*
(`pyast/typespec/algebra.py`); the package `__init__` re-exports both so
callers just use `t.*`. The call-site inference family — what type arguments
should a USE of a generic carry? — lives in `pyast/inference.py`
(`use_site_type_params`, the compile-side consumer of the algebra).

| spec | meaning |
|---|---|
| `NamedSpec("Foo")` | An **unresolved name reference**. Exists only mid-fixpoint; reaching `generate` is a bug. |
| `GenericPlaceholderSpec("T@ab12cd")` | A **declared type parameter** — a blank. Real (abstract) inside the scope that declares it; a hole everywhere else. The `@hash6` of the declaration site makes every placeholder globally unique, so two `T`s never alias. |
| `BuiltinSpec`, `ClassSpec`, `EnumSpec`, `TupleSpec`, `CallableSpec`, `CombinationSpec` | Structural types. `CombinationSpec` is an ad-hoc union `A\|B`; `EnumSpec` is a declared union. |

Three *distinct* levels of "is this type finished?", each with one home:

| predicate | question | placeholder counts as… |
|---|---|---|
| `is_concrete()` | Are all **names** resolved? (context-free) | finished |
| `is_settled(spec, resolver)` | Has it **no hole** anywhere: no missing type, no unresolved name, no blank that means nothing here, no generic without its arguments? (scope-aware) | finished iff it resolves in scope |
| `as_unique_id_str() is not None` | Is it **ground** — a nameable, monomorphised identity? | not finished |

Getting these confused causes latch bugs (adopting `Map<_,_,_,_>` as final) or
scope leaks (a callee's raw `T` landing in a foreign scope). When writing new
inference code, ask which of the three questions you actually mean. Whether a
type may be DECIDED on is always `is_settled`: never list the holes again at a
call site, as each list left some out (#172).

Type inference itself is three paths, all riding the same fixpoint (no
separate constraint solver):

1. **Down** — the expected/recipient type flows into an expression
  (`CallExpression.compile` threads the actual argument tuple and expected
  result into the callee's generic-parameter unification).
2. **Up** — an expression's result type flows into its consumer (`get_type`).
3. **Sideways** — `compile` returns HINTS (`pyast/hints.py`) alongside the
  rewritten node: every load of an untyped let records the type its receiver
  expected, and a `match(x)` records its arm types. A function or lambda reads
  its un-annotated PARAMETERS off its body's hints each pass (re-read, may
  only widen): the narrowest expected type, else their common parent — the
  enum ROOT or the one interface two classes share. Callers never supply a
  parameter's type. A declared type always wins; hints that share no type,
  or none at all, are an ambiguity error naming what was found.

A call compiles its argument, then its callee against the argument shape; a
callee that pins in that pass hands its parameter types straight back to any
argument still open. Ternary and match share one branch rule
(`t.branch_type`): the branches' common type or parent, else their union, and
no type at all until every branch has one.

A *junction* is an expression with branches: a match, a ternary, a `??`,
wherever it stands. Reading a branch's type can lead back to the same junction,
since a name with no stored type is read through to its value. Each junction
entered is therefore recorded on the resolver stack with the branch taken
(`t.junction_type`). On meeting it again the read has recursed: the branch that
led back adds nothing, so the others give the type. That answer only helps to
type the branch: the first visit reads every branch itself, and has no type
until each of them has one.

`where`-clause constraints are discharged at the call site by matching against
the `[trait]` instances in scope (`solve_trait_constraint`, single-step —
combinator types thread their element/error parameters precisely so that no
recursion is needed). A class `where` is carried onto its synthesised
constructor, so constructing `Map(Count(1,5), dbl)` pins the phantom error
parameter with zero annotations.

### Design note: two where-discharge phases, deliberately separate

`where` constraints are solved in TWO places, and this is not unfinished
consolidation — a merge was considered and rejected. They answer different
questions, at different times, from different fact bases:

| | call-site (`typespec/algebra.py::solve_trait_constraint`) | mono-time (`lowering/generics.py::__bind_where_params`) |
|---|---|---|
| runs | inside the compile fixpoint, on the generic *template* | inside the monomorphisation worklist loop |
| question | what type **arguments** should this use carry? | which witness **instantiations** must exist, at what args? |
| facts available | the *declared* `[trait]` instances only (concrete + generic patterns) | declared concrete instances **plus `mono_map`** — the instantiations the loop has already created |
| composition | none needed: each combinator type threads its own params, so one match binds everything | supplied by the worklist itself — each new instantiation adds facts the next iteration consumes |
| name domain | structured `TypeSpec`s | `$generic$`-mangled names, round-tripped via `__reinflate`/`__remangle` |

The fact bases are the crux: pre-monomorphisation, the intermediate
instantiation facts in `mono_map` *do not exist yet* — they are produced by
the very loop the mono-time discharge runs in. A unified solver would have to
carry that growing state into the fixpoint (or the fixpoint's resolver into
the mono loop): an abstraction straddling two lifecycles, for two callers.
What genuinely can be shared already is: both phases delegate the strict
positional match to `bind_from_constraint_match` and the structural match to
`pattern_binding`. If you feel the urge to unify further, that pressure is the
design telling you one of the phases has grown a responsibility it shouldn't
have — look for that instead.


## 4. Name resolution — the resolver onion

A `Resolver` answers `find_type(name)` / `find_data(name)` and a few context
queries. `ResolverRoot` indexes the top-level statements: each file is indexed
on its own (`index_statements`) and the files' indexes merged in file order
(`merge_indexes`), which `root_resolver_of_files` does in one call. The
whole-program analyses a root answers (which enums are complex, which derive
equality) are computed the first time something asks in Python, and when the
root is built in the port, where a lazy value would make every caller wait on
it as a task. Every
scope the compiler enters adds ONE delegating layer that overrides exactly the
aspect it changes and forwards the rest:

- `AddScopeResolution` — a statement's imports (`System::` prefixes).
- `ResolverType` — a generic declaration's type parameters.
- `ResolverData` — a block's locals / a function's parameters.
- loop/block frames — read-only context for `recur` and block-scoped `return`.

Results carry their provenance: `Resolved(scope=GLOBAL|MEMBER|LOCAL|TRAIT,
trait_scope, owner_class)`, which downstream code uses to build `this.`
accesses or trait dispatch without re-deriving where a name came from.

Names are made unique early: the parser suffixes declarations with
`@` + `hash6(line_ref)` — **derived from the source position, never from a
counter**. The same input always produces the same names, at every stage
(IR variable names get structural *path* prefixes via
`OperationBundle.with_prefix`, same principle). If you find yourself wanting a
monotonic counter for a generated name, derive a path-based name instead.
Names made later follow the same rule, by owner or by value, so that no
function's names wait on another's (#246): AST inlining counts the `$inl`
suffixes within each function (`FunctionStatement.inline_suffixes`), renaming
every name an inlined body binds; a static object is named after the function
or global it comes from (`$si$` / `$literal$` + a digest of that name + the
owner's own count, `Function.statics_made`); and a bigint or string literal
after a digest of its value.

A source position (`LineRef`, in both compilers) is more than that
hash's input: it is the file, the line, the 1-based column a token starts at,
and the token's length in characters (#140). The length is compared like the
other fields but is not in the hash. Every position made from source carries
the length of what it marks (a qualified name `System::length` spans its whole
path; a diagnostic or a definition points at a token, not a point), and the
one exception is a position the compiler invents, with no source behind it,
which `LineRef.synthetic` / `invented` and `syntheticLine` / `inventedAt` make
with length 0 and nothing else does. A declaration's own position stays where its unique name was taken from,
and the port's declarations also record where their name is written
(`fNameAt`, `lNameAt`, ...), which is what an editor points a definition at.

`'@' in name` therefore signals "already resolved to a unique declaration" and
resolution code branches on it — bare names get ambiguity handling and import
expansion, hashed names are exact lookups.

Known wart: value bindings shadow lexically (`own if own else parent`), so a
class's own `next` method hides a trait `next` for its inner stream — that is
why the stdlib has the `streamNext` free helper. The fix belongs in trait
dispatch, not name lookup.


## 5. Code generation — OperationBundle

`generate` returns an `OperationBundle`: `stack_vars` (declarations),
`operations` (a flat op list — `Call`, `Move`, `Label`, `JumpIf`, `Phi`, …)
and `result_var`. Bundles compose with `+`; a parent marks a child's position
with `.with_prefix("cond")`, which prepends `cond/` to every internal name —
naming by structural path, so identical shapes generate identical C.

Two side channels flow up through bundles to the construct that consumes them:
`recur_sources` (a `[tail]` loop's back-edges, consumed by the enclosing
`LoopExpression`'s head Phi) and `exit_sources` (block-scoped `return`s,
consumed by the enclosing `BlockExpression`'s end Phi).

The IR is SSA for `StackVariable`s (single definition; validated by
`ssa_validate` immediately after AST lowering and again just before emission).
Heap-field writes (`ObjectField`) don't count — async lowering relies on that.


## 6. The lowering pipeline and its ordering constraints

Ordering knowledge is commented where the ordering happens (`compiler.py`);
this is the collected summary. **AST-level**, after the fixpoint and checks:

| pass | must run… |
|---|---|
| `drops.insert_drops` | between convergence and the check phase (needs converged types to decide droppability; the checks then see the inserted `drop(x)` calls). Inserting triggers ONE re-convergence so the calls resolve. An unused `[linear]` binding with a `Drop` instance consumes by policy; without one, linearity errors as before. |
| `linearity.check_linearity` | on converged templates, pre-monomorphisation (each `<[linear] T>` body checked once). |
| `field_names.erase_field_names` | immediately before monomorphisation, after the last fixpoint that sees the program as written. Tuple field names are sugar: each field read takes its position (`DotExpression.index`), each conversion that binds a tuple's fields by name is rebuilt as the tuple it produces, and every tuple type and value loses its names. Instances are shared by call sites that named their tuples differently, so nothing after this point may consult a field name; a parameter list keeps its names, which are the declaration's own. |
| `generics.convert_generic_to_concrete` | first transform; everything after assumes concrete types. Followed immediately by a re-entry into the compile fixpoint: conversions inside a generic template are undecidable (non-ground types), so each node of an instantiated body places its own `ConvertExpression` only now — before tail loops, so a recursive call's boxed args carry to the loop back-edge. There is no conversion-insertion pass. |
| `lambda_lift.lift_captured_calls` | before `tail_loop` — self-calls must still be calls, since the threaded parameters have to reach the call sites before those become `recur`. A nested helper that captures only to be CALLED sheds the closure: its captures become parameters. `this` is never threaded (it is not a parameter); the hoist keeps it implicit instead. |
| `hoist_nested.hoist_nested_functions` | before `tail_loop`, which wraps a body in a `LoopExpression` that no later body scan can see into. A nested function may be declared in any scope of the body — the body block or a branch of an `if` — and captures what is in scope there. Each nested function goes to one of three places by what it reaches: nothing outside itself → global scope; the enclosing `this` (so, inside a class member) → a sibling MEMBER, which is what keeps the receiver in scope for it; a captured local, or a reference that travels as a value → a closure class, with `this` stored under a renamed field. A member added here has no vtable slot — the slot table was fixed during convergence — so calls to it dispatch directly (`ClassStatement.occupies_slot`). |
| `tail_loop.lower_tail_loops` | before inlining/lambda conversion, while every self-call is still a direct, name-resolved call. A member's self-call is `this.<name>`, not a bare name, and counts as one. |
| `ast_inline.inline_ast` | after tail loops (so it copies loops, not recursive calls). |
| `let_order.order_lets` | after `ast_inline` (every block exists, each capturing nested function is a let-bound lambda) and before `lower_lazy_lets`. Puts each scope's statements — a block, an `if` branch — in an order that evaluates every let before its readers, keeping the written order wherever it can: a let moves only ahead of the first statement that needs it, and other statements never move past one another. The lets on a cycle become `[lazy]`, which `lower_lazy_lets` then lowers like any other. A cycle that needs itself on every path is a `check()` error where it is read (`unevaluable_let_errors`). |
| `lower_lazy_lets` | before `lambdas` — the synthesised thunk closure must go through normal closure conversion. Promotes each top-level let (a destructure too) whose value cannot be a C static to `[lazy]`, then splits every deferred destructure — `[lazy]` or `[future]`, in a block, an `if` branch or at top level — into a let holding the whole value, with the destructure's own attribute and slot type, and a `[lazy]` let per name reading its field, so each deferred value is one slot. |
| `lambdas.convert_lambdas_to_functions` | after everything that synthesises lambdas. |
| `simple_classes.lower_simple_classes` | after lambdas (closure classes exist by now). The tuple a class becomes has no field names either: each field read takes its position here. |
| `block_exits.assign_block_exits` | **last** — after every pass that can create or copy blocks, so each block instance gets unique exit tags. |

**IR-level**, after `global_codegen`. The program stays a list of files
(`codegen/application_files.py`, the port's `ir/application_files.yafl`): each
source file's statements become that file's functions, objects and globals,
and what belongs to no one file (the entry point, the lazy-value machinery, a
literal named by its value, the task subtypes) is in the program's own file,
`$program`, which comes last. A pass works file by file. One that reads only a
file's own entities takes its application (`each_file`); one that also reads
the rest of the program takes the files, and sees the others as they stood when
the pass, or its round, began. What it makes from a file's entities is that
file's: a function's statics and its state machine go where the function is.
A question about the whole program at once is asked of what each file found on
its own, never of the code. Some are answered in rounds, each file passing on
what it reached in the others: what trim keeps, and which functions may
suspend. The rest join the files' findings in one step: which entities are
identical (representation dedup), which functions are recursive, and which
globals can be initialised at startup, and in what order.

Files are told apart by their position, never their name: a library's unit and
the program's file can share one (`test.yafl`). Each entity's name is in one
file only; emission stops on a name held by two, a compiler bug. `trim` leaves
each file's entities in name order, which is the order they are emitted in.

| pass | why there |
|---|---|
| `ssa_validate` | immediately, to catch generator bugs at the source. |
| `trim` → `globalfuncs` | dead-code removal runs between most passes; reachability from the entrypoint. The walk goes in rounds: every file follows the names other files reached in it last round to all they reach within it, and leaves the names it meets in other files to those files. The answer is the one a single walk over the program gives, dead cycles across files included. |
| `literal_discovery` (stage 1) | -O1+, after inlining and dead stores, before `staticinit`: a call whose arguments are literals (constants, or objects the function builds from them) is run by a small IR interpreter (10,000 steps, 64 KiB of data), and its value written back as plain constructions — a literal for the next call. A loop in the function's own code (inlining may move one there) whose starting values are constants is run the same way, and replaced by the values it leaves. Anything else stays a call: nothing is run ahead of where the program runs it. Each file folds its own functions' calls against the program as the round began. Two files may each fill the same static's empty field (two appends onto one list global's last node); the earlier file's folds stand, and the later file's wait for another round. |
| `constant_branches` | between stage 1 rounds: each `JumpIf` whose condition the function's constants decide hardens to `Jump` or goes, and the arm no longer reached is stripped; a `Phi` of one edge is then a constant, so stage 1 runs again, until no branch is decided (eight rounds at most). |
| `staticinit` (stage 2) | a construction of literals becomes a static global (an array trimmed to its length; never a pinned object or another `[pinnable]` one); a lazy global whose initialiser is a constant is settled. In rounds, until one promotes and settles nothing (four at most). Shares the interpreter's reader and emitter. |
| `inlining` (+`deadstores`, `staticinit`) | -O2/-O3 only, iterated to a shape fixpoint with trim in between: functions under the size threshold (`--inline-threshold`, default 5 ops), and at -O3 `[inline(always)]` ones at any size. A function on a call-graph cycle (`trim.recursive_functions`) is never inlined. |
| `sync_inference` | proves which functions can never suspend (they keep the C stack convention). Each file finds what its own functions depend on; then, as in trim, the falls are followed in rounds, a file leaving those it meets in other files to them. |
| `branch_threading` + `copy_propagation` | collapse ternary/match residue so tail calls become recognisable to async lowering. At -O1+ these iterate to a fixpoint with the three known-value stages below — each unlocks the next, and everything deleted here is a slot the state machine never saves. |
| `struct_folding` | fold field reads of locally-built structs (case-of-known-field); the bypassed pack falls to deadstores. |
| `known_tags` | resolve dispatch on statically-known `$tag`s (case-of-known-constructor): `JumpIf` hardens to `Jump` or evaporates. |
| `string_concat` | flatten `a + b + c` append chains into one exact-size `string_concat_n` allocation (no intermediates, no builder overhead). |
| `string_accumulation` | deforest loop-carried `acc + x` accumulators into in-place builder writes (`string_builder_reserve` + dangerous copy over a (buf, off) Phi pair) — naive accumulation loops become O(n); residual reads take exact-size snapshots. |
| _(shared)_ `ssa_defs` | not a stage — the SSA def-chain analysis library (single defs, read counts, static values) the three known-value stages query. |
| _(shared)_ `escapes` | not a stage — the bare-pointer escape query (`bare_pointer_in`, `op_publishes`) that `stack_promotion` and `fast_stores` must answer identically. Reading a FIELD of an object is fine; the pointer travelling is what disqualifies. |
| `sroa` | **every** -O level: splits projection-only aggregates so an async frame doesn't root dead sibling fields across a suspension. Space-correctness, not optimisation. |
| `async_lower` | the big one: outlines suspending functions into hot path + `$async` state machine (see `architecture.md`). The machine's body runs on ordinary C locals; state fields are read/written only at park (store the site's live set) and resume (reload it) — heap traffic and GC write barriers scale with suspensions taken, not ops executed, so a fused pipeline loop runs at hot-path speed. The resume joins are deliberately phi-lowered (dispatch loads write the same names the sync edge defines); `ssa_validate` exempts `*$async` from the single-definition check. |
| `fast_stores` | -O1+, LAST: sets `ObjectField.fresh` on every store it can prove needs no write barrier — the object was allocated in this function and no safe point (`Call`/`NewObject`/`RuntimeInvoke`) and no publication has intervened. A forward must-analysis run as a repeated linear sweep with a label→fact map, not over a built CFG. Must run AFTER `async_lower` (which emits the state object's live-set save, by far the biggest population of such stores) and AFTER `pinnable_reads` (its `object_resolve` wraps are what keep `[pinnable]` objects out of the pass for free). Post-SSA, so a def-chase would be wrong: `$state` names the fresh object on the suspend path and the state PARAMETER on the resume path. **MEASURED 2026-09-20, and the result is not what the barrier count suggests:** on the -O2 port self-compile it removes 14,828 of 25,217 `GC_WRITE_BARRIER` sites (−58.8%), but a controlled A/B of two bootstrap binaries (same compiler, pass stubbed vs on) showed **no CPU win** — 384.9s vs 398.8s mean, against a 22s spread within the baseline arm itself. The barrier is a predictable branch on a usually-false global, so its static count was never the thing worth optimising: **do not quote the −58.8% as a speedup.** The same A/B also read peak RSS 1.64 → 1.88 GiB, but that run used `YAFL_HEAP_SIZE=6G` against a ~1.9 GiB peak, so the cap never bound and the number is INVALID by the standing rule that peak RSS is only valid when the heap cap BINDS. Re-measure at binding caps, or quote the frontier, before believing any RSS claim about this pass. |
| `representation_dedup` | last, once every function was optimised alone: merges the objects, functions and globals whose representation is identical (one instantiation's code under another's names). Each file describes its own entities and, once the descriptions are compared, redirects its own references. |
| `uninit_check`, `ssa_validate` | final sanity before emission. |

**C emission** (`codegen/gen.py`, the port's `codegen/gen.yafl`) makes each
file's C on its own, through a type cache of its own, in categories, then
merges them into ONE text, which compiles whole or as K units
(`-DYAFL_UNITS=K -DYAFL_UNIT=i`, `c_units.py`). The struct declarations are
merged without repeats: a shape is named after its body
(`struct_anon_<digest>_t`), so one the files share has the same declaration in
each. The vtables are ordered by `extends` across every file, since a
vtable's initialiser reads its parents' `obj_*` values. The typedefs,
forwards, globals and GC roots are appended in file order; the data belongs to
unit 0, and each file's function bodies go whole to one unit, the files dealt
round robin. The vtable hashing and the `--profile` numbering are the
program's, worked out before any file's C is made.


## 7. Name-mangling glossary

| sigil | meaning | minted by |
|---|---|---|
| `name@Ab12Cd` | unique declaration id, `hash6` of the declaration's source position | parser |
| `name$generic$<sig>` | monomorphised instance of a generic | `lowering/generics.py` |
| `name$async` | the state-machine half of a suspended function | `lowering/async_lower.py` |
| `$asynccommon`, `$state`, `$sv_*` | async-lowering internals (shared cold path, state object, synthesised stack vars) | `lowering/async_lower.py` |
| `Lazy$<irmangle>` | per-IR-type lazy thunk stub class | `lowering/lazy_thunks.py` |
| `$tag`, `$s0…` | by-value tagged-union struct fields | `pyast/union_repr.py` / `codegen/typedecl.py` |
| `$pipe@Ab12Cd` | the capture-avoiding intermediate a `\|>`-lambda beta-block binds its argument to | parser (`__to_pipeline`) |
| `$drop_keep@Ab12Cd` | a drop-wrapped scope's saved result (computed before the drops run) | `lowering/drops.py` |
| `cond/`, `args/`, `expr/`… | structural path prefixes on IR names | `OperationBundle.with_prefix` |


## 8. Invariants that will surprise you

- **`EnumSpec.__eq__` excludes `type_params` and `all_fields`.** Two specs with
  the same root and active leaves are the same type; the excluded fields are
  metadata for the generics-redirect pass. Consequence: use `is` (not `==`) to
  detect stale spec copies, and `meet` descends enum `type_params` explicitly.
- **A union's `.types` is not canonically ordered** — only the *identity*
  (`as_unique_id_str`, a sorted id set) is canonical. Never match union members
  positionally; `meet` and member dispatch are set-based. `A|B|C` *is*
  `(A|B)|C`, and `Int|Int` *is* `Int`.
- **`compare=False` fields are convergence-contract exclusions** (§2). Adding
  one without a justifying comment is a review flag.
- **`Never` (an enum with no variants) is an ordinary type** whose only special
  fact is that it has no constructor. No collapsing, no assignability magic;
  `match` must still cover it.
- **Functions are async by default**; pure non-suspending recursion runs on the
  C stack and *can* overflow — deep loops must be `[tail]` (lowered to real
  loops) or folds.
- **`io_t` is single-threaded, one task per handle**; `worker_node_t` is
  single-use (one post, one fire).
- **The compile loop's non-convergence error is real**: if you make a
  `compile()` non-idempotent (e.g. minting a fresh name each pass), the loop
  raises after 100 iterations. Derive names from source positions or structure,
  and it cannot happen.


## 9. Suggested reading order

1. `compiler.py::__iterate_and_compile` — the fixpoint (10 lines).
2. `pyast/statement/base.py` `Statement` / `pyast/expression/base.py`
   `Expression` — the protocol.
3. `pyast/typespec/specs.py` header, then `pyast/typespec/algebra.py`
   (`merge`, `refine`, `pattern_binding`) — the vocabulary of §3.
4. `pyast/resolver.py` — the onion; read `DelegatingResolver`'s docstring.
5. One simple node end-to-end: `pyast/expression/ternary.py` (compile → check
   → generate, with `generate_to` coercion and path-prefixed bundles).
6. `pyast/union_repr.py`'s module docstring — the union representation model.
7. `lowering/async_lower.py`'s header comment — the task lowering, alongside
   the async section of `architecture.md`.

Then pick any test in `compiler/tests/` (they are mostly end-to-end: compile a
small program, run it, assert the exit code) and step the pipeline with a
minimal `.yafl` file via `python main.py -c out.c input.yafl`.
