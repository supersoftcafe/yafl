# AGENTS.md

YAFL is a functional language. The Python compiler is in `compiler/`; `bootstrap/` is its port to YAFL (the
self-hosting compiler, built as `build/yaflc`); the C runtime is `yafllib/`.

- **Changing code?** Follow [Coding](#coding), whether you are a person or an agent.
- **Reviewing a pull request?** Follow [REVIEW.md](REVIEW.md).

## Coding

### Make the smallest change that properly solves the problem

1. Before editing, read the code you will change and its callers. Say what is wrong and which functions must change.
2. Edit in place. Do not rewrite, move, rename or reformat code the task does not need changed. If a rewrite is the
   right fix, stop and propose it.
3. Existing code that looks odd may be there for a reason. Find out why before removing it.
4. Fix the cause. Do not add a special case, raise a limit, suppress a warning or drop an error.
5. For a bug, write the failing test first.
6. Make the same change in both compilers, with the same mechanism, names and data structures.

### Before you say it is done

Read `git diff` as a reviewer who did not write it.

- For each hunk: does the task need it, and what input breaks it?
- For each deleted line: what did it do, and what does that now?

Revert what you cannot justify, then run the tests that cover the change.

### Write code like this

- **Names** are whole words, locals and lambda parameters included: `statement`, not `stmt`.
- **Helpers** are nested inside their only caller; a top-level `_name` has several callers.
- **Values:** `with` to change one, a top-level `let` for a constant, `|>` for steps, `Dict`/`Set` for lookup by key.
- **Functions:** top-level ones declare their parameter types. State goes down as parameters and comes back as results.
- **Enums:** a field every variant carries belongs on the root. A walker names every variant, with no catch-all arm.
- **Interfaces** (the port): what the compiler asks of a concept is declared in `Bootstrap::Interfaces`, each interface in
  a file of its own, apart from what implements it. Each kind of expression is a class in a file of its own.
- **Effects** are statements, never `let _x = call(…)`: an unused `let` may be removed.
- **Errors:** invalid input is a located error from `check()`, never a crash. Ambiguity is an error, never a tie-break.
- **Stages:** each has one lowering file with one entry point. Conversions are inserted before codegen, never in it.
- **C** code works on the common 32-bit and 64-bit architectures, and assumes no byte order. Each value has the C type
  meant for its purpose: `size_t` for a size or an index into memory, `uintptr_t` for an address held as a number,
  `int64_t` only where the value needs 64 bits on every target.
- **Tests** of behaviour are YAFL `[test]`s ([where they go](#commands)), and never depend on timing.
- **Text** is British English; comments say why, not what. YAFL layout is [docs/style.md](docs/style.md).

### Commit messages

- **Say simply what changed**, and why if that is not obvious. Leave out the deep details: they belong in the pull
  request or in the code.
- **Write correct English**, in whole sentences with their articles and verbs, as you would to a colleague. Do not write
  in telegraphic fragments.
- **The title** is one short line. Most commits need only one to three more sentences, after a blank line.
- **Do not sign off as Claude** or any other tool: no `Co-Authored-By` line, no session link and no "Generated with".
  This applies to the descriptions of pull requests too.

```
Remove the [final] attribute from all classes

A class cannot be inherited from, so the attribute had no purpose there.
```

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
requests and commits to main, unless only files no test reads changed. Prefer it over running the pieces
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

## Finding your way

- [docs/compiler-internals.md](docs/compiler-internals.md): how the compiler works, its module map, and every pass
  with its ordering constraint.
- [docs/reference.md](docs/reference.md): the language. [docs/README.md](docs/README.md) lists everything else.

## Language concepts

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

## stdlib

`compiler/stdlib/` is the `System` library, used by both compilers (the build stages it as `build/stage/system.yl`;
the Python compiler loads it when `use_stdlib=True`). Its folders mirror the namespaces they hold — `System/`,
`System/IO/`, `System/Json/` and so on — and a unit is identified by its PATH RELATIVE TO THE LIBRARY ROOT
(`System/IO/fs.yafl`), loading in that order. A `.yl` package stores the same
relative path as its zip entry name, so a library presents identical names in
an identical order however it is shipped. The name feeds `LineRef.hash6`, and
so feeds every generated symbol.
