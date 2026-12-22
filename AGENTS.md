# AGENTS.md

Guidance for coding agents (and people) working in this repository.

The Python compiler is in `compiler/`; `bootstrap/` is its port to YAFL (the self-hosting compiler, built as
`build/yaflc`); the C runtime is `yafllib/`. The two compilers must stay in step: a change to one is made in the other.

**Reviewing a pull request:** follow [PR reviews](#pr-reviews) below.

## Commands

**Build** the runtime, the staged `System` library (`build/stage`) and the port (`build/yaflc`), which the commands
below use:
```bash
cmake -B build && cmake --build build -j$(nproc) && cmake --build build --target yaflc
```

**Run every correctness gate (build, ctest, examples):**
```bash
python3 full_protocol.py                      # fast: port, [test] folders, self-compile, all at -O3
python3 full_protocol.py --full               # the regression; logs under build/protocol-runs/
python3 full_protocol.py --compiler python    # against the Python compiler
```
The fast path is the default (and what CI's manual runs use); it reuses the
Python build of the port while the Python compiler is unchanged
(build_bootstrap.py --reuse). `--full` is opt-in, and what CI runs on pull
requests and every commit to main. Prefer it over running the pieces
by hand before a commit. The speed figure is the self-compile time each run
reports on its ctest line (`self_compile_o3 …s`).

**Run all tests:**
```bash
cd compiler && YAFL_BOOTSTRAP_BIN=../build/yaflc YAFL_LIBYAFL_A=../build/yafllib/libyafl.a \
PYTHONHASHSEED=0 unittest-parallel -j 0 -s tests -t .   # YAFL_COMPILER=python for the Python compiler
```
Behaviour tests belong in a YAFL `[test]` folder, not in Python: `compiler/yafl_tests/`
(the compiler's behaviour; built and run at -O3, and at -O0 to -O3 on the full path) and
`compiler/stdlib_tests/` (the stdlib), each built into one test binary by the compiler
under test. Python keeps only what a `[test]` cannot check: compile errors and
warnings, the shape of the emitted C, and runs that need a particular
environment. The runner executes every test in its own subprocess, capturing
its stdout and stderr into the result, so a test that prints or crashes affects
only itself.

`yafl_tests/` layout — the standard: one file per topic, named after the Python
module it replaced, and ONE NAMESPACE PER TEST, `CompilerTests::<Topic>::<Test>`.
Each namespace holds a program exactly as written, its `main` renamed
`program`, and the `[test]` that checks it:
`ret assertEqInt(program(), <exit code>, "program()")`. A program that prints
keeps printing: the test declares what it must print,
`[test("…", stdout = "…")]`, and the runner compares the stdout it captured.

**Run a single test:**
```bash
cd compiler
python -m unittest tests.test_compiler.Test.test_add
python -m unittest tests.test_parser.Test.test_parse_simple_named_type
```

**Compile a yafl file** — either compiler, the same command line:
```bash
python compiler/main.py [-O 0|1|2|3] [--profile] [-c out.c] [-a out.s] [-o binary] [-L libdir] [--test] input.yafl|dir
build/yaflc [-O 0|1|2|3] ... (identical arguments; finds System via -L or YAFL_PATH, e.g. -L build/stage)
```
`build/yaflc` also has `--format` and `--format-check` (layout per `docs/style.md`) and `--version`; the Python compiler
does not, as it only builds the port.
Output is C code piped through `clang` (requires `libyafl` at link time). Use `-c` to emit C without linking. `--profile` instruments the whole program (exact call counters + sampled CPU time; the binary writes `callgrind.out.<pid>` + `.folded` at exit — see `docs/profiling-design.md`). Heap profiling: `YAFL_HEAPPROF=<path>` makes any binary write a live-heap census (massif format); adding `YAFL_HEAPPROF_SAMPLE=<bytes>` in a `--profile` binary also writes a pprof `inuse_space` profile by allocation site — see `docs/heap-profiling-design.md`.

## Architecture

**yafl** is a functional language. Both compilers have the same pipeline; this section describes the Python one in
`compiler/`. The port in `bootstrap/` has the same stages under its own folders (`parse/`, `resolve/`, `types/`,
`lower/`, `ir/`, `codegen/`, `driver/`).

```
Source (.yafl)
  → tokenize()             parsing/tokenizer.py
  → parse()                parsing/parser.py
  → compile() fixpoint     compiler.py  (re-runs until the AST stops changing)
  → AST lowering passes    lowering/
  → codegen to IR          codegen/
  → IR lowering passes     lowering/
  → C source               (passed to clang)
```

### Key modules

Paths below are under `compiler/`.

**`pyast/`** — The typed AST used throughout compilation (theory of operation: `docs/compiler-internals.md`):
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

**`lowering/`** — transformation passes; the full ordered list with each pass's
ordering constraint lives in `docs/compiler-internals.md` §6. Highlights, in the order they run:
1. `drops.py` — affine auto-release: unused `[linear]` bindings consume via their `Drop` instance (runs between convergence and checks).
2. `linearity.py` — linear-type checking (exactly-once, after drops, before monomorphisation).
3. `generics.py` — Monomorphise generics (name-mangles as `name$generic$type_sig`). The compile fixpoint then runs
   again, and each node of an instantiated body places its own `ConvertExpression`: there is no conversion pass, and
   generate never converts.
4. `tail_loop.py` / `ast_inline.py` — `[tail]` recursion → loops; AST-level inlining.
5. `strings.py` / `integers.py` — Lower literal constants.
6. `lower_lazy_lets.py` / `lambdas.py` — `[lazy]` thunking, then closure conversion.
7. `inlining.py` / `async_lower.py` / `trim.py` and friends — IR-level, after codegen: inline, task lowering (async by default, sync when provable), dead-code elimination between most passes.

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

### Language concepts

- **Namespaces** declared with `namespace Name`; names are qualified as `Namespace::Name`.
- **`typealias`** gives a type another name (`typealias Float : Float64`, `typealias None : ()`); the built-in
  primitives are named this way (`__builtin_type__<bigint|str|bool|int32|…>`).
- **`__builtin_op__<type>("op_name", …)`** is the escape hatch for primitive operations.
- **Interfaces** are nominal: a class implements an interface only by naming it, `class Box<T>(…) : Sized | Counted`.
- **Generics** use `fun f<TVal>(…): TVal where TraitInterface<TVal>` syntax; trait instances are declared as `let [trait] name: Trait<Type> = Impl()`.
- **Lambdas** use `(x: Type) => expr` and are lowered to named functions.
- **Pipeline operator** `|>` passes a value (or tuple) into a lambda/function.
- **Bind operator** `?>` threads unions: the lambda's typed parameter names the member it handles, every other member (None, error classes) passes through — `compiler/stdlib/System/result.yafl`; an `(io, v)` overload serves IO chains.
- **`match`** destructures union types.
- `main()` must return `System::Int` (bigint) with no parameters.

### stdlib

`compiler/stdlib/` is the `System` library, used by both compilers (the build stages it as `build/stage/system.yl`;
the Python compiler loads it when `use_stdlib=True`). Its folders mirror the namespaces they hold — `System/`,
`System/IO/`, `System/Json/` and so on — and a unit is identified by its PATH RELATIVE TO THE LIBRARY ROOT
(`System/IO/fs.yafl`), loading in that order. A `.yl` package stores the same
relative path as its zip entry name, so a library presents identical names in
an identical order however it is shipped. The name feeds `LineRef.hash6`, and
so feeds every generated symbol.

## PR reviews

How a pull request on this repository is reviewed, by a person or an agent.

A review **reads and reports**. It does not edit files, commit, push, or post to GitHub. Whoever asked for the review
decides what to act on.

### 1. Gather the inputs

Given a PR number (or a branch, when there is no PR yet):

```
gh pr view <N> --json title,body,headRefName,baseRefName,closingIssuesReferences
gh pr diff <N>                        # or: git diff origin/main...<branch>
gh pr checks <N>                      # CI state
gh issue view <M>                     # each issue the PR closes
```

- Read the PR description and the issue: the review judges the change against what it set out to do.
- Read the diff in full, then the surrounding code of every hunk that is not obvious on its own. A finding about code
  you have not read is a guess.
- Note the CI state. A red or missing run is a finding in itself (House rules, **Process**).

### 2. What to judge, in order

1. **Correctness.** Does it do what the issue asks, for every input it accepts? Look for mis-compilation, a case a
   `match` misses, an error that is built and then dropped, an assumption that holds only because of pass order.
2. **Parity.** The YAFL compiler in `bootstrap/` is a *port* of the Python compiler in `compiler/`. A change to one
   needs the same change in the other: same mechanism, same helpers, mirrored names, same data structures (a Python
   `dict`/`set` is a `Dict`/`Set` in the port, never a list scanned for its key). A difference between the two is a
   finding unless the PR says why.
3. **Clarity of purpose.** Can a reader tell what each new function, type and file is *for* from its name and its
   header comment? Comments explain why, not what.
4. **Navigation.** Can a reader find their way: the entry point of a file first, sections with banners, related code
   together, the same order in both compilers?
5. **Maintainability.** Will the next change be easy and safe? Look for duplicated logic, data repeated where it should
   be shared, workarounds standing in for a fix, and code that only works by accident.
6. **House rules** (below).
7. **Generated code.** A design that predictably produces poor C (needless heap allocation, redundant loads and
   stores, missed constant folding) is worth a finding. The compiler's own speed is not, unless the PR is about it.

If a decision looks odd but is intentional and sound, say so instead of flagging it.

### 3. House rules

Each rule below has been asked for in an earlier review. A breach is a finding.

**YAFL code**
- A value rebuilt from another value of the same type is `with v(changed = …)`, never a constructor call that copies
  the unchanged fields across. A constructor call is for a new value.
- Data every variant of an enum carries is a field of the enum's root (or of a middle level), not a copy in each
  variant with an accessor function to read it.
- A constant is a top-level `let`, never a zero-argument `fun`.
- Top-level functions declare their parameter types. Untyped parameters are for nested functions and lambdas only.
- A value that flows through several steps is a `|>` pipeline, one stage per line with `|>` at the start of the line,
  not nested calls read inside out.
- An effect is a statement. Never `let _x = call(…)` to run a call for its effect: an unused `let` may be removed.
- Lookup by key uses a `Dict` or `Set`; a `List` is for iteration.
- No mutable state shared between functions: context goes down as parameters, results come back as values.
- Layout follows `docs/style.md` (`yaflc --format-check` must pass).

**Both compilers**
- A name is made of whole words a reader can say: `destructure`, `statement`, `line`, never `d`, `st`, `stmt`, `lr`,
  `acc`. A helper takes no letter prefix (`destructureSlotType`, not `dSlotType`), and no word loses its vowels
  (`rewriteStatements`, not `rwStmts`). Locals and lambda parameters included.
- A helper used by one function is nested inside it; a top-level `_name` is for a helper with several callers.
- Each pipeline stage has its own lowering file with a single entry point.
- A walker over the AST or the IR handles every variant. A catch-all arm silently skips a variant added later.
- Invalid input produces a located error from `check()`, never a crash.
- An error, once found, is returned. It is never dropped, filtered out or turned into a default.
- Compiler warnings are never filtered or suppressed: an unused-parameter warning means a use was deleted.
- Ambiguity is an error. No "most specific wins" rule, no tie-break.
- A limit (stack size, pass count) is never raised to make a failure go away; the cause is found and fixed.
- Code generation never converts a value: conversions are inserted explicitly before it.

**Tests**
- A bug fix comes with a test that fails without the fix.
- A behaviour test is a `[test]` in `compiler/yafl_tests/` (compiler behaviour) or `compiler/stdlib_tests/` (the
  stdlib), one namespace per test, the program written out as it would be used. Python tests are only for what a
  `[test]` cannot check: compile errors and warnings, the shape of the emitted C, runs that need a special environment.
- No test that depends on timing or luck to pass.

**Text**
- British English (behaviour, optimise, colour).
- Do not use "spelling" to mean a form or way of writing something; say what is meant.

**Process**
- CI is green on the PR's latest commit, or the review says which job failed and why.
- The change does what its issue asks, and no more. Unrelated changes belong in their own PR.

### 4. The report

Start with one or two sentences: what the PR does and whether it is ready to merge.

Then the findings, most severe first:

- **critical** — wrong output, a crash, data loss, a parity break that changes behaviour.
- **major** — a house-rule breach, a maintainability or navigation problem, a missing test.
- **minor** — naming, comments, small tidy-ups.

Each finding gives:

1. where: `path:line` (a range if needed);
2. the problem, in one sentence;
3. why it matters;
4. the fix, concretely: the code it should become when that is short.

When the same problem appears in many places, report it once with the count and a few locations, and say how to find
the rest (a `grep`, for example).

Questions for the author go in their own section at the end, one per line, each one answerable on its own. Never mix a
question into a finding.

Close with the one or two things most worth fixing first, and anything that is done particularly well.
