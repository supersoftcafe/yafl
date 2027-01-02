# Reviewing a pull request

For a person or an agent. A review **reads and reports**: it does not edit the branch, commit or push. The rules the
code is judged by are in [AGENTS.md, Coding](AGENTS.md#coding); this page is how to judge it.

## Gather

```
gh pr view <N> --json title,body,headRefName,baseRefName,closingIssuesReferences
gh pr diff <N>                        # no PR yet: git diff origin/main...<branch>
gh pr checks <N>
gh issue view <M>                     # each issue the PR closes
```

Read the issue, the whole diff, and the code around every hunk that is not obvious on its own. A finding about code you
have not read is a guess.

## Judge, in this order

1. **Correctness.** Does it do what the issue asks, for every input it accepts? Look for mis-compilation, a case a
   `match` misses, an error built and then dropped, an assumption that holds only because of pass order.
2. **Needless change.** First compare the size of the diff with the size of the problem. Working code rewritten where an
   edit would have done is a **major** finding: say what the smaller change would be. A rewrite is fine when the issue
   asks for it, or when the PR says why an edit would not do and the reason holds up against the code. Then flag every
   hunk the issue does not need, and for each deleted line, find what it did and check that something still does it.
3. **Parity.** `bootstrap/` is a port of `compiler/`: both have the change, with the same mechanism, names and data
   structures, unless the PR says why not.
4. **Portable C.** C code works on the common 32-bit and 64-bit architectures, and assumes no byte order. Each value has
   the C type meant for its purpose: `size_t` for a size or an index into memory, `uintptr_t` for an address held as a
   number, `int64_t` only where the value needs 64 bits on every target.
5. **Clarity.** A reader can tell what each new function, type and file is for, and find their way: the entry point
   first, related code together, the same order in both compilers.
6. **Maintainability.** Duplicated logic, a workaround standing in for a fix, code that works by accident.
7. **The coding rules**, and a test that fails without the fix.
8. **Generated code.** A design that predictably produces poor C. The compiler's own speed only if the PR is about it.
9. **Code design.** Look for a clear way into understanding the code. Did you have to look at many files to understand
   one concept or was it possible from a few simple definitions? Don't count comments towards this. Big comments are
   counterproductive. Example is to use interfaces to demonstrate the shape of different ideas and concepts in the
   program separate from implementation.
10. **Functions on interfaces.** For each function that a PR adds to an interface, ask whether it is truly part of the
    contract. There are three answers, and the line between them is fine:
    - **Keep it** if it asks a general question about the thing, such as its type, its children or its C, even if only
      one place asks it today. Many implementations that each depend closely on their own class are a sign of this.
    - **Replace it with something more general** if the need is real but the function is made to fit its caller. Look
      for this before you suggest moving it. `childrenThatAlwaysRun`, which states a fact about a node, replaced a
      function that returned a copy cut down to suit its callers. `withName`, which goes with `declaredName`, replaced one
      that added the parser's prefix.
    - **Move it to its caller** if it does the work of a single lowering step and has no useful general form. On the
      interface it splits that step over many files. In the step, even a long `match` is better.

    Signs that a function does not belong as it is: parameters or results of a type that only one step uses, private
    helpers of a step made public, an answer that makes sense only to one caller, a default that is never right, and
    another step that has to work around what it returns.
11. **Private class members.** Look for functions of a class that only the class itself calls and that no interface
    declares. They are private, and their names start with `_`, as in `_place`.

**Prove it where practical:** back a suspected bug with a small program that fails, and quote what it did. Say which
findings you proved and which you only read. A red or missing CI run is a finding: name the job and why it failed.

If a decision looks odd but is sound, say so instead of flagging it.

## Report

Start with one or two sentences: what the PR does, and whether it is ready to merge. Then the findings, worst first:

- **critical**: wrong output, a crash, data loss, a parity break that changes behaviour.
- **major**: a broken coding rule, needless change, a maintainability problem, a missing test.
- **minor**: naming, comments, small tidy-ups.

Any critical or major finding still open means the PR is not ready to merge. Minor ones alone do not.

Each gives `path:line`, the problem in one sentence, why it matters, and the concrete fix. Report a repeated problem
once, with the count and how to find the rest. Put questions for the author in their own section at the end.

No findings is a valid result. Do not pad the report.
