// The YAFL language server is the compiler itself: `yaflc --lsp`, speaking the
// Language Server Protocol on stdin and stdout. This file starts it for `.yafl`
// documents, and runs `[test]` functions from VS Code's Test Explorer. What
// the server knows comes from the server; what a test run does is in testing.js.

const fs = require("fs");
const path = require("path");
const vscode = require("vscode");
const { LanguageClient, State } = require("vscode-languageclient/node");
const { TestBinary, treeOf, runTests, buildTests } = require("./testing");

let client;

function activate(context) {
    const settings = vscode.workspace.getConfiguration("yafl");
    const compiler = settings.get("server.path", "yaflc");
    client = new LanguageClient("yafl", "YAFL",
        { command: compiler, args: ["--lsp"] },
        {
            documentSelector: [{ scheme: "file", language: "yafl" }],
            // Files changed on disk reach the server, which counts them as
            // edits: the test binary is rebuilt after a checkout.
            synchronize: { fileEvents: vscode.workspace.createFileSystemWatcher("**/*.yafl") },
        });
    const started = client.start();
    context.subscriptions.push(testExplorer(context, compiler));
    return started;
}

function deactivate() {
    return client ? client.stop() : undefined;
}


// ── the Test Explorer ────────────────────────────────────────────────────────

function testExplorer(context, compiler) {
    const controller = vscode.tests.createTestController("yafl", "YAFL");
    const output = vscode.window.createOutputChannel("YAFL tests");
    const folder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
    const storage = context.storageUri?.fsPath;
    const subscriptions = [controller, output];

    const binary = new TestBinary({
        save: saveDocuments,
        ask: () => client.sendRequest("yafl/tests"),
        build: () => buildInStorage(compiler, folder, storage),
    });
    // A new server counts its edits from 0 again.
    client.onDidChangeState((change) => {
        if (change.newState === State.Running) {
            binary.reset();
            refresh();
        }
    });

    // The tests the server lists, as items. Each refresh replaces the tree: the
    // server's list is the whole truth, and its ranges move with every edit.
    async function refresh() {
        try {
            const answer = await client.sendRequest("yafl/tests");
            controller.items.replace(answer.tests.length === 0 ? [] : treeOf(answer.tests).map(item));
        } catch (error) {
            output.appendLine(`The test list could not be read: ${error.message ?? error}`);
        }
    }

    function item(node) {
        const created = controller.createTestItem(node.id, node.label, node.test ? vscode.Uri.parse(node.test.uri) : undefined);
        if (node.test) {
            const { start, end } = node.test.range;
            created.range = new vscode.Range(start.line, start.character, end.line, end.character);
            created.description = node.test.description;
        }
        created.children.replace(node.children.map(item));
        return created;
    }

    controller.refreshHandler = refresh;
    controller.resolveHandler = () => refresh();
    subscriptions.push(
        vscode.workspace.onDidSaveTextDocument((document) => document.languageId === "yafl" && refresh()),
        vscode.workspace.onDidChangeTextDocument(debounced((event) => event.document.languageId === "yafl" && refresh(), 750)));

    async function run(request, token) {
        const testRun = controller.createTestRun(request);
        const chosen = chosenTests(controller, request);
        chosen.forEach((test) => testRun.enqueued(test));
        try {
            await runChosen(testRun, chosen, request.include === undefined && !request.exclude?.length, token);
        } catch (error) {
            output.appendLine(String(error.stack ?? error));
            chosen.forEach((test) => testRun.errored(test, new vscode.TestMessage(String(error.message ?? error))));
        } finally {
            testRun.end();
        }
    }

    async function runChosen(testRun, chosen, everything, token) {
        const ready = await binary.ensure();
        if (ready.failure !== undefined) {
            testRun.appendOutput(crlf(ready.failure));
            chosen.forEach((test) => testRun.errored(test, new vscode.TestMessage(`The tests did not build:\n${ready.failure}`)));
            return;
        }
        const byId = new Map(chosen.map((test) => [test.id, test]));
        chosen.forEach((test) => testRun.started(test));
        const process = runTests(ready.path, everything ? [] : [...byId.keys()], (event) => report(testRun, byId, event));
        token.onCancellationRequested(process.kill);
        const result = await process.done;
        if (result.code === 2 || result.code < 0) {
            testRun.appendOutput(crlf(result.stderr));
            byId.forEach((test) => testRun.errored(test, new vscode.TestMessage(result.stderr || "The test runner failed.")));
        }
    }

    controller.createRunProfile("Run", vscode.TestRunProfileKind.Run, run, true);
    return vscode.Disposable.from(...subscriptions);
}

// What one event of the binary means for the run.
function report(testRun, byId, event) {
    if (event.event === "text") {
        testRun.appendOutput(crlf(event.text + "\n"));
        return;
    }
    if (event.event !== "test_end") {
        return;
    }
    const test = byId.get(event.id);
    if (test === undefined) {
        return;
    }
    if (event.stdout) {
        testRun.appendOutput(crlf(event.stdout), undefined, test);
    }
    if (event.stderr) {
        testRun.appendOutput(crlf(event.stderr), undefined, test);
    }
    if (event.status === "pass") {
        testRun.passed(test);
        return;
    }
    const detail = event.detail ? `: ${event.detail}` : "";
    const message = new vscode.TestMessage(`${event.message}${detail}`);
    if (test.uri && test.range) {
        message.location = new vscode.Location(test.uri, test.range);
    }
    testRun.failed(test, message);
}

// The tests a request names, groups expanded to their leaves; every test when
// it names none, less the ones it excludes.
function chosenTests(controller, request) {
    const excluded = new Set((request.exclude ?? []).map((test) => test.id));
    const roots = request.include ?? collect(controller.items);
    return roots.flatMap(leaves).filter((test) => !excluded.has(test.id));
}

function collect(items) {
    const found = [];
    items.forEach((test) => found.push(test));
    return found;
}

function leaves(test) {
    return test.children.size === 0 ? [test] : collect(test.children).flatMap(leaves);
}

// The compiler builds into this workspace's storage folder: the cache is one
// binary, replaced by each build.
function buildInStorage(compiler, folder, storage) {
    if (folder === undefined || storage === undefined) {
        return Promise.resolve({ ok: false, output: "Tests need a folder open: the folder is the program.\n" });
    }
    fs.mkdirSync(storage, { recursive: true });
    const extra = vscode.workspace.getConfiguration("yafl").get("test.buildArguments", []);
    return buildTests(compiler, folder, path.join(storage, "tests"), extra);
}

// The compiler reads the disk, and the server reads the documents: unsaved
// text would be tested as it was last saved.
async function saveDocuments() {
    if (!vscode.workspace.getConfiguration("yafl").get("test.saveBeforeRun", true)) {
        return;
    }
    const unsaved = vscode.workspace.textDocuments.filter((document) => document.languageId === "yafl" && document.isDirty);
    await Promise.all(unsaved.map((document) => document.save()));
}

function debounced(action, milliseconds) {
    let timer;
    return (...argumentsGiven) => {
        clearTimeout(timer);
        timer = setTimeout(() => action(...argumentsGiven), milliseconds);
    };
}

// The test output pane wants CRLF.
function crlf(text) {
    return text.replace(/\r?\n/g, "\r\n");
}

module.exports = { activate, deactivate };
