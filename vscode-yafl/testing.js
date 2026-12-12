// The logic of running YAFL tests from an editor, apart from the editor: what
// is built when, and what a test binary says. extension.js connects it to VS
// Code's Test Explorer; test/testing.test.js runs it without VS Code.
//
// The language server knows when the program changed: `yafl/tests` answers
// `{edit, tests}`, and the edit number moves with every change (see
// docs/language-server.md). So a built test binary is kept with the number it
// was built at, and is stale exactly when the server's number differs. The
// compiler caches nothing and nothing is hashed.

"use strict";

const { spawn } = require("child_process");


// ── the binary ───────────────────────────────────────────────────────────────

// The test binary of a workspace: built when the program has changed since the
// last build, and kept otherwise. `save()` saves what the editor holds unsaved,
// since the compiler reads the disk; `ask()` is the server's `yafl/tests`
// answer; `build()` compiles the binary and answers `{ok, path, output}`.
class TestBinary {
    constructor({ save, ask, build }) {
        this.save = save;
        this.ask = ask;
        this.build = build;
        this.built = null;                // {edit, path}: the binary and what it was built from
        this.queue = Promise.resolve();   // one request at a time: one compile at a time
    }

    // Forget the binary: the server it was built against has gone, and its
    // edit numbers start again.
    reset() {
        this.built = null;
    }

    // The tests, and the binary that runs them: `{path, tests}`; or
    // `{failure, tests}` with the compiler's output when it does not build.
    ensure() {
        const turn = this.queue.then(() => this.current());
        this.queue = turn.catch(() => undefined);
        return turn;
    }

    async current() {
        await this.save();
        const answer = await this.ask();
        if (this.built && this.built.edit === answer.edit) {
            return { path: this.built.path, tests: answer.tests };
        }
        // The edit is read before the build. One that arrives while it runs
        // leaves a binary stamped older than the program, and the next request
        // builds again.
        this.built = null;
        const result = await this.build();
        if (!result.ok) {
            return { failure: result.output, tests: answer.tests };
        }
        this.built = { edit: answer.edit, path: result.path };
        return { path: result.path, tests: answer.tests };
    }
}


// ── the tree ─────────────────────────────────────────────────────────────────

// The tests as a tree of namespaces, from ids such as `Demo::Json::roundTrips`:
// `{id, label, test, children}` where `id` is the path so far, `test` the
// server's entry when a test ends there, and `children` in id order.
function treeOf(tests) {
    const root = { children: new Map() };
    for (const test of tests) {
        const labels = test.id.split("::");
        let node = root;
        labels.forEach((label, depth) => {
            if (!node.children.has(label)) {
                node.children.set(label, {
                    id: labels.slice(0, depth + 1).join("::"), label, test: null, children: new Map(),
                });
            }
            node = node.children.get(label);
        });
        node.test = test;
    }
    return finished(root).children;
}

function finished(node) {
    return { ...node, children: [...node.children.values()].map(finished) };
}


// ── running ──────────────────────────────────────────────────────────────────

// Lines of text from chunks of it, which end anywhere.
class LineSplitter {
    constructor(onLine) {
        this.onLine = onLine;
        this.rest = "";
    }

    write(chunk) {
        const lines = (this.rest + chunk).split("\n");
        this.rest = lines.pop();
        lines.filter((line) => line !== "").forEach(this.onLine);
    }

    end() {
        if (this.rest !== "") {
            this.onLine(this.rest);
        }
        this.rest = "";
    }
}

// What the binary writes with `--format json`, one event per line, as it
// happens. A line that is not an event is passed on as `{event: "text"}`.
function eventOf(line) {
    try {
        return JSON.parse(line);
    } catch (error) {
        return { event: "text", text: line };
    }
}

// Run the binary on the tests `ids` (all of them when empty), calling
// `onEvent` as each event arrives. `done` settles with the exit code and what
// the binary wrote to stderr: 0 or 1 for a run, 2 when the runner itself failed.
function runTests(path, ids, onEvent, spawnProcess = spawn) {
    const child = spawnProcess(path, [...ids, "--format", "json"]);
    const lines = new LineSplitter((line) => onEvent(eventOf(line)));
    let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => lines.write(chunk));
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    const done = new Promise((resolve) => {
        child.on("error", (error) => resolve({ code: -1, stderr: String(error) }));
        child.on("close", (code) => {
            lines.end();
            resolve({ code, stderr });
        });
    });
    return { done, kill: () => child.kill() };
}

// Build the test binary of the program in `folder` at `output`:
// `yaflc --test -o output folder`, with the compiler's own diagnostics as the
// output when it fails.
function buildTests(compiler, folder, output, extraArguments = [], spawnProcess = spawn) {
    return new Promise((resolve) => {
        const child = spawnProcess(compiler, ["--test", "-o", output, ...extraArguments, folder]);
        let text = "";
        child.stdout.setEncoding("utf8");
        child.stderr.setEncoding("utf8");
        child.stdout.on("data", (chunk) => { text += chunk; });
        child.stderr.on("data", (chunk) => { text += chunk; });
        child.on("error", (error) => resolve({ ok: false, output: `${compiler} could not be started: ${error.message}\n` }));
        child.on("close", (code) => resolve({ ok: code === 0, path: output, output: text }));
    });
}

module.exports = { TestBinary, treeOf, LineSplitter, eventOf, runTests, buildTests };
