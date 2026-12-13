// Run with `npm test` (Node's own test runner; VS Code is not needed).

"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { PassThrough } = require("node:stream");

const { TestBinary, treeOf, LineSplitter, eventOf, runTests, buildTests } = require("../testing");

// A TestBinary whose server is at `state.edit`, recording what happened.
function fixture(state, { builds = [] } = {}) {
    const log = [];
    const binary = new TestBinary({
        save: async () => { log.push("save"); return state.unsaved; },
        ask: async () => { log.push(`ask ${state.edit}`); return { edit: state.edit, tests: [{ id: "A::t" }] }; },
        build: async () => {
            log.push(`build ${state.edit}`);
            const result = builds.shift() ?? { ok: true, path: `/bin/tests`, output: "" };
            if (state.during) { state.during(); }
            return result;
        },
    });
    return { binary, log };
}

test("the binary is built once while the program is unchanged", async () => {
    const state = { edit: 3 };
    const { binary, log } = fixture(state);
    const first = await binary.ensure();
    const second = await binary.ensure();
    assert.equal(first.path, "/bin/tests");
    assert.equal(second.path, "/bin/tests");
    assert.deepEqual(log.filter((line) => line.startsWith("build")), ["build 3"]);
});

test("unsaved text is saved before the server is asked", async () => {
    const { binary, log } = fixture({ edit: 1 });
    await binary.ensure();
    assert.deepEqual(log.slice(0, 2), ["save", "ask 1"]);
});

test("an edit builds again", async () => {
    const state = { edit: 1 };
    const { binary, log } = fixture(state);
    await binary.ensure();
    state.edit = 2;
    await binary.ensure();
    assert.deepEqual(log.filter((line) => line.startsWith("build")), ["build 1", "build 2"]);
});

test("a build that fails is reported, and is not kept", async () => {
    const state = { edit: 1 };
    const { binary, log } = fixture(state, { builds: [{ ok: false, output: "main.yafl[1:1] - bad\n" }] });
    const failed = await binary.ensure();
    assert.equal(failed.failure, "main.yafl[1:1] - bad\n");
    assert.equal(failed.path, undefined);
    assert.equal(failed.tests.length, 1);
    const retried = await binary.ensure();
    assert.equal(retried.path, "/bin/tests");
    assert.deepEqual(log.filter((line) => line.startsWith("build")), ["build 1", "build 1"]);
});

test("requests made together build once, one at a time", async () => {
    const state = { edit: 1 };
    const { binary, log } = fixture(state);
    const results = await Promise.all([binary.ensure(), binary.ensure(), binary.ensure()]);
    assert.deepEqual(results.map((result) => result.path), ["/bin/tests", "/bin/tests", "/bin/tests"]);
    assert.equal(log.filter((line) => line.startsWith("build")).length, 1);
});

test("an edit during a build leaves the binary stale", async () => {
    const state = { edit: 1 };
    const { binary, log } = fixture(state);
    state.during = () => { state.edit = 2; delete state.during; };
    await binary.ensure();
    await binary.ensure();
    assert.deepEqual(log.filter((line) => line.startsWith("build")), ["build 1", "build 2"]);
});

test("a restarted server's numbers are not the old ones", async () => {
    const state = { edit: 1 };
    const { binary, log } = fixture(state);
    await binary.ensure();
    binary.reset();
    await binary.ensure();
    assert.equal(log.filter((line) => line.startsWith("build")).length, 2);
});

test("text that cannot be saved is not built, and the server is not asked", async () => {
    const state = { edit: 1, unsaved: "main.yafl could not be saved" };
    const { binary, log } = fixture(state);
    const refused = await binary.ensure();
    assert.equal(refused.failure, "main.yafl could not be saved");
    assert.deepEqual(log, ["save"]);
    state.unsaved = undefined;
    assert.equal((await binary.ensure()).path, "/bin/tests");
});

test("tests form a tree of namespaces", () => {
    const tree = treeOf([{ id: "A::B::one" }, { id: "A::B::two" }, { id: "A::three" }, { id: "Top" }]);
    assert.deepEqual(tree.map((node) => node.id), ["@A", "Top"]);
    const [first, top] = tree;
    assert.deepEqual(first.children.map((node) => node.id), ["@A::B", "A::three"]);
    assert.deepEqual(first.children[0].children.map((node) => [node.id, node.label]),
        [["A::B::one", "one"], ["A::B::two", "two"]]);
    assert.equal(first.test, null);
    assert.equal(top.test.id, "Top");
    assert.deepEqual(top.children, []);
});

test("a test and a namespace of the same name are both there", () => {
    const [group] = treeOf([{ id: "A::b" }, { id: "A::b::c" }]);
    assert.deepEqual(group.children.map((node) => [node.id, node.label, node.children.length]),
        [["A::b", "b", 0], ["@A::b", "b", 1]]);
    assert.equal(group.children[0].test.id, "A::b");
    assert.equal(group.children[1].test, null);
});

test("lines are whole whatever the chunks", () => {
    const got = [];
    const lines = new LineSplitter((line) => got.push(line));
    lines.write('{"a":1}\n{"b"');
    lines.write(":2}\n\n{");
    lines.write('"c":3}');
    lines.end();
    assert.deepEqual(got, ['{"a":1}', '{"b":2}', '{"c":3}']);
});

test("a line that is not an event is text", () => {
    assert.deepEqual(eventOf('{"event":"run_end","passed":1,"failed":0}'), { event: "run_end", passed: 1, failed: 0 });
    assert.deepEqual(eventOf("segmentation fault"), { event: "text", text: "segmentation fault" });
});

// A process that writes `output`, then closes with `code`.
function fakeProcess(output, code, errorOutput = "") {
    return (command, args) => {
        const child = new EventEmitter();
        child.command = command;
        child.args = args;
        child.stdout = new PassThrough();
        child.stderr = new PassThrough();
        child.kill = () => {};
        setImmediate(() => {
            child.stdout.write(output);
            child.stderr.write(errorOutput);
            child.stdout.end();
            child.stderr.end();
            setImmediate(() => child.emit("close", code));
        });
        return child;
    };
}

test("a run reports each event as it arrives, with the ids it was given", async () => {
    let seen;
    const spawnProcess = (command, args) => { seen = [command, args]; return fakeProcess(
        '{"event":"run_start","count":1}\n{"event":"test_end","id":"A::t","status":"pass"}\n', 0)(command, args); };
    const events = [];
    const run = runTests("/bin/tests", ["A::t"], (event) => events.push(event), spawnProcess);
    const result = await run.done;
    assert.deepEqual(seen, ["/bin/tests", ["A::t", "--format", "json"]]);
    assert.deepEqual(events.map((event) => event.event), ["run_start", "test_end"]);
    assert.equal(result.code, 0);
});

test("a run that the runner itself refuses keeps its stderr", async () => {
    const run = runTests("/bin/tests", ["Nope"], () => {}, fakeProcess("", 2, "no such test\n"));
    assert.deepEqual(await run.done, { code: 2, stderr: "no such test\n" });
});

test("a build is the compiler's --test with the output path and the folder", async () => {
    let seen;
    const spawnProcess = (command, args) => { seen = [command, args]; return fakeProcess("diagnostic\n", 1)(command, args); };
    const result = await buildTests("yaflc", "/work", "/store/tests", ["-O", "0"], spawnProcess);
    assert.deepEqual(seen, ["yaflc", ["--test", "-o", "/store/tests", "-O", "0", "/work"]]);
    assert.deepEqual(result, { ok: false, path: "/store/tests", output: "diagnostic\n" });
});
