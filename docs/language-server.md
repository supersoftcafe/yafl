# The language server

`yaflc --lsp` is the compiler serving the
[Language Server Protocol](https://microsoft.github.io/language-server-protocol/)
on stdin and stdout. An editor starts it for a workspace and asks it about the
program as it is edited. The VS Code extension in `vscode-yafl/` is a client
for it; any LSP client can use it the same way. Only the YAFL compiler has
the flag: the Python compiler does not serve.

## What it answers

| Request | Answer |
|---------|--------|
| `textDocument/diagnostic` | Every error and warning in the document, from an analysis of the whole program. The client pulls them; the server does not push. |
| `textDocument/definition` | Where the name under the cursor is declared: a function, a local, a parameter, a field or member reached through `.`, a class or an enum, in the program or a library. |
| `textDocument/references` | Every use of that name in the program, with its declaration when the client asks for it. |
| `textDocument/formatting` | The open document in the layout `yaflc --format` gives it (`docs/style.md`), as one edit. Text that does not parse is an error reply, located. |
| `textDocument/rangeFormatting` | The statements the selection touches, in the innermost block holding it (declarations at the top level, statements of a function body or an `if`), formatted at that depth; nothing else changes. |
| `yafl/tests` | Not part of the protocol: the program's `[test]` functions, for a client that builds and runs them (below). |
| `yafl/analyse` | Not part of the protocol: the whole program analysed again (below). The reply, `null`, comes when it is done. |

Documents are synchronised whole on every change. Positions are UTF-16 units,
the protocol's default: a character beyond U+FFFF is one column to the
compiler and two to the client.

## Tests

`yafl/tests` takes no parameters and answers `{edit, tests}`. `tests` is every
`[test]` function in the program, in id order (the binary runs them in file
order):

```
{"id": "Demo::addition", "description": "adds",
 "uri": "file:///work/main.yafl", "range": {…}}
```

The `id` is the name `yaflc --test` builds into the binary's registry, so it is
what `--list`, `--filter` and the run's `test_end` events call the test; the
`range` is the function's name. They come from the analysis, so listing them
builds nothing, and they are there while the program has type errors. While
the text does not parse, the list is the last one that did, so an editor's tree
does not empty mid-edit (its ranges are those of that text); a program that
never parsed has none.

`edit` numbers the edit the answer is of: every `didOpen`, `didChange` and
`didClose` counts one, and so does a change to a file on disk the editor has
not got open. A client that builds a test binary keeps the number, and builds
again only when a later answer carries another. The compiler keeps no cache and
hashes nothing: this server is the one that is told when the program changes.

A change on disk reaches the server as `workspace/didChangeWatchedFiles`, which
the client sends when its extension watches `**/*.yafl`. One that names a file
an open document holds is not an edit, since the document's text already
replaces the file; a save reports itself this way, and must not make the binary
stale. The number starts again at 0 with each server, so a client drops what it
built when the server restarts.

The client always saves what is unsaved before it builds: the compiler reads
the disk and the server reads the documents. A binary built from a disk that
lags a document would be taken for current once the document is saved, since
a save is no edit. A document that cannot be saved stops the run.

## Positions

The compiler counts lines and columns from 1, columns in characters; the
protocol counts from 0, in UTF-16 units. Every position the compiler keeps
says how long the token it marks is (#140), so a range is exact:

- a diagnostic's range is the token the error points at, the whole of a
  qualified name such as `System::nosuch`; a position the compiler made up has
  no length, and its range is empty, which a client shows as the word there;
- a declaration records where its name is written, apart from the position its
  unique name is taken from (`fun` and `let` keep theirs), so a definition
  points at the name;
- a use is the name as written. For a qualified path it is the last segment,
  so `System::length` leads to `length` from `length` and nowhere from
  `System`. A name the compiler wrote for the program, such as the `show` an
  interpolation calls, has no length and is no use.

Backticks are part of a name: `` `my fn` `` is selected whole, wherever it is
declared or used. An operator used as one is written without them (`+` in
`a + b`) and is that single character.

The text at a span is checked to be the name before it is offered to the
client; a position that marks something else is dropped, not shown.

## The program

The workspace folder is the program: every `.yafl` file under it, each named by
its path relative to the folder, exactly the units `yaflc <folder>` compiles.
Libraries are what is installed, outside it, unless the folder is itself a
library (below). A document the editor has open
replaces the file on disk, until it is closed. A document outside the
workspace folder has no diagnostics. With several folders open, the first
is the workspace and the others get nothing.

## The libraries

The installed libraries are found as a compile finds them: `YAFL_PATH`, then
the install of the `yaflc` running, which it locates from its own real path
however it was started. A compile prunes
each library to the namespaces its program reaches; the server cannot, since
an edit can add an import at any time, so it loads every library whole. The
libraries are converged and checked once, each on the ones beneath it, the
first time they are needed. Each analysis then converges and checks only the
program, on top of them.

When the libraries cannot be loaded, every document shows why: each error
with its file and position, since a library's file is not one the editor has.
The next analysis tries again, so a library fixed meanwhile is picked up.

A library installed as a `.yl` keeps its sources inside the zip, where an
editor cannot open them. The server writes them out where a compile writes the
library's native files, `<process temp folder>/libs/<name>/`, so a definition
in one opens a file. That folder belongs to the server and goes when it exits.

## A library folder

A workspace folder with a `yafl.toml` is a library, and opening it is how a
library is edited. The folder is still analysed as the program, on top of the
installed libraries, but the installed copy of itself would clash with it, so
the libraries beneath it leave out:

- the installed library of the same name, which the folder shadows exactly as
  `-L` would shadow it in a compile (a manifest with no name never shadows);
- every installed library built on that one, or on the folder, found by
  following the namespaces they refer to.

A library that merely declares a namespace the folder also declares is kept,
so the rule that a program may not declare into a namespace a library lists
still reports the clash. Opening `compiler/stdlib` in the editor this way
analyses it as `System` with the installed `System` out of the way.
The manifest is read once when the server starts, with the libraries.

## Analysis

Analysis is lazy. Opening, changing or closing a document only records its
text. A request that answers from an analysis runs one first if the stored one
is older than the latest edit, so a burst of edits costs one analysis, and no
answer comes from text older than the request.

An analysis is a compile's front end: parse, converge, and the checks that
follow, stopping before lowering. Every error a program can have is found by
then; one found later is a compiler bug, not something to show the user.

The first analysis is of the whole program, and so is one the client asks for
with `yafl/analyse`. It leaves a baseline: each file's text, and its statements
converged and prepared for the checks, with the index names are looked up in.
Every other analysis is of the files edited since: those whose text is not the
baseline's, and those added or removed. They converge and are checked as a
layer of their own, on the baseline's other files, as the program is on the
libraries. The other files are not indexed again: their indexes are merged. So
an edit costs what its files cost and that merge, not what the program does.
Every file not edited keeps what the baseline found in it: its diagnostics, its
uses of names and its declarations. So an edit that breaks another file shows
there only at the next whole analysis. The editor asks for one with the command
**YAFL: Analyse the Whole Workspace**. A client that can refresh
(`workspace.diagnostics.refreshSupport`) is then sent
`workspace/diagnostic/refresh`, the one request the server makes, so that it
pulls every document's diagnostics again.

A whole analysis that stops before the checks (the program declares into a
library's namespace, has an invalid regular expression, or does not converge)
leaves no baseline, and the next analysis is of the whole program again. Each
file is parsed only when its text has changed.

A declaration's unique name is where it is written, so an edit that moves one
renames it, while the files not edited still use the name the baseline gave
it. An edited file's declarations that other files can name (its top level,
enum variants included, and the fields and members of its classes and enums)
take back the baseline's names: the n-th declaration of a name in a
declaration is the n-th of that name there in the baseline. Where a name is
now declared more or fewer times than in the baseline (an overload added or
removed), its declarations keep their new names, and the other files' uses of
them are out of date until the next whole analysis.

Navigation needs no index of its own. Every declaration's name is unique from
the parse on (`name@hash`, the hash taken from where it is declared or, in a
file edited since the last whole analysis, from where it was then), and
convergence resolves each name the program uses to the one it means. So the
declarations by unique name, and every use in the converged program, are the
whole index.

## Files that do not parse

The file someone is typing in seldom parses. It is analysed all the same, as
far as it could be read, and its parse errors are reported beside what the
analysis finds. Only the server does this: a compile stops at the parse errors,
and the formatter refuses a file it would lose parts of.

The parser skips a statement it cannot read, up to the next line that is not
indented under it, and reads what holds the statement as if it were not there.
So a broken line in a function's body costs the statement it is in, which may be
that line or every arm of a `ret match(…)`. A broken header costs the
declaration, which leaves its name, its parameters or fields, and the statements
under it. A parameter that cannot be read is known by its name, so that the uses
of it do not lead to something else that is called the same. A value that cannot
be read, after a function's `=>` or a `let`'s `=`, costs only itself. A `let`
typed at the left of a body has nothing under it, so the lines after it are left
to the declaration they were in.

What was skipped may be what another declaration needs, and an error for want
of it would only say again that the file does not parse. So a declaration is
checked when nothing skipped can have changed what it means. Which ones that
leaves out depends on where the parse error is:

| The parse error is in | Not checked until the file parses |
|-----------------------|-----------------------------------|
| the body of a function, or the value of a `let`, that declares its type | that declaration, or the class or instance it is in |
| any other part of a declaration: its header, or the body or value its type is inferred from | that declaration, and those that use it, or one whose signature does, or a member of an instance that gives it |
| a line of a class that starts no declaration | the class, and those that use it, or use one whose signature does |
| a `namespace`; a line of a file or an interface that starts no declaration; or a declaration whose name cannot be told, when there are lines under it | every declaration: any of them may need what is missing |

A name that the file declared when it last parsed, and does not now, may also be
in what was skipped: that of a declaration being renamed, or whose attributes are
being typed. What uses it is not checked. When it was a type's, nothing is, since
a type that cannot be found holds back more than what names it: no enum has
equality while a type in a field of one of them is missing. Nor is anything when
the file has an `import` or an `instance` fewer than it had, which any declaration
may need.

That is known only if the server has seen the file parse. While it has not, every
declaration goes unchecked when an `import` cannot be read, or when the name of a
declaration cannot be told or may not be all there.

What is not checked is still resolved, so the names in it lead where they
should. A name whose declaration could not be read leads to where it is being
written, from the other files as well. The declaration it had at the last whole
analysis is not put back in its place: that is as old as the analysis, and is
what is being changed.

A file that did not parse at the last whole analysis left the others analysed
without what could not be read of it. What was in doubt then stays so until the
next one, which is made as soon as that file parses.

The limits of this:

- Names lead nowhere in the statement that was skipped, nor where they need what
  a header lost: the type of a parameter, a type parameter, a result type, or a
  field of an enum.
- A name whose own declaration was skipped leads to another that it could be of,
  if there is one: a local whose `let` is gone, or one overload of several.
- Names in doubt are compared without their namespace, so another declaration of
  the same name goes unchecked too.
- What a file has declared since it last parsed is not missed when it loses its
  name again, and what uses it is reported. So is what uses a declaration that has
  lost its keyword, but not the space after it, in a file that the server has not
  seen parse: that line is read as part of the declaration above it.

The rules are in `bootstrap/lsp/doubts.yafl`, and what the parser leaves of a
skipped statement in `bootstrap/parse/parser.yafl` (`_remnant`).

## The loop

The server runs on `System::Server`, a loop in the standard library:

```
serve(input, output, state, read, capture, process, write)
```

It reads a message, captures what handling it needs from outside the state,
handles it, and writes the replies, until the input ends or a stage stops it.
Each stage answers with `Next<T>`: `More(value)`, `Done()` or `Failed(why)`.
The caller opens the streams and closes them; `serve` hands both back with
the final state.

`process` is pure. For the language server it is a step from the state, the
captured files and a message to the next state and the replies. `capture` is
the only stage besides reading and writing that looks at the world: it reads
the program's files when a message needs an analysis, and the libraries the
first time. Each reply is flushed as it is written, since the client waits for
it before sending more.

An analysis holds up the loop while it runs, so a request to cancel cannot
take effect in the middle of one.

## The lifecycle

Requests before `initialize` are refused, and after `shutdown` only `exit` is
accepted. `exit` ends the session: with status 0 when `shutdown` came first,
1 when it did not. An input that closes or breaks without an `exit` ends it
with 1.
