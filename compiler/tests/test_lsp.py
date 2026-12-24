"""`yaflc --lsp`, the language server (#26), driven the way an editor drives it:
framed JSON-RPC messages on stdin, replies read back from stdout.

The server exists only in the port, so these tests always run the port
binary, whichever compiler the suite is testing.
"""
from __future__ import annotations

import json
import subprocess

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import run_compiler, shared_bootstrap_binary


def _frame(message: dict, extra_headers: bytes = b"") -> bytes:
    body = json.dumps(message, ensure_ascii=False).encode()
    return b"Content-Length: %d\r\n" % len(body) + extra_headers + b"\r\n" + body


def _request(id_, method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


def _notification(method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "method": method, "params": params or {}}


def _replies(out: bytes) -> list[dict]:
    replies = []
    while out:
        head, _, rest = out.partition(b"\r\n\r\n")
        length = int(head.split(b":")[1])
        replies.append(json.loads(rest[:length]))
        out = rest[length:]
    return replies


def _ask(p: subprocess.Popen, message: dict) -> dict:
    """Send one request to a running server and read its reply."""
    p.stdin.write(_frame(message))
    p.stdin.flush()
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        head += p.stdout.read(1)
    return json.loads(p.stdout.read(int(head.split(b":")[1])))


def _serve(stream: bytes, timeout: int = 60, env: dict | None = None) -> subprocess.CompletedProcess:
    """One session of the server on `stream`, run to its end."""
    return subprocess.run([shared_bootstrap_binary(), "--lsp"], input=stream,
                          capture_output=True, timeout=timeout, env=env)


class _Workspace(TestCase):
    """A workspace folder of its own for each test, and a session over it:
    initialised on the folder, `messages`, then shut down."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name).resolve() / "work"
        self.root.mkdir()

    def tearDown(self):
        self._dir.cleanup()

    def _write(self, unit: str, text: str) -> None:
        path = self.root / unit
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def _uri(self, unit: str) -> str:
        return (self.root / unit).as_uri()

    def _open(self, unit: str, text: str, version: int = 1) -> dict:
        return _notification("textDocument/didOpen", {"textDocument": {
            "uri": self._uri(unit), "languageId": "yafl", "version": version, "text": text}})

    def _replies(self, *messages: dict, env: dict | None = None, capabilities: dict | None = None) -> list[dict]:
        stream = [_request(1, "initialize", {"rootUri": self.root.as_uri(), "capabilities": capabilities or {}}),
                  _notification("initialized"), *messages,
                  _request(99, "shutdown"), _notification("exit")]
        p = _serve(b"".join(_frame(m) for m in stream), timeout=300, env=env)
        self.assertEqual(0, p.returncode, p.stderr)
        return _replies(p.stdout)


_INITIALIZE = _request(1, "initialize", {"processId": None, "rootUri": None, "capabilities": {}})


class TestLifecycle(TestCase):

    def _session(self, *messages: dict) -> tuple[int, list[dict]]:
        p = _serve(b"".join(_frame(m) for m in messages))
        return p.returncode, _replies(p.stdout)

    def test_a_session_ends_cleanly(self):
        code, replies = self._session(_INITIALIZE, _notification("initialized"),
                                      _request(2, "shutdown"), _notification("exit"))
        self.assertEqual(0, code)
        self.assertEqual([1, 2], [r["id"] for r in replies])
        self.assertEqual("utf-16", replies[0]["result"]["capabilities"]["positionEncoding"])
        # The server names itself and its version (#228): the version yaflc --version prints.
        server_info = replies[0]["result"]["serverInfo"]
        self.assertEqual("yaflc", server_info["name"])
        self.assertRegex(server_info["version"], r"^\d+\.\d+\.\d+\+[0-9a-z]+(\.modified)?$")
        self.assertIsNone(replies[1]["result"])

    def test_requests_before_initialize_are_refused(self):
        code, replies = self._session(_request(7, "textDocument/hover"), _INITIALIZE,
                                      _request(2, "shutdown"), _notification("exit"))
        self.assertEqual(0, code)
        self.assertEqual(-32002, replies[0]["error"]["code"])
        self.assertEqual(7, replies[0]["id"])

    def test_after_shutdown_only_exit_is_accepted(self):
        code, replies = self._session(_INITIALIZE, _request(2, "shutdown"),
                                      _request(3, "textDocument/hover"), _notification("exit"))
        self.assertEqual(0, code)
        self.assertEqual(-32600, replies[2]["error"]["code"])

    def test_exit_without_shutdown_fails(self):
        code, _ = self._session(_INITIALIZE, _notification("exit"))
        self.assertEqual(1, code)

    def test_a_closed_stream_ends_the_session(self):
        code, replies = self._session(_INITIALIZE)
        self.assertEqual(1, code)
        self.assertEqual([1], [r["id"] for r in replies])

    def test_a_reply_arrives_while_the_input_stays_open(self):
        # An editor waits for each reply before it sends more.
        import select
        p = subprocess.Popen([shared_bootstrap_binary(), "--lsp"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with p:
            try:
                p.stdin.write(_frame(_INITIALIZE))
                p.stdin.flush()
                ready, _, _ = select.select([p.stdout], [], [], 30)
                self.assertTrue(ready, "no reply while the input is open")
            finally:
                p.kill()

    def test_unknown_methods(self):
        # A request gets an error; a notification is ignored.
        code, replies = self._session(_INITIALIZE, _notification("$/unknown"),
                                      _request("a", "nonsense"), _request(2, "shutdown"),
                                      _notification("exit"))
        self.assertEqual(0, code)
        self.assertEqual(["a", 2], [r["id"] for r in replies[1:]])
        self.assertEqual(-32601, replies[1]["error"]["code"])


class TestFraming(TestCase):

    def _serve(self, stream: bytes) -> tuple[int, list[dict]]:
        p = _serve(stream)
        return p.returncode, _replies(p.stdout)

    def test_content_length_counts_bytes(self):
        # Two- and four-byte characters, and a control character the JSON
        # must escape, in both directions.
        method = "café \U0001F600 \u0001"
        code, replies = self._serve(_frame(_INITIALIZE) + _frame(_request(2, method))
                                    + _frame(_request(3, "shutdown")) + _frame(_notification("exit")))
        self.assertEqual(0, code)
        self.assertEqual("unknown method: " + method, replies[1]["error"]["message"])

    def test_other_headers_are_ignored(self):
        code, replies = self._serve(
            _frame(_INITIALIZE, b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n")
            + _frame(_request(2, "shutdown")) + _frame(_notification("exit")))
        self.assertEqual(0, code)
        self.assertEqual([1, 2], [r["id"] for r in replies])

    def test_a_header_name_is_not_case_sensitive(self):
        body = json.dumps(_request(2, "shutdown")).encode()
        code, replies = self._serve(_frame(_INITIALIZE)
                                    + b"content-length: %d\r\n\r\n" % len(body) + body
                                    + _frame(_notification("exit")))
        self.assertEqual(0, code)
        self.assertEqual([1, 2], [r["id"] for r in replies])

    def test_a_body_that_is_not_json_gets_a_parse_error(self):
        body = b"{not json"
        code, replies = self._serve(_frame(_INITIALIZE)
                                    + b"Content-Length: %d\r\n\r\n" % len(body) + body
                                    + _frame(_request(2, "shutdown")) + _frame(_notification("exit")))
        self.assertEqual(0, code)
        self.assertEqual(-32700, replies[1]["error"]["code"])
        self.assertIsNone(replies[1]["id"])

    def test_a_stream_that_breaks_inside_a_message_fails(self):
        whole = _frame(_request(2, "shutdown"))
        code, replies = self._serve(_frame(_INITIALIZE) + whole[:-3])
        self.assertEqual(1, code)
        self.assertEqual([1], [r["id"] for r in replies])


class TestDiagnostics(_Workspace):
    """Pull diagnostics over a workspace folder: files on disk, documents the
    editor has open, and the libraries beneath them."""

    def _session(self, *messages: dict, env: dict | None = None) -> dict:
        """Each diagnostic reply's items, by request id."""
        return {r["id"]: r["result"]["items"] for r in self._replies(*messages, env=env)
                if isinstance(r.get("result"), dict) and "items" in r["result"]}

    def _pull(self, id_, unit: str) -> dict:
        return _request(id_, "textDocument/diagnostic", {"textDocument": {"uri": self._uri(unit)}})

    def _change(self, unit: str, text: str, version: int) -> dict:
        return _notification("textDocument/didChange", {
            "textDocument": {"uri": self._uri(unit), "version": version},
            "contentChanges": [{"text": text}]})

    _CLEAN = "namespace Main\nimport System\nfun main(): Int\n  ret 0\n"

    @staticmethod
    def _summary(items: list[dict]) -> list[tuple]:
        return [(i["range"]["start"]["line"], i["range"]["start"]["character"],
                 i["severity"], i["message"]) for i in items]

    def test_a_file_on_disk_is_analysed(self):
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n  ret nosuch\n")
        items = self._session(self._pull(2, "main.yafl"))[2]
        self.assertIn((3, 6, 1, "Failed to resolve nosuch"), self._summary(items))

    def test_an_open_document_replaces_the_disk(self):
        self._write("main.yafl", self._CLEAN)
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("main.yafl", "namespace Main\nimport System\nfun main(): Int\n  ret nosuch\n"),
                              self._pull(3, "main.yafl"),
                              _notification("textDocument/didClose", {"textDocument": {"uri": self._uri("main.yafl")}}),
                              self._pull(4, "main.yafl"))
        self.assertEqual([], items[2])
        self.assertIn("Failed to resolve nosuch", [m for *_, m in self._summary(items[3])])
        self.assertEqual([], items[4])

    def test_columns_are_utf16_units(self):
        # `nosuch` is the 21st character of its line. The compiler counts the
        # emoji before it as one column; the client counts it as two units.
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n"
                                 "  ret length(\"\U0001F600\") + nosuch\n")
        items = self._session(self._pull(2, "main.yafl"))[2]
        self.assertIn((3, 21, 1, "Failed to resolve nosuch"), self._summary(items))

    def test_warnings_are_warnings(self):
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n  let unused = 1\n  ret 0\n")
        items = self._session(self._pull(2, "main.yafl"))[2]
        self.assertEqual([(3, 6, 2, "'unused' is never used")], self._summary(items))

    def test_a_document_that_does_not_parse_gets_its_parse_errors(self):
        self._write("main.yafl", self._CLEAN)
        items = self._session(self._change("main.yafl", "", 1),
                              self._open("main.yafl", self._CLEAN),
                              self._change("main.yafl", "namespace Main\nfun main(: Int\n", 2),
                              self._pull(2, "main.yafl"))[2]
        self.assertEqual(1, len(items))
        self.assertEqual(1, items[0]["severity"])
        self.assertEqual(1, items[0]["range"]["start"]["line"])

    @staticmethod
    def _covered(items: list[dict], text: str) -> list[tuple]:
        """(message, the text each diagnostic's range covers) for single-line ranges."""
        lines = text.split("\n")
        out = []
        for i in items:
            start, end = i["range"]["start"], i["range"]["end"]
            if start["line"] == end["line"]:
                out.append((i["message"], lines[start["line"]][start["character"]:end["character"]]))
        return out

    def test_a_diagnostic_covers_the_token_it_points_at(self):
        text = "namespace Main\nimport System\nfun main(): Int\n  ret nosuch\n"
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"))[2]
        self.assertIn(("Failed to resolve nosuch", "nosuch"), self._covered(items, text))

    def test_a_qualified_name_is_covered_whole(self):
        text = "namespace Main\nimport System\nfun main(): Int\n  ret System::nosuch(1)\n"
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"))[2]
        self.assertTrue([c for m, c in self._covered(items, text) if c == "System::nosuch"], items)

    def test_a_warning_covers_the_name(self):
        text = "namespace Main\nimport System\nfun main(): Int\n  let unused = 1\n  ret 0\n"
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"))[2]
        self.assertEqual([("'unused' is never used", "unused")], self._covered(items, text))

    def test_a_range_ends_in_utf16_units(self):
        # The emoji is two units to the client: `nosuch` starts at unit 21 and
        # its six characters end at 27.
        text = "namespace Main\nimport System\nfun main(): Int\n  ret length(\"\U0001F600\") + nosuch\n"
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"))[2]
        ranges = [(i["range"]["start"]["character"], i["range"]["end"]["character"])
                  for i in items if i["message"] == "Failed to resolve nosuch"]
        self.assertEqual([(21, 27)], ranges)

    def test_a_parse_error_covers_the_token_it_stopped_at(self):
        text = "namespace Main\nfun main(: Int\n"
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"))[2]
        self.assertEqual(1, len(items))
        start, end = items[0]["range"]["start"], items[0]["range"]["end"]
        self.assertEqual(start["line"], end["line"])
        self.assertGreater(end["character"], start["character"], items)

    def test_a_name_the_compiler_made_up_is_a_point(self):
        # `$"..."` calls `show`; an error in the call is at the string, which is
        # real, but the made-up name itself has no length. An unresolved `show`
        # reports the slot, whose range is the braces.
        text = ("namespace Main\nimport System\nclass V(x: Int)\n"
                "fun main(): Int\n  let v = V(1)\n  ret length($\"a{v}b\")\n")
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"))[2]
        covered = [c for m, c in self._covered(items, text)]
        self.assertIn("{v}", covered, items)

    # ── the units edited since the last whole analysis (#235) ──

    _CALLS_HELPER = "namespace Main\nimport System\nfun main(): Int\n  ret helper()\n"
    _HELPER = "namespace Main\nimport System\nfun helper(): Int\n  ret 0\n"
    _NO_HELPER = "namespace Main\nimport System\nfun other(): Int\n  ret 0\n"

    def test_an_edit_reaches_another_file_at_the_next_whole_analysis(self):
        # Only the edited file is analysed again: main.yafl keeps what the
        # first analysis, of the whole program, found in it, until the client
        # asks for another.
        self._write("main.yafl", self._CALLS_HELPER)
        self._write("lib/helper.yafl", self._HELPER)
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("lib/helper.yafl", self._NO_HELPER),
                              self._pull(3, "main.yafl"),
                              self._pull(4, "lib/helper.yafl"),
                              _request(5, "yafl/analyse"),
                              self._pull(6, "main.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([], items[3])
        self.assertEqual([], items[4])
        self.assertIn("Failed to resolve helper", " ".join(message for *_, message in self._summary(items[6])))

    def test_an_edited_file_is_analysed_on_the_others(self):
        self._write("main.yafl", self._CALLS_HELPER)
        self._write("lib/helper.yafl", self._HELPER)
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("main.yafl", "namespace Main\nimport System\nfun main(): Int\n"
                                                      "  ret helper() + nosuch\n"),
                              self._pull(3, "main.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([(3, 17, 1, "Failed to resolve nosuch")], self._summary(items[3]))

    def test_an_edited_file_put_back_is_one_of_the_others_again(self):
        # Two files edited at once are analysed together, and nothing of either
        # as the whole analysis found it is seen. With one of them put back,
        # the other is analysed on it as the whole analysis found it.
        self._write("main.yafl", self._CALLS_HELPER)
        self._write("lib/helper.yafl", self._HELPER)
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("lib/helper.yafl", self._NO_HELPER),
                              self._open("main.yafl", self._CALLS_HELPER + "fun more(): Int\n  ret helper()\n"),
                              self._pull(3, "main.yafl"),
                              self._change("lib/helper.yafl", self._HELPER, 2),
                              self._pull(4, "main.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual({3, 5}, {line for line, _, _, message in self._summary(items[3]) if "helper" in message})
        self.assertEqual([], items[4])

    def test_overloads_in_the_other_files_are_seen(self):
        # One namespace across the edited file and the rest: the overloads of
        # both are candidates, and the right one is chosen for each call.
        self._write("main.yafl", self._CLEAN)
        self._write("lib/twice.yafl", "namespace Main\nimport System\n"
                                      "fun twice(value: Int): Int\n  ret value * 2\n"
                                      "fun twice(value: String): String\n  ret value + value\n")
        edited = ("namespace Main\nimport System\n"
                  "fun twice(value: Bool): Bool\n  ret value\n"
                  "fun main(): Int\n  ret twice(1) + length(twice(\"a\")) + (twice(true) ? 1 : 0)\n")
        items = self._session(self._pull(2, "main.yafl"), self._open("main.yafl", edited),
                              self._pull(3, "main.yafl"))
        self.assertEqual([], items[3])

    def test_a_declaration_gone_from_an_edited_file_breaks_nothing_else(self):
        # The other file's statements still name what was taken away; they are
        # not analysed again, and nothing fails until the next whole analysis
        # reports them.
        self._write("main.yafl", "namespace Main\nimport System\n"
                                 "class [final] Box(count: Int) : Sized\n  fun size(): Int\n    ret count\n"
                                 "fun main(): Int\n  ret Box(1).size() + helper()\n")
        self._write("lib/shapes.yafl", "namespace Main\nimport System\n"
                                       "interface Sized\n  fun size(): Int\n"
                                       "fun helper(): Int\n  ret 0\n")
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("lib/shapes.yafl", "namespace Main\nimport System\n"),
                              self._pull(3, "lib/shapes.yafl"),
                              self._pull(4, "main.yafl"),
                              _request(5, "yafl/analyse"),
                              self._pull(6, "main.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([], items[3])
        self.assertEqual([], items[4])
        messages = " ".join(message for *_, message in self._summary(items[6]))
        self.assertIn("Sized", messages)
        self.assertIn("helper", messages)

    def test_declarations_moved_in_an_edited_file_keep_their_names(self):
        # A declaration's unique name is where it is written. The other file
        # names the class, the interface and the enum as the whole analysis
        # found them, before the edit moved each of them down a line.
        shapes = ("namespace Main\nimport System\n"
                  "class [final] Point(x: Int)\n"
                  "interface Sized\n  fun size(): Int\n"
                  "enum Colour\n  enum Red()\n  enum Shade(level: Int)\n"
                  "fun measure(item: Sized): Int\n  ret item.size()\n")
        self._write("main.yafl", "namespace Main\nimport System\n"
                                 "fun origin(): Point\n  ret Point(0)\n"
                                 "fun dark(): Colour\n  ret Shade(9)\n"
                                 "class [final] Box(count: Int) : Sized\n  fun size(): Int\n    ret count\n"
                                 "fun main(): Int\n  ret origin().x + measure(Box(1))\n")
        self._write("lib/shapes.yafl", shapes)
        moved = shapes.replace("import System\n", "import System\n\n") + (
            "fun again(): Int\n  ret origin().x + measure(Box(2)) + match(dark())\n"
            "    (shade: Shade) => shade.level\n    () => 0\n")
        items = self._session(self._pull(2, "lib/shapes.yafl"),
                              self._open("lib/shapes.yafl", moved),
                              self._pull(3, "lib/shapes.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([], items[3])

    # Both between an interface in the edited file and a use of it there.
    _BETA_AND_GAMMA = ("namespace Main\nimport System\n"
                       "interface Beta<T> : Alpha<T>\n  fun beta(value: T): Int\n"
                       "interface Gamma<T> : Beta<T>\n  fun gamma(value: T): Int\n"
                       "fun main(): Int\n  ret 0\n")

    def test_the_members_of_an_interface_in_an_edited_file_are_inherited_through_the_others(self):
        alpha = "namespace Main\nimport System\ninterface Alpha<T>\n  fun alpha(value: T): Int\n"
        use = "fun use<T>(value: T): Int where Gamma<T>\n  ret alpha(value) + beta(value) + gamma(value)\n"
        self._write("lib/inheriting.yafl", self._BETA_AND_GAMMA)
        self._write("alpha.yafl", alpha + use)
        items = self._session(self._pull(2, "alpha.yafl"),
                              self._open("alpha.yafl", alpha + "\n" + use),
                              self._pull(3, "alpha.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([], items[3])

    def test_an_interface_gone_from_an_edited_file_takes_only_its_members(self):
        # Every other name in a function whose `where` inherits from it still
        # resolves, as the others' declarations do.
        alpha = "interface Alpha<T>\n  fun alpha(value: T): Int\n"
        rest = "fun use<T>(value: T): Int where Gamma<T>\n  ret beta(value) + gamma(value) + 1\n"
        header = "namespace Main\nimport System\n"
        self._write("lib/inheriting.yafl", self._BETA_AND_GAMMA)
        self._write("alpha.yafl", header + alpha + rest)
        items = self._session(self._pull(2, "alpha.yafl"),
                              self._open("alpha.yafl", header + rest),
                              self._pull(3, "alpha.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([], items[3])

    def test_a_new_file_is_analysed(self):
        self._write("main.yafl", self._CLEAN)
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("extra.yafl", "namespace Main\nimport System\nfun extra(): Int\n  ret nosuch\n"),
                              self._pull(3, "extra.yafl"))
        self.assertIn((3, 6, 1, "Failed to resolve nosuch"), self._summary(items[3]))

    def test_regular_expressions_in_an_edited_file(self):
        # The edited file's patterns are globals of its own, apart from the
        # other files' (which share one of them), and an invalid one is found.
        self._write("main.yafl", self._CLEAN)
        self._write("lib/patterns.yafl", "namespace Main\nimport System\n"
                                         "fun digits(text: String): Bool\n  ret matches(re\"[0-9]+\", text)\n")
        edited = ("namespace Main\nimport System\n"
                  "fun letters(text: String): Bool\n  ret matches(re\"[a-z]+\", text) || matches(re\"[0-9]+\", text)\n"
                  "fun main(): Int\n  ret letters(\"a\") && digits(\"1\") ? 0 : 1\n")
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("main.yafl", edited),
                              self._pull(3, "main.yafl"),
                              self._change("main.yafl", edited.replace("[a-z]+", "[a-z"), 2),
                              self._pull(4, "main.yafl"))
        self.assertEqual([], items[3])
        self.assertIn("invalid regex", " ".join(message for *_, message in self._summary(items[4])))

    # ── files with parse errors (#243) ──

    _USES = "namespace Main\nimport System\nimport System::Containers\n"

    # What is typed, in a program with nothing wrong in it: the program, a line
    # of it, and that line half typed. The rest of the program needs the line.
    _HALF_TYPED = {
        "a returned value": (
            "fun twice(n: Int): Int\n  ret n * 2\n"
            "fun main(): Int\n  ret twice(1)\n",
            "  ret n * 2\n", "  ret n * (\n"),
        "a local's value": (
            "fun main(): Int\n  let n = 1\n  let more = n + 1\n  ret more * n\n",
            "  let more = n + 1\n", "  let more = n.\n"),
        "the one use of a local": (
            "fun main(): Int\n  let n = 1\n  ret length(\"ab\") + n\n",
            "  ret length(\"ab\") + n\n", "  ret length(\"ab\" + n\n"),
        "a destructured value": (
            "fun pair(): (:Int, :Int)\n  ret (1, 2)\n"
            "fun main(): Int\n  let (a, b) = pair()\n  ret a + b\n",
            "  let (a, b) = pair()\n", "  let (a, b) = pair(\n"),
        "a condition": (
            "fun main(): Int\n  let n = 1\n  if n > 0\n    ret n\n  else\n    ret 0\n  ret 2\n",
            "  if n > 0\n", "  if n > (\n"),
        "a function's parameters": (
            "fun helper(n: Int): Int\n  ret n\n"
            "fun main(): Int\n  ret helper(1)\n",
            "fun helper(n: Int): Int\n", "fun helper(n: Int, : Int\n"),
        "a function's result": (
            "fun helper(n: Int): Int\n  ret n\n"
            "fun main(): Int\n  ret helper(1) + 1\n",
            "fun helper(n: Int): Int\n", "fun helper(n: Int): System::\n"),
        "a function's result, over a line that can be read as one": (
            "fun sizeOf(text: String|None): Int => match(text)\n  (some: String) => length(some)\n  () => 0\n"
            "fun main(): Int\n  ret sizeOf(\"ab\") + 1\n",
            "fun sizeOf(text: String|None): Int => match(text)\n", "fun sizeOf(text: String|None):\n"),
        "a function's value, on the line of its header": (
            "fun twice(n: Int): Int => n * 2\n"
            "fun main(): Int\n  ret twice(1) + 1\n",
            "fun twice(n: Int): Int => n * 2\n", "fun twice(n: Int): Int => n * (\n"),
        "a constant's value": (
            "let limit: Int = 5\n"
            "fun main(): Int\n  ret limit + 1\n",
            "let limit: Int = 5\n", "let limit: Int = 5 +\n"),
        "a constant's value, moved to a line of its own": (
            "enum Colour\n  enum Red()\n  enum Blue()\n"
            "let first: Colour = Red()\n"
            "fun main(): Int\n  ret match(first)\n    (:Red) => 1\n    () => 0\n",
            "let first: Colour = Red()\n", "let first: Colour =\nRed()\n"),
        "a function's value, moved to a line of its own": (
            "fun sizeOf(text: String|None): Int => match(text)\n  (some: String) => length(some)\n  () => 0\n"
            "fun main(): Int\n  ret sizeOf(\"ab\") + 1\n",
            "fun sizeOf(text: String|None): Int => match(text)\n",
            "fun sizeOf(text: String|None): Int =>\nmatch(text)\n"),
        "a constant's attributes": (
            "let [const] limit: Int = 5\n"
            "fun within(n: Int, most: Int = limit): Bool\n  ret n <= most\n"
            "fun main(): Int\n  ret within(1) ? 1 : 0\n",
            "let [const] limit: Int = 5\n", "let [const limit: Int = 5\n"),
        "a constant's value, where only a constant will do": (
            "let [const] limit: Int = 5\n"
            "fun within(n: Int, most: Int = limit): Bool\n  ret n <= most\n"
            "fun main(): Int\n  ret within(1) ? 1 : 0\n",
            "let [const] limit: Int = 5\n", "let [const] limit: Int = 5 +\n"),
        "a constant's type": (
            "let limit: Int = 5\n"
            "fun main(): Int\n  ret limit + 1\n",
            "let limit: Int = 5\n", "let limit: System:: = 5\n"),
        "a body that gives the function its type": (
            "fun half(n: Int) => (n, n / 2)\n"
            "fun main(): Int\n  let (n, m) = half(4)\n  ret n + m\n",
            "fun half(n: Int) => (n, n / 2)\n", "fun half(n: Int) => (n, n /\n"),
        "a function's attributes": (
            "fun [inline] helper(n: Int): Int\n  ret n\n"
            "fun main(): Int\n  ret helper(1)\n",
            "fun [inline] helper(n: Int): Int\n", "fun [inline helper(n: Int): Int\n"),
        "a class's keyword": (
            "class [final] Point(x: Int)\n"
            "fun main(): Int\n  ret Point(1).x\n",
            "class [final] Point(x: Int)\n", "clas [final] Point(x: Int)\n"),
        "a class's parent": (
            "interface Sized\n  fun area(): Int\n"
            "class Square(side: Int): Sized\n  fun area(): Int\n    ret side * side\n"
            "fun total(shape: Sized): Int\n  ret shape.area()\n"
            "fun main(): Int\n  ret total(Square(2)) + Square(3).area()\n",
            "class Square(side: Int): Sized\n", "class Square(side: Int): System::\n"),
        "a class's fields, reached through a function": (
            "class [final] Point(x: Int, y: Int)\n"
            "fun origin(): Point\n  ret Point(0, 0)\n"
            "fun main(): Int\n  ret origin().x\n",
            "class [final] Point(x: Int, y: Int)\n", "class [final] Point(x: Int, y:\n"),
        "a method": (
            "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n  fun half(): Int\n    ret x / 2\n"
            "fun main(): Int\n  ret Point(1).twice() + Point(4).half()\n",
            "  fun twice(): Int\n", "  fun twice(: Int\n"),
        "a method's keyword": (
            "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n"
            "fun main(): Int\n  ret Point(1).twice()\n",
            "  fun twice(): Int\n", "  fu twice(): Int\n"),
        "names that a tuple gives the program": (
            "fun limits(): (:Int, :Int)\n  ret (1, 2)\n"
            "let (low, high) = limits()\n"
            "fun main(): Int\n  ret low + high\n",
            "let (low, high) = limits()\n", "let (low, high) = limits(\n"),
        "the type of what gives the program names": (
            "let (low, high): (:Int, :Int) = (1, 2)\n"
            "fun main(): Int\n  ret low + high\n",
            "let (low, high): (:Int, :Int) = (1, 2)\n", "let (low, high): List<Int\n"),
        "the types in a tuple": (
            "fun pair(): (:Int, :Int)\n  ret (1, 2)\n"
            "fun main(): Int\n  let (a, b) = pair()\n  ret a + b\n",
            "fun pair(): (:Int, :Int)\n", "fun pair(): (Int, Int)\n"),
        "a variant": (
            "enum Shape\n  enum Circle(radius: Int)\n  enum Square(side: Int)\n"
            "fun size(shape: Shape): Int\n  ret match(shape)\n"
            "    (circle: Circle) => circle.radius\n    (square: Square) => square.side\n"
            "fun main(): Int\n  ret size(Square(1)) + size(Circle(2))\n",
            "  enum Square(side: Int)\n", "  enum Square(side:\n"),
        "a line among the variants": (
            "enum Shape\n  enum Circle(radius: Int)\n  enum Square(side: Int)\n"
            "fun main(): Int\n  ret match(Square(1))\n    (square: Square) => square.side\n",
            "  enum Circle(radius: Int)\n", "  enum Circle(radius: Int)\n  enu\n"),
        "an enum's own fields": (
            "enum Shape(name: String)\n  enum Circle(radius: Int)\n  enum Square(side: Int)\n"
            "fun main(): Int\n  ret Square(\"s\", 1).side + length(Circle(\"c\", 2).name)\n",
            "enum Shape(name: String)\n", "enum Shape(name:\n"),
        "a class that an enum compared elsewhere holds": (
            "enum Colour\n  enum Red()\n  enum Blue()\n"
            "class [final] Point(x: Int)\n"
            "enum Mark(at: Point, colour: Colour)\n"
            "fun same(a: Colour, b: Colour): Bool\n  ret a == b\n"
            "fun main(): Int\n  ret same(Mark(Point(1), Red()).colour, Blue()) ? 1 : 0\n",
            "class [final] Point(x: Int)\n", "class [final] Point(x: Int\n"),
        "a class that an instance is for, from its name on": (
            "class [final] Money(pence: Int)\n"
            "instance [ambient] BasicEquality<Money>\n"
            "  fun `==`(left: Money, right: Money): Bool\n    ret left.pence == right.pence\n"
            "fun half(text: String): Int\n  ret length(text) / 2\n"
            "fun main(): Int\n  ret half(\"ab\")\n",
            "class [final] Money(pence: Int)\n", "class\n"),
        "a generic enum's fields": (
            "enum Maybe<T>(tag: Int)\n  enum Just(value: T)\n  enum Empty()\n"
            "enum Colour\n  enum Red()\n  enum Blue()\n"
            "fun same(a: Colour, b: Colour): Bool\n  ret a == b\n"
            "fun main(): Int\n  ret same(Red(), Blue()) ? 1 : 0\n",
            "enum Maybe<T>(tag: Int)\n", "enum Maybe<T>(tag: Int,\n"),
        "a generic enum's type parameters": (
            "enum Maybe<T>(tag: Int)\n  enum Just(value: T)\n  enum Empty()\n"
            "enum Colour\n  enum Red()\n  enum Blue()\n"
            "fun same(a: Colour, b: Colour): Bool\n  ret a == b\n"
            "fun main(): Int\n  ret same(Red(), Blue()) ? 1 : 0\n",
            "enum Maybe<T>(tag: Int)\n", "enum Maybe<T(tag: Int)\n"),
        "a type's name": (
            "typealias Count: Int\n"
            "class [final] Tally(count: Count)\n"
            "fun main(): Int\n  ret Tally(1).count + 1\n",
            "typealias Count: Int\n", "typealias Count:\n"),
        "an interface that an instance makes ambient": (
            "interface Named<T>\n  fun nameOf(value: T): String\n"
            "instance [ambient] Named<Int>\n  fun nameOf(value: Int): String\n    ret \"int\"\n"
            "fun main(): Int\n  ret length(nameOf(1))\n",
            "interface Named<T>\n", "interface Named<T\n"),
        "a class that an interface's member returns": (
            "class [final] Label(text: String)\n"
            "interface Named<T>\n  fun nameOf(value: T): Label\n"
            "instance [ambient] Named<Int>\n  fun nameOf(value: Int): Label\n    ret Label(\"int\")\n"
            "fun main(): Int\n  ret length(nameOf(1).text)\n",
            "class [final] Label(text: String)\n", "class [final] Label(text: String\n"),
        "a class that only an instance names, given by its member": (
            "class [final] Label(text: String)\n"
            "interface Convert<A, B>\n  fun convert(value: A): B\n"
            "instance [ambient] Convert<Int, Label>\n  fun convert(value: Int): Label\n    ret Label(\"int\")\n"
            "fun main(): Int\n  ret length(convert(1).text)\n",
            "class [final] Label(text: String)\n", "class [final] Label(\n"),
        "a class that only an instance names, given by a member that has no result type": (
            "class [final] Label(text: String)\n"
            "interface Source<T>\n  fun make(n: Int): T\n"
            "instance [ambient] Source<Label>\n  fun make(n: Int) => Label(\"int\")\n"
            "fun main(): Int\n  ret length(make(1).text)\n",
            "class [final] Label(text: String)\n", "class [final] Label(\n"),
        "a class that only an instance names, given to the caller's function": (
            "class [final] Label(text: String)\n"
            "interface Source<T>\n  fun using(n: Int, use: (:T): Int): Int\n"
            "instance [ambient] Source<Label>\n  fun using(n: Int, use: (:Label): Int): Int\n"
            "    ret use(Label(\"int\"))\n"
            "fun main(): Int\n  ret using(1, (label) => length(label.text))\n",
            "class [final] Label(text: String)\n", "class [final] Label(\n"),
        "an interface's member": (
            "interface Named<T>\n  fun nameOf(value: T): String\n  fun sizeOf(value: T): Int\n"
            "instance [ambient] Named<Int>\n  fun nameOf(value: Int): String\n    ret \"int\"\n"
            "  fun sizeOf(value: Int): Int\n    ret value\n"
            "fun main(): Int\n  ret length(nameOf(1)) + sizeOf(2)\n",
            "  fun nameOf(value: T): String\n", "  fun nameOf(value: T: String\n"),
        "the keyword of an interface's member": (
            "interface Named<T>\n  fun nameOf(value: T): String\n"
            "instance [ambient] Named<Int>\n  fun nameOf(value: Int): String\n    ret \"int\"\n"
            "fun main(): Int\n  ret length(nameOf(1))\n",
            "  fun nameOf(value: T): String\n", "  fu nameOf(value: T): String\n"),
        "an instance": (
            "interface Named<T>\n  fun nameOf(value: T): String\n"
            "instance [ambient] Named<Int>\n  fun nameOf(value: Int): String\n    ret \"int\"\n"
            "fun main(): Int\n  ret length(nameOf(1))\n",
            "instance [ambient] Named<Int>\n", "instance [ambient] Named<\n"),
        "an import, for an enum's field": (
            "enum Many(items: List<Int>)\n"
            "enum Colour\n  enum Red()\n  enum Blue()\n"
            "fun same(a: Colour, b: Colour): Bool\n  ret a == b\n"
            "fun main(): Int\n  ret same(Red(), Blue()) ? 1 : size(setOf(1))\n",
            "import System::Containers\n", "import System::\n"),
        "an import, with another keyword before it": (
            "enum Many(items: List<Int>)\n"
            "enum Colour\n  enum Red()\n  enum Blue()\n"
            "fun same(a: Colour, b: Colour): Bool\n  ret a == b\n"
            "fun main(): Int\n  ret same(Red(), Blue()) ? 1 : size(setOf(1))\n",
            "import System::Containers\n", "fun import System::Containers\n"),
        "a namespace": (
            "fun main(): Int\n  ret Other::helper()\n"
            "namespace Other\nimport System\nfun helper(): Int\n  ret 0\n",
            "namespace Other\n", "namespace\n"),
        # At the left margin, a `let` is read as another declaration, with the
        # rest of the body under it.
        "a line at the left of a body": (
            "fun total(a: Int, b: Int): Int\n  let x = a * 2\n  ret x + b\n"
            "fun main(): Int\n  ret total(1, 2)\n",
            "  let x = a * 2\n", "  let x = a * 2\nlet y = x + 1\n"),
        "two lines at the left of a body": (
            "fun total(a: Int, b: Int): Int\n  let x = a * 2\n  ret x + b\n"
            "fun main(): Int\n  ret total(1, 2)\n",
            "  let x = a * 2\n", "  let x = a * 2\nlet y = 2\nlet z = x.\n"),
        "a keyword at the left of a body": (
            "fun total(a: Int): Int\n  ret a\n"
            "fun main(): Int\n  ret total(1)\n",
            "fun total(a: Int): Int\n", "fun total(a: Int): Int\nclass\n"),
        "an import at the left of a body": (
            "fun total(a: Int): Int\n  ret a\n"
            "fun main(): Int\n  ret total(1)\n",
            "fun total(a: Int): Int\n", "fun total(a: Int): Int\nimport\n"),
        "a namespace, begun above other declarations": (
            "fun total(a: Int): Int\n  ret a\n"
            "fun main(): Int\n  ret total(1)\n",
            "fun total(a: Int): Int\n", "namespace Main::\nfun total(a: Int): Int\n"),
        "a line at the left of a class's members": (
            "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n  fun half(): Int\n    ret x / 2\n"
            "fun main(): Int\n  ret Point(1).twice() + Point(4).half()\n",
            "  fun half(): Int\n", "let y = 2\n  fun half(): Int\n"),
    }

    def _parse_errors(self, text: str) -> list[tuple]:
        """What a compile says of `text`: where, as the server counts, and what."""
        import re
        path = self.root.parent / "compiled.yafl"
        path.write_text(text)
        r = subprocess.run([shared_bootstrap_binary(), "-c", "/dev/null", str(path)], capture_output=True, text=True)
        self.assertEqual(1, r.returncode, r.stdout + r.stderr)
        found = [re.fullmatch(r"compiled\.yafl\[(\d+):(\d+)\] - (.*)", line) for line in r.stdout.splitlines()]
        self.assertTrue(found and all(found), r.stdout)
        return [(int(m[1]) - 1, int(m[2]) - 1, 1, m[3]) for m in found]

    def test_what_a_parse_error_skips_brings_no_other_error(self):
        # Neither after an edit, nor in an analysis of the whole program: the
        # parse errors a compile reports, and nothing for want of the line.
        asked, half_typed = [], {}
        for name, (program, line, typed) in self._HALF_TYPED.items():
            text = self._USES + program
            self.assertEqual(1, text.count(line), name)
            half_typed[name] = text.replace(line, typed)
            asked += [self._open("main.yafl", text), _request(f"{name}, start", "yafl/analyse"),
                      self._pull(f"{name}, whole", "main.yafl"),
                      self._change("main.yafl", half_typed[name], 2),
                      self._pull(f"{name}, edited", "main.yafl"),
                      _request(f"{name}, again", "yafl/analyse"),
                      self._pull(f"{name}, analysed", "main.yafl")]
        items = self._session(*asked)
        for name, text in half_typed.items():
            with self.subTest(typing=name):
                self.assertEqual([], self._summary(items[f"{name}, whole"]))
                expected = self._parse_errors(text)
                self.assertEqual(expected, self._summary(items[f"{name}, edited"]))
                self.assertEqual(expected, self._summary(items[f"{name}, analysed"]))

    # As _HALF_TYPED, where the name is not what is written after the keyword.
    _MISREAD = {
        "a function's name": (
            "fun twice(n: Int): Int\n  ret n * 2\nfun main(): Int\n  ret twice(1)\n",
            "fun twice(n: Int): Int\n", "fun twi\n"),
        "a function's name, run into its parameter's": (
            "fun total(points: Int): Int\n  ret points\nfun main(): Int\n  ret total(1)\n",
            "fun total(points: Int): Int\n", "fun totalpoints: Int): Int\n"),
        "a class's name, run into its field's": (
            "class [final] Point(x: Int, y: Int)\nfun main(): Int\n  ret Point(1, 2).x\n",
            "class [final] Point(x: Int, y: Int)\n", "class [final] Pointx: Int, y: Int)\n"),
        "a class's attribute, for its name": (
            "class [final] Point(x: Int)\nfun main(): Int\n  ret Point(1).x\n",
            "class [final] Point(x: Int)\n", "class final] Point(x: Int)\n"),
        "a constant's attribute, for its name": (
            "let [const] limit: Int = 5\nfun main(): Int\n  ret limit\n",
            "let [const] limit: Int = 5\n", "let const] limit: Int = 5\n"),
        "an interface's name, run into its type parameter's": (
            "interface Named<T>\n  fun nameOf(value: T): String\n"
            "instance [ambient] Named<Int>\n  fun nameOf(value: Int): String\n    ret \"int\"\n"
            "enum Colour\n  enum Red()\n  enum Blue()\n"
            "fun same(a: Colour, b: Colour): Bool\n  ret a == b\n"
            "fun main(): Int\n  ret length(nameOf(1))\n",
            "interface Named<T>\n", "interface NamedT>\n"),
        "an enum's name, run into its field's": (
            "enum Shape(name: String)\n  enum Circle()\nfun size(shape: Shape): Int\n  ret length(shape.name)\n"
            "fun main(): Int\n  ret size(Circle(\"c\"))\n",
            "enum Shape(name: String)\n", "enum Shapename: String)\n"),
        "a variant's keyword": (
            "enum Shape\n  enum Circle(radius: Int)\n  enum Square(side: Int)\n"
            "fun main(): Int\n  ret Circle(2).radius\n",
            "  enum Circle(radius: Int)\n", "  enu Circle(radius: Int)\n"),
        "a class's name, gone with what is under it": (
            "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n"
            "fun main(): Int\n  ret Point(1).twice()\n",
            "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n", "class\n"),
        "a member's name, gone with what is under it": (
            "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n"
            "fun origin(): Point\n  ret Point(0)\nfun main(): Int\n  ret origin().twice()\n",
            "  fun twice(): Int\n    ret x * 2\n", "  fun\n"),
    }

    def test_a_file_never_seen_without_a_parse_error_brings_no_other(self):
        # Nothing says what names it should have.
        asked, half_typed = [], {}
        for index, (name, (program, line, typed)) in enumerate((self._HALF_TYPED | self._MISREAD).items()):
            text = self._USES + program
            self.assertEqual(1, text.count(line), name)
            half_typed[name] = text.replace(line, typed)
            unit = f"typed{index}.yafl"
            asked += [self._open(unit, half_typed[name]), self._pull(name, unit),
                      _notification("textDocument/didClose", {"textDocument": {"uri": self._uri(unit)}})]
        items = self._session(*asked)
        for name, text in half_typed.items():
            with self.subTest(typing=name):
                self.assertEqual(self._parse_errors(text), self._summary(items[name]))

    # `uses` gives `helper` the wrong type, and `other` names what is not there.
    _WITH_ERRORS = ("namespace Main\nimport System\n"
                    "fun helper(n: Int): Int\n  let more = n + 1\n  ret more\n"
                    "fun uses(): Int\n  ret helper(\"text\")\n"
                    "fun other(): Int\n  ret nosuch\n")

    def test_a_name_missing_from_a_file_that_does_not_parse_brings_no_error(self):
        # `helper`, and then `twice`, cannot be told from what is written, but
        # the file declared it when it was last analysed. Once the file parses,
        # it is not there.
        text = (self._USES + "class [final] Point(x: Int)\n  fun half(): Int\n    ret x / 2\n"
                "  fun twice(): Int\n    ret x * 2\n"
                "fun helper(n: Int): Int\n  ret n\n"
                "fun main(): Int\n  ret helper(1) + Point(1).twice()\n")
        header = "helper(n: Int): Int"
        no_helper = text.replace(header, "helpern: Int): Int")
        no_twice = text.replace("  fun twice(): Int\n    ret x * 2\n", "  fun\n")
        renamed = text.replace(header, "helped(n: Int): Int")
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("main.yafl", no_helper), self._pull(3, "main.yafl"),
                              self._change("main.yafl", no_twice, 2), self._pull(4, "main.yafl"),
                              self._change("main.yafl", renamed, 3), self._pull(5, "main.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual(self._parse_errors(no_helper), self._summary(items[3]))
        self.assertEqual(self._parse_errors(no_twice), self._summary(items[4]))
        self.assertIn((11, 6, 1, "Failed to resolve helper"), self._summary(items[5]))

    def test_a_file_with_a_parse_error_shows_its_other_errors(self):
        # The parse error is in a body, so what calls that function is checked
        # against it as before.
        typed = self._WITH_ERRORS.replace("  let more = n + 1\n", "  let more = n +\n")
        self._write("main.yafl", self._WITH_ERRORS)
        items = self._session(self._pull(2, "main.yafl"), self._open("main.yafl", typed), self._pull(3, "main.yafl"))
        others = self._summary(items[2])
        self.assertLessEqual({6, 8}, {line for line, *_ in others})
        self.assertEqual(sorted(self._parse_errors(typed) + others), sorted(self._summary(items[3])))

    def _assert_all_shown(self, clean: str, typed: str, unit: str = "main.yafl") -> None:
        """What is wrong in `clean`, a unit of the workspace, is shown beside the
        parse errors of `typed`, where a line of it is half typed: after the edit,
        and in an analysis of the whole program."""
        items = self._session(self._open(unit, clean), self._pull(2, unit),
                              self._change(unit, typed, 2), self._pull(3, unit),
                              _request(4, "yafl/analyse"), self._pull(5, unit))
        others = self._summary(items[2])
        self.assertTrue(others)
        expected = sorted(self._parse_errors(typed) + others)
        self.assertEqual(expected, sorted(self._summary(items[3])))
        self.assertEqual(expected, sorted(self._summary(items[5])))

    def test_an_entry_of_a_tuple_with_no_type_is_shown_beside_a_parse_error(self):
        # Its type could not be told from the program. It is not one of the
        # entries that the parser finds without a type.
        text = (self._USES + "fun typing(): Int\n  let n = 1\n  ret n\n"
                "fun chosen(n: Int): Int\n  ret match(n, nosuch)\n    (a: Int, b: Int) => a + b\n    () => 0\n"
                "fun last(list: List<Int>): Int\n"
                "  ret fold(list, (sum = 0, end = nosuch), (found, n) => (sum = found.sum + n, end = n)).sum\n")
        self._assert_all_shown(text, text.replace("  let n = 1\n", "  let n = (\n"))

    def test_types_that_never_settle_are_shown_beside_a_parse_error(self):
        # Each of `fa` and `fb` takes its parameter's type from the other
        # (test_convergence_cycle.py). `typing` has no part in it.
        text = ("namespace Main\nimport System\n"
                "enum Kind\n  enum One(one: Int)\n  enum Two(two: Int)\n"
                "fun fa(x)\n  ret match(x)\n    (one: One) => fb(x)\n"
                "fun fb(y)\n  ret match(y)\n    (two: Two) => fa(y)\n"
                "fun typing(): Int\n  let n = 1\n  ret n\n"
                "fun main(): Int\n  ret fa(One(1)) + fb(Two(2))\n")
        self._assert_all_shown(text, text.replace("  let n = 1\n", "  let n = (\n"))

    def test_a_line_that_can_be_read_hides_nothing_where_only_declarations_go(self):
        text = self._WITH_ERRORS + "impo\n"
        self._assert_all_shown(text, text.replace("  let more = n + 1\n", "  let more = n +\n"))

    def test_a_file_never_seen_without_a_parse_error_brings_none_in_another(self):
        # No enum has equality while the type that an instance is for is missing.
        named = "namespace Main\nimport System\ninterface NamedT>\n  fun nameOf(value: T): String\n"
        self._write("lib/named.yafl", named)
        self._write("main.yafl", "namespace Main\nimport System\n"
                                 "instance [ambient] Named<Int>\n  fun nameOf(value: Int): String\n    ret \"int\"\n"
                                 "enum Colour\n  enum Red()\n  enum Blue()\n"
                                 "fun same(a: Colour, b: Colour): Bool\n  ret a == b\n"
                                 "fun main(): Int\n  ret length(nameOf(1))\n")
        items = self._session(self._pull(2, "main.yafl"), self._pull(3, "lib/named.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual(self._parse_errors(named), self._summary(items[3]))

    def test_a_declaration_begun_hides_nothing(self):
        # The file has all that it had when it last parsed.
        for typed in ("fun", "fun [inline", "class [final]", "let [const", "enum [", "instance [ambient", "import",
                      "import System::"):
            with self.subTest(typed=typed):
                self._assert_all_shown(self._WITH_ERRORS, self._WITH_ERRORS + typed + "\n")

    def test_a_variant_that_keeps_its_name_hides_only_what_uses_it(self):
        # It is a type and its constructor's name: that the constructor cannot be
        # read is not that a type is missing.
        text = self._WITH_ERRORS + "enum Colour\n  enum Red()\n  enum Green()\n"
        self._assert_all_shown(text, text.replace("  enum Green()\n", "  enum Green)\n"))

    def test_a_type_that_an_instance_takes_hides_only_what_uses_it(self):
        # What compares two of them has them from something that names the type.
        text = (self._WITH_ERRORS + "class [final] Money(pence: Int)\n"
                "instance [ambient] BasicPlus<Money>\n"
                "  fun `+`(left: Money, right: Money): Money\n    ret Money(left.pence + right.pence)\n"
                "fun sum(a: Int, b: Int): String\n  ret a + b\n")
        self._assert_all_shown(text, text.replace("Money(pence: Int)\n", "Money(pence:\n"))

    def test_a_stray_line_in_a_class_hides_only_what_uses_the_class(self):
        # Its members are reached through a value, whose type names the class.
        # Those of an interface can be called without naming it.
        text = (self._USES + "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n"
                "  fun half(): Int\n    ret x / 2\n"
                "fun uses(): Int\n  ret Point(1).half()\n"
                "fun other(): Int\n  ret nosuch\n")
        self._assert_all_shown(text, text.replace("  fun half(): Int\n", "  fu half(): Int\n"))

    def test_what_is_nested_under_a_header_is_read_once(self):
        # Read twice at each level, these would take 2^60 steps.
        depth = 60
        nested = {
            "a function on the line of a header": "class C{0} fun f{0}(): Int\n{1}  let a{0} = 1\n",
            "a typealias on the line of a header": "class C{0} typealias A{0}: Int\n",
            "an instance on the line of a header": "fun f{0}() instance Sized<Int>\n",
            "more after a header of two lines": "fun f{0}(a: Int,\n{1}    b: Int) a b\n",
        }
        for name, header in nested.items():
            with self.subTest(nested=name):
                text = self._USES + "".join("  " * level + header.format(level, "  " * level) for level in range(depth))
                text += "  " * depth + "let x = (\n"
                items = self._session(self._open("main.yafl", text), self._pull(2, "main.yafl"))
                self.assertEqual(self._parse_errors(text), self._summary(items[2]))

    def test_a_value_that_cannot_be_read_costs_only_itself(self):
        # What is before it says what `helper` and `limit` are, so what uses
        # them is checked.
        text = ("namespace Main\nimport System\n"
                "fun helper(n: Int): Int => n + 1\nlet limit: Int = 5\n"
                "fun uses(): Int\n  ret helper(\"text\")\n"
                "fun other(): String\n  ret limit\n")
        typed = text.replace("=> n + 1\n", "=> n +\n").replace("= 5\n", "= 5 * (\n")
        self._write("main.yafl", text)
        items = self._session(self._pull(2, "main.yafl"), self._open("main.yafl", typed), self._pull(3, "main.yafl"))
        others = self._summary(items[2])
        self.assertEqual({5, 7}, {line for line, *_ in others})
        self.assertEqual(sorted(self._parse_errors(typed) + others), sorted(self._summary(items[3])))

    def test_only_what_needs_a_skipped_declaration_goes_unchecked(self):
        # `uses` cannot be checked without `helper`; `other` can.
        typed = self._WITH_ERRORS.replace("helper(n: Int)", "helper(n: Int, ")
        self._write("main.yafl", typed)
        items = self._session(self._pull(2, "main.yafl"), self._open("main.yafl", self._WITH_ERRORS),
                              self._pull(3, "main.yafl"))
        others = [error for error in self._summary(items[3]) if error[0] >= 7]
        self.assertTrue(others)
        self.assertEqual(sorted(self._parse_errors(typed) + others), sorted(self._summary(items[2])))

    def test_the_other_files_are_analysed_beside_one_that_does_not_parse(self):
        self._write("broken.yafl", "namespace Main\nimport System\nfun broken(: Int\n")
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n  ret nosuch\n")
        items = self._session(self._pull(2, "main.yafl"), self._pull(3, "broken.yafl"))
        self.assertIn((3, 6, 1, "Failed to resolve nosuch"), self._summary(items[2]))
        self.assertEqual([2], [line for line, *_ in self._summary(items[3])])

    def test_a_file_that_parses_again_has_the_program_analysed_again(self):
        # The first analysis has no `helper` to check main.yafl against. Once
        # there is one, what is wrong there shows without being asked for.
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n  ret helper(\"text\")\n")
        self._write("lib/helper.yafl", "namespace Main\nimport System\nfun helper(n: Int, : Int\n  ret n\n")
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("lib/helper.yafl", "namespace Main\nimport System\n"
                                                            "fun helper(n: Int): Int\n  ret n\n"),
                              self._pull(3, "main.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([(3, 13, 1, "`helper` does not accept arguments (String) — it takes (Int)")],
                         self._summary(items[3]))

    def test_what_a_file_declared_is_known_when_another_is_repaired(self):
        # Once broken.yafl parses, the whole program is analysed again. By then
        # `helper` is being written anew, and what calls it has nothing wrong.
        self._write("main.yafl", self._CALLS_HELPER)
        self._write("lib/helper.yafl", self._HELPER)
        self._write("broken.yafl", "namespace Broken\nimport System\nfun broken(): Int\n  ret (\n")
        typed = "namespace Main\nimport System\nfun\n"
        items = self._session(self._pull(2, "main.yafl"),
                              self._open("lib/helper.yafl", typed), self._pull(3, "main.yafl"),
                              self._open("broken.yafl", "namespace Broken\nimport System\n"
                                                        "fun broken(): Int\n  ret 1\n"),
                              self._pull(4, "main.yafl"), self._pull(5, "lib/helper.yafl"))
        self.assertEqual([], items[2])
        self.assertEqual([], items[3])
        self.assertEqual([], items[4])
        self.assertEqual(self._parse_errors(typed), self._summary(items[5]))

    def test_a_name_that_a_file_has_done_without_is_not_waited_for(self):
        # `helper` was renamed, and the file parsed. A line half typed after
        # that has nothing to do with its being gone.
        text = self._USES + "fun helper(): Int\n  let n = 1\n  ret n\nfun main(): Int\n  ret helper()\n"
        renamed = text.replace("fun helper", "fun helped")
        typed = renamed.replace("  let n = 1\n", "  let n = (\n")
        items = self._session(self._open("main.yafl", text), self._pull(2, "main.yafl"),
                              self._change("main.yafl", renamed, 2), self._pull(3, "main.yafl"),
                              self._change("main.yafl", typed, 3), self._pull(4, "main.yafl"))
        self.assertEqual([], items[2])
        others = self._summary(items[3])
        self.assertIn((7, 6, 1, "Failed to resolve helper"), others)
        self.assertEqual(sorted(self._parse_errors(typed) + others), sorted(self._summary(items[4])))

    def test_what_the_other_files_lacked_is_in_doubt_until_they_are_analysed_again(self):
        # The first analysis has no `Point` for the field of `Mark`, and no enum
        # has equality without that field's type. The class is then read, while
        # another line of its file still is not.
        broken = (self._USES + "clas [final] Point(x: Int)\n"
                  "fun typing(): Int\n  let n = (\n  ret 1\n"
                  "enum Colour\n  enum Red()\n  enum Blue()\n"
                  "fun main(): Int\n  ret Red() == Blue() ? 1 : 0\n")
        better = broken.replace("clas ", "class ")
        self._write("main.yafl", broken)
        self._write("lib/mark.yafl", "namespace Main\nimport System\nenum Mark(at: Point)\n")
        items = self._session(self._pull(2, "main.yafl"), self._pull(3, "lib/mark.yafl"),
                              self._open("main.yafl", better), self._pull(4, "main.yafl"),
                              self._change("main.yafl", better.replace("  let n = (\n  ret 1\n", "  ret 1\n"), 2),
                              self._pull(5, "main.yafl"), self._pull(6, "lib/mark.yafl"))
        self.assertEqual(self._parse_errors(broken), self._summary(items[2]))
        self.assertEqual([], items[3])
        self.assertEqual(self._parse_errors(better), self._summary(items[4]))
        self.assertEqual([], items[5])
        self.assertEqual([], items[6])

    def test_a_whole_analysis_asks_the_client_to_pull_again(self):
        # Only a client that says it can refresh is asked.
        self._write("main.yafl", self._CLEAN)
        refreshing = {"workspace": {"diagnostics": {"refreshSupport": True}}}
        asked = [reply for reply in self._replies(_request(2, "yafl/analyse"), capabilities=refreshing)
                 if reply.get("method") == "workspace/diagnostic/refresh"]
        not_asked = [reply for reply in self._replies(_request(2, "yafl/analyse"))
                     if reply.get("method") == "workspace/diagnostic/refresh"]
        self.assertEqual(1, len(asked))
        self.assertIn("id", asked[0])
        self.assertEqual([], not_asked)

    def test_every_folder_in_the_workspace_is_the_program(self):
        # As `yaflc <folder>` compiles it: a nested folder is part of the
        # program, whatever else it holds.
        self._write("main.yafl", self._CLEAN)
        self._write("sub/yafl.toml", 'name = "sub"\nnamespaces = ["Sub"]\n')
        self._write("sub/broken.yafl", "namespace Main\nfun broken(: Int\n")
        items = self._session(self._pull(2, "sub/broken.yafl"))[2]
        self.assertEqual(1, len(items))
        self.assertEqual(1, items[0]["range"]["start"]["line"])

    def test_a_library_that_cannot_load_says_where(self):
        # Shown in every document, since the library's file is not one the
        # editor has; each error with its file and position.
        import os
        libs = self.root.parent / "libs"
        (libs / "broken").mkdir(parents=True)
        (libs / "broken" / "yafl.toml").write_text('name = "broken"\nnamespaces = ["Broken"]\n')
        (libs / "broken" / "broken.yafl").write_text("namespace Broken\nfun broken(: Int\n")
        self._write("main.yafl", self._CLEAN)
        items = self._session(self._pull(2, "main.yafl"), env=dict(os.environ, YAFL_PATH=str(libs)))[2]
        self.assertEqual(1, len(items))
        self.assertIn("does not parse", items[0]["message"])
        self.assertIn("broken.yafl[2:", items[0]["message"])

    def test_a_document_outside_the_workspace_has_none(self):
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n  ret nosuch\n")
        items = self._session(_request(2, "textDocument/diagnostic",
                                       {"textDocument": {"uri": "file:///elsewhere/x.yafl"}}))[2]
        self.assertEqual([], items)


class TestNavigation(_Workspace):
    """Go to definition and find references, over a workspace folder and the
    libraries beneath it."""

    def _session(self, *messages: dict) -> dict:
        """Each reply's result, by request id."""
        return {r["id"]: r.get("result") for r in self._replies(*messages)}

    def _at(self, id_, method: str, unit: str, line: int, character: int, **extra) -> dict:
        return _request(id_, method, {"textDocument": {"uri": self._uri(unit)},
                                      "position": {"line": line, "character": character}, **extra})

    @staticmethod
    def _text(location: dict) -> str:
        """The text a single-line location covers."""
        from urllib.parse import unquote, urlparse
        start, end = location["range"]["start"], location["range"]["end"]
        assert start["line"] == end["line"]
        with open(unquote(urlparse(location["uri"]).path), encoding="utf-8") as f:
            line = f.read().split("\n")[start["line"]]
        return line[start["character"]:end["character"]]

    def _where(self, location: dict) -> tuple:
        return (location["uri"], location["range"]["start"]["line"], self._text(location))

    _MAIN = ("namespace Main\nimport System\n"
             "class Point(x: Int, y: Int)\n"
             "fun area(p: Point): Int\n"
             "  let w = p.x\n"
             "  ret w * p.y + helper()\n"
             "fun main(): Int\n"
             "  ret area(Point(1, 2)) + length(\"ab\") + helper()\n")
    _HELPER = "namespace Main\nimport System\n\nfun helper(): Int\n  ret 0\n"

    def test_definitions(self):
        self._write("main.yafl", self._MAIN)
        self._write("lib/helper.yafl", self._HELPER)
        main, helper = self._uri("main.yafl"), self._uri("lib/helper.yafl")
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 5, 18),   # helper, in another file
            self._at(3, "textDocument/definition", "main.yafl", 5, 6),    # w, a local
            self._at(4, "textDocument/definition", "main.yafl", 4, 10),   # p, a parameter
            self._at(5, "textDocument/definition", "main.yafl", 4, 12),   # x, a field
            self._at(6, "textDocument/definition", "main.yafl", 3, 14),   # Point, a type
            self._at(7, "textDocument/definition", "main.yafl", 7, 9),    # area, a function
            self._at(8, "textDocument/definition", "main.yafl", 1, 0))    # import: nothing
        self.assertEqual((helper, 3, "helper"), self._where(got[2]))
        self.assertEqual((main, 4, "w"), self._where(got[3]))
        self.assertEqual((main, 3, "p"), self._where(got[4]))
        self.assertEqual((main, 2, "x"), self._where(got[5]))
        self.assertEqual((main, 2, "Point"), self._where(got[6]))
        self.assertEqual((main, 3, "area"), self._where(got[7]))
        self.assertIsNone(got[8])

    def test_a_definition_in_a_library(self):
        self._write("main.yafl", self._MAIN)
        self._write("lib/helper.yafl", self._HELPER)
        got = self._session(self._at(2, "textDocument/definition", "main.yafl", 7, 28))
        self.assertIn("/compiler/stdlib/System/", got[2]["uri"])
        self.assertEqual("length", self._text(got[2]))

    def test_definitions_of_types_and_arm_names(self):
        # A type alias and an enum resolve to what they name, which is
        # declared elsewhere: the name as written is what leads there.
        self._write("main.yafl", "namespace Main\nimport System\nimport System::IO\n"
                                 "fun describe(v: String|IOError): Int\n"
                                 "  ret match(v)\n"
                                 "    (s: String)  => length(s)\n"
                                 "    (e: IOError) => e.code\n")
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 3, 16),   # String, an alias
            self._at(3, "textDocument/definition", "main.yafl", 3, 23),   # IOError, an enum
            self._at(4, "textDocument/definition", "main.yafl", 6, 20),   # e, an arm's name
            self._at(5, "textDocument/definition", "main.yafl", 6, 8))    # IOError in an arm
        self.assertEqual("String", self._text(got[2]))
        self.assertEqual("IOError", self._text(got[3]))
        self.assertIn("/compiler/stdlib/System/", got[3]["uri"])
        self.assertEqual((self._uri("main.yafl"), 6, "e"), self._where(got[4]))
        self.assertEqual("IOError", self._text(got[5]))

    def test_operators(self):
        # An operator leads to the function it calls, from where it is
        # written: each `+` of a chain is a use of its own.
        self._write("main.yafl", "namespace Main\nimport System\n"
                                 "class V(x: Int)\n"
                                 "fun `+`(a: V, b: V): V\n  ret V(a.x + b.x)\n"
                                 "fun `-`(a: V): V\n  ret V(0 - a.x)\n"
                                 "fun sum(p: V, q: V, r: V): V\n  ret p + q + -r\n"
                                 "fun big(n: Int): Bool\n  ret n > 0\n")
        main = self._uri("main.yafl")
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 8, 12),   # the second `+`
            self._at(3, "textDocument/definition", "main.yafl", 8, 14),   # unary `-`
            self._at(4, "textDocument/definition", "main.yafl", 10, 8),   # `>` on Int, in System
            self._at(5, "textDocument/references", "main.yafl", 8, 8,
                     context={"includeDeclaration": False}))
        self.assertEqual((main, 3, "`+`"), self._where(got[2]))
        self.assertEqual((main, 5, "`-`"), self._where(got[3]))
        self.assertEqual("`>`", self._text(got[4]))
        self.assertIn("/compiler/stdlib/System/", got[4]["uri"])
        self.assertEqual([(8, 8), (8, 12)],
                         sorted((x["range"]["start"]["line"], x["range"]["start"]["character"]) for x in got[5]))

    def test_backticks_are_part_of_a_name(self):
        # A name written in backticks is that whole token, backticks included,
        # wherever it is: declared, used, or asked for. An operator used as an
        # operator is written without them, and is just the operator.
        self._write("main.yafl", "namespace Main\nimport System\n"
                                 "class V(x: Int)\n"
                                 "fun `+`(a: V, b: V): V\n  ret V(a.x + b.x)\n"
                                 "fun `my fn`(a: Int): Int => a\n"
                                 "fun main(): Int\n"
                                 "  let v = `+`(V(1), V(2))\n"
                                 "  ret `my fn`(v.x) + `my fn`(2)\n")
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 7, 12),   # inside `+` written with backticks
            self._at(3, "textDocument/definition", "main.yafl", 8, 6),    # the opening backtick of `my fn`
            self._at(4, "textDocument/definition", "main.yafl", 8, 12),   # the closing backtick
            self._at(5, "textDocument/references", "main.yafl", 8, 8,
                     context={"includeDeclaration": True}))
        self.assertEqual("`+`", self._text(got[2]))
        self.assertEqual("`my fn`", self._text(got[3]))
        self.assertEqual("`my fn`", self._text(got[4]))
        spans = sorted((x["range"]["start"]["line"], x["range"]["start"]["character"],
                        x["range"]["end"]["character"]) for x in got[5])
        self.assertEqual([(5, 4, 11), (8, 6, 13), (8, 21, 28)], spans)

    def test_references(self):
        self._write("main.yafl", self._MAIN)
        self._write("lib/helper.yafl", self._HELPER)
        main, helper = self._uri("main.yafl"), self._uri("lib/helper.yafl")
        got = self._session(
            self._at(2, "textDocument/references", "lib/helper.yafl", 3, 5,
                     context={"includeDeclaration": True}),
            self._at(3, "textDocument/references", "main.yafl", 5, 18,
                     context={"includeDeclaration": False}))
        self.assertEqual(sorted([(helper, 3, "helper"), (main, 5, "helper"), (main, 7, "helper")]),
                         sorted(self._where(x) for x in got[2]))
        self.assertEqual(sorted([(main, 5, "helper"), (main, 7, "helper")]),
                         sorted(self._where(x) for x in got[3]))

    def test_references_from_an_edited_file_and_the_others(self):
        # main.yafl is opened as it was, which the whole analysis reads, then
        # closed: its file on disk, with one more use of helper, is the edit.
        self._write("main.yafl", self._MAIN + "fun more(): Int\n  ret helper()\n")
        self._write("lib/helper.yafl", self._HELPER + "fun again(): Int\n  ret helper()\n")
        main, helper = self._uri("main.yafl"), self._uri("lib/helper.yafl")
        got = self._session(
            _notification("textDocument/didOpen", {"textDocument": {
                "uri": main, "languageId": "yafl", "version": 1, "text": self._MAIN}}),
            self._at(2, "textDocument/references", "lib/helper.yafl", 3, 5,
                     context={"includeDeclaration": True}),
            _notification("textDocument/didClose", {"textDocument": {"uri": main}}),
            self._at(3, "textDocument/references", "lib/helper.yafl", 3, 5,
                     context={"includeDeclaration": True}),
            self._at(4, "textDocument/definition", "main.yafl", 9, 6))
        before = [(helper, 3, "helper"), (helper, 6, "helper"), (main, 5, "helper"), (main, 7, "helper")]
        self.assertEqual(sorted(before), sorted(self._where(location) for location in got[2]))
        self.assertEqual(sorted(before + [(main, 9, "helper")]), sorted(self._where(location) for location in got[3]))
        self.assertEqual((helper, 3, "helper"), self._where(got[4]))

    def test_a_declaration_moved_in_an_edited_file_is_found_where_it_is_now(self):
        point_text = "namespace Main\nimport System\nclass [final] Point(x: Int)\n"
        self._write("main.yafl", "namespace Main\nimport System\nfun origin(): Point\n  ret Point(0)\n")
        self._write("lib/point.yafl", point_text)
        point = self._uri("lib/point.yafl")
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 2, 14),
            _notification("textDocument/didOpen", {"textDocument": {
                "uri": point, "languageId": "yafl", "version": 1,
                "text": point_text.replace("import System\n", "import System\n\n")}}),
            self._at(3, "textDocument/definition", "main.yafl", 2, 14))
        # Where the open document has it: the file on disk is as it was.
        self.assertEqual((point, 2, "Point"), self._where(got[2]))
        self.assertEqual((point, 3, 14), (got[3]["uri"], got[3]["range"]["start"]["line"],
                                          got[3]["range"]["start"]["character"]))

    def test_the_members_of_a_class_moved_in_an_edited_file_keep_their_uses(self):
        # The other file's uses name the field and the method as the whole
        # analysis found them, before the edit moved the class down a line.
        point_text = ("namespace Main\nimport System\nclass [final] Point(x: Int)\n"
                      "  fun twice(): Int\n    ret x * 2\n")
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n"
                                 "  let p = Point(1)\n  ret p.x + p.twice()\n")
        self._write("lib/point.yafl", point_text)
        point, main = self._uri("lib/point.yafl"), self._uri("main.yafl")
        moved = point_text.replace("import System\n", "import System\n\n")
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 4, 8),
            _notification("textDocument/didOpen", {"textDocument": {
                "uri": point, "languageId": "yafl", "version": 1, "text": moved}}),
            self._at(3, "textDocument/references", "lib/point.yafl", 3, 20, context={"includeDeclaration": False}),
            self._at(4, "textDocument/references", "lib/point.yafl", 4, 6, context={"includeDeclaration": False}))
        self.assertEqual((point, 2, "x"), self._where(got[2]))
        self.assertIn((main, 4, "x"), [self._where(location) for location in got[3]])
        self.assertEqual([(main, 4, "twice")], [self._where(location) for location in got[4]])

    # ── files with parse errors (#243) ──

    @staticmethod
    def _start(location: dict | None) -> tuple | None:
        """Where a location starts: its file, line and character."""
        if location is None:
            return None
        start = location["range"]["start"]
        return (location["uri"], start["line"], start["character"])

    def test_names_resolve_around_a_parse_error(self):
        # In the function being typed in, in the one after it, and to the local
        # whose value is half typed.
        text = ("namespace Main\nimport System\n"
                "class [final] Point(x: Int)\n"
                "fun area(p: Point): Int\n"
                "  let w = p.x\n"
                "  let h = p.\n"
                "  ret w * h + helper()\n"
                "fun helper(): Int\n"
                "  ret area(Point(1))\n")
        self._write("main.yafl", text)
        main = self._uri("main.yafl")
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 6, 6),    # w
            self._at(3, "textDocument/definition", "main.yafl", 6, 10),   # h, half typed
            self._at(4, "textDocument/definition", "main.yafl", 6, 14),   # helper
            self._at(5, "textDocument/definition", "main.yafl", 4, 12),   # x, of the line before
            self._at(6, "textDocument/definition", "main.yafl", 8, 6),    # area, from the function after it
            self._at(7, "textDocument/references", "main.yafl", 7, 4,     # helper, used in the broken function
                     context={"includeDeclaration": False}))
        self.assertEqual((main, 4, 6), self._start(got[2]))
        self.assertEqual((main, 5, 6), self._start(got[3]))
        self.assertEqual((main, 7, 4), self._start(got[4]))
        self.assertEqual((main, 2, 20), self._start(got[5]))
        self.assertEqual((main, 3, 4), self._start(got[6]))
        self.assertEqual([(main, 6, 14)], [self._start(location) for location in got[7]])

    def test_names_resolve_under_a_header_that_cannot_be_read(self):
        # In the body of the function and in the member of the class, to the
        # parameters before the one being typed as to anything else.
        text = ("namespace Main\nimport System\n"
                "fun first<T>(one: T, other: T): T\n"
                "  let result: T = one\n"
                "  ret helper() > 1 ? result : other\n"
                "class [final] Point(x: Int, y: Int)\n"
                "  fun twice(): Int\n"
                "    ret x * 2\n"
                "fun helper(): Int\n"
                "  ret Point(1, 2).twice() + first(1, 2)\n")
        typed = text.replace("other: T): T\n", "other: T, : T\n").replace("y: Int)\n", "y: )\n")
        self._write("main.yafl", text)
        main = self._uri("main.yafl")

        def asked(start: int) -> list[dict]:
            return [self._at(start + index, "textDocument/definition", "main.yafl", line, character)
                    for index, (line, character) in enumerate([
                        (3, 18),    # one
                        (4, 6),     # helper
                        (4, 21),    # result, a local
                        (4, 30),    # other
                        (7, 8)])]   # x, a field

        got = self._session(*asked(10), self._open("main.yafl", typed), *asked(20))
        expected = [(main, 2, 13), (main, 8, 4), (main, 3, 6), (main, 2, 21), (main, 5, 20)]
        self.assertEqual(expected, [self._start(got[id_]) for id_ in range(10, 15)])
        self.assertEqual(expected, [self._start(got[id_]) for id_ in range(20, 25)])

    # A header that has the name of something else in it, whole and half typed. The
    # name is `total`, and the last use of it is of the one in the header.
    _HIDES_TOTAL = {
        "a parameter after the one being typed": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "text: String", "text: "),
        "the parameter being typed": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "total: Int)", "total: )"),
        "a parameter with no `,` before it": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "String, total", "String total"),
        "a parameter with no `:` after it": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "total: Int)", "total Int)"),
        "a parameter after a `)` that has no `(`": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "text: String", "text: :String)"),
        "a parameter after a `]` that has no `[`": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "text: String", "text: String]"),
        "a parameter after a bracket that is not closed": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "text: String", "text: List<(String"),
        "a parameter after a bracket that is not closed, and before a `,`": (
            "fun shown(text: String, total: Int): Dict<Int, Int>\n  ret put(Dict<Int, Int>(), 1, total)\n",
            "text: String", "text: String|("),
        "a parameter with a `(` for its `:`": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "total: Int)", "total( Int)"),
        "the last parameter, with no `)` after it": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "total: Int): Int", "total: Int"),
        "a parameter, with no `(` before it": (
            "fun shown(text: String, total: Int): Int\n  ret total\n",
            "shown(text", "showntext"),
        "a parameter after type parameters that cannot be read": (
            "fun shown<T>(text: T, total: Int): Int\n  ret total\n",
            "<T>", "<T, >"),
        "a parameter of a function in another": (
            "fun outer(): Int\n  fun shown(text: String, total: Int): Int\n    ret total\n  ret shown(\"a\", 1)\n",
            "text: String", "text: "),
        "a field": (
            "class [final] Shown(text: String, total: Int)\n  fun twice(): Int\n    ret total\n",
            "text: String", "text: "),
        "a local that a tuple gives": (
            "fun shown(): Int\n  let (text, total) = (1, 2)\n  ret total\n",
            "total) = (1, 2)", "total = (1, 2)"),
    }

    def test_a_name_in_a_header_that_cannot_be_read_hides_any_other(self):
        import re
        for name, (program, whole, typed) in self._HIDES_TOTAL.items():
            with self.subTest(typing=name):
                text = "namespace Main\nimport System\nimport System::Containers\nlet total: Int = 5\n" + program
                self.assertEqual(1, text.count(whole))
                asked, expected = [], []
                for version, source in enumerate((text, text.replace(whole, typed)), 1):
                    places = [(line, found.start()) for line, row in enumerate(source.splitlines())
                              for found in re.finditer("total", row)]
                    expected.append((self._uri("main.yafl"), *places[1]))
                    asked += [self._open("main.yafl", source, version),
                              self._at(10 + version, "textDocument/definition", "main.yafl", *places[-1])]
                got = self._session(*asked)
                self.assertEqual(expected, [self._start(got[11]), self._start(got[12])])

    def test_a_call_below_a_list_that_is_not_closed_is_no_parameter(self):
        text = ("namespace Main\nimport System\n"
                "fun total(): Int => 5\n"
                "fun shown(n: Int,\n  total()\n  ret total() + n\n")
        got = self._session(self._open("main.yafl", text), self._at(2, "textDocument/definition", "main.yafl", 5, 6))
        self.assertEqual((self._uri("main.yafl"), 2, 4), self._start(got[2]))

    def test_a_declaration_that_cannot_be_read_is_still_found(self):
        # From a file that was not edited, whose uses are as the last whole
        # analysis found them, and from the one it is in: where it is now. Of
        # `helper` the attributes can be read, and end on a line of their own.
        point_text = ("namespace Main\nimport System\n"
                      "class [final] Point(x: Int)\n  fun twice(): Int\n    ret x * 2\n"
                      "fun [inline,\n     impure] helper(): Point\n  ret Point(1)\n")
        self._write("main.yafl", "namespace Main\nimport System\nfun main(): Int\n  ret helper().twice()\n")
        self._write("lib/point.yafl", point_text)
        point, main = self._uri("lib/point.yafl"), self._uri("main.yafl")
        typed = (point_text.replace("import System\n", "import System\n\n")
                 .replace("Point(x: Int)\n", "Point(x: Int,\n").replace("helper()", "helper("))
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 3, 6),
            self._open("lib/point.yafl", typed),
            self._at(3, "textDocument/definition", "main.yafl", 3, 6),        # helper
            self._at(4, "textDocument/definition", "main.yafl", 3, 15),       # twice, a member of Point
            self._at(5, "textDocument/references", "lib/point.yafl", 4, 6,    # twice, from where it is
                     context={"includeDeclaration": False}))
        self.assertEqual((point, 6, 13), self._start(got[2]))
        self.assertEqual((point, 7, 13), self._start(got[3]))
        self.assertEqual((point, 4, 6), self._start(got[4]))
        self.assertEqual([(main, 3, 15)], [self._start(location) for location in got[5]])

    def test_a_qualified_name_is_the_end_of_its_path(self):
        text = "namespace Main\nimport System\nfun main(): Int\n  ret System::length(\"ab\")\n"
        self._write("main.yafl", text)
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 3, 15),   # on `length`
            self._at(3, "textDocument/definition", "main.yafl", 3, 8),    # on `System`
            self._at(4, "textDocument/references", "main.yafl", 3, 15,
                     context={"includeDeclaration": False}))
        self.assertEqual("length", self._text(got[2]))
        self.assertIsNone(got[3])
        self.assertEqual([(3, 14, 3, 20)], [(x["range"]["start"]["line"], x["range"]["start"]["character"],
                                             x["range"]["end"]["line"], x["range"]["end"]["character"])
                                            for x in got[4]])

    def test_a_slot_of_an_interpolated_string_is_a_use_but_the_call_it_makes_is_not(self):
        text = ("namespace Main\nimport System\nfun main(): Int\n  let n = 5\n"
                "  ret length($\"a{n}b\")\n")
        self._write("main.yafl", text)
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 4, 17),   # `n` in the slot
            self._at(3, "textDocument/definition", "main.yafl", 4, 16),   # the `{`
            self._at(4, "textDocument/definition", "main.yafl", 4, 13),   # the `$`
            self._at(5, "textDocument/references", "main.yafl", 3, 6,
                     context={"includeDeclaration": True}))
        self.assertEqual((self._uri("main.yafl"), 3, "n"), self._where(got[2]))
        self.assertIsNone(got[3])
        self.assertIsNone(got[4])
        self.assertEqual([(3, 6), (4, 17)], sorted((x["range"]["start"]["line"], x["range"]["start"]["character"])
                                                   for x in got[5]))

    def test_names_are_found_by_characters_not_bytes(self):
        line = '  ret length("\U0001F600") + \u00e9'
        text = f'namespace Main\nimport System\nfun main(): Int\n  let \u00e9 = 1\n{line}\n'
        self._write("main.yafl", text)
        unit = len(line[:line.rindex("\u00e9")].encode("utf-16-le")) // 2
        got = self._session(
            self._at(2, "textDocument/definition", "main.yafl", 4, unit),
            self._at(3, "textDocument/references", "main.yafl", 3, 6,
                     context={"includeDeclaration": True}))
        self.assertEqual((self._uri("main.yafl"), 3, "\u00e9"), self._where(got[2]))
        self.assertEqual([(3, 6, 7), (4, unit, unit + 1)],
                         sorted((x["range"]["start"]["line"], x["range"]["start"]["character"],
                                 x["range"]["end"]["character"]) for x in got[3]))

    _RICH = (
        "namespace Main\n"
        "import System\n"
        "import System::Containers\n"
        "\n"
        "class Point(x: Int, y: Int)\n"
        "  fun norm(): Int\n"
        "    ret x * x + y * y\n"
        "\n"
        "enum Shape\n"
        "  enum Circle(radius: Int)\n"
        "  enum Square(side: Int)\n"
        "\n"
        "interface Named<T>\n"
        "  fun nameOf(value: T): String\n"
        "\n"
        "fun `+`(a: Point, b: Point): Point\n"
        "  ret Point(a.x + b.x, a.y + b.y)\n"
        "\n"
        "fun area(s: Shape): Int => match(s)\n"
        "  (c: Circle) => c.radius * c.radius * 3\n"
        "  (q: Square) => q.side * q.side\n"
        "\n"
        "fun twice<T>(f: (:T): T, v: T): T => f(f(v))\n"
        "\n"
        "fun total(ps: List<Point>): Int\n"
        "  let sum = fold(ps, 0, (acc, p) => acc + p.norm())\n"
        "  ret sum\n"
        "\n"
        "fun main(): Int\n"
        "  let p = Point(1, 2) + Point(3, 4)\n"
        "  let moved = with p(x = 9)\n"
        "  let n = twice((v: Int) => v + 1, p.x) |> (r) => r * 2\n"
        "  let label = $\"{n} and {moved.y}\"\n"
        "  let shape: Shape = Circle(n)\n"
        "  ret area(shape) + length(label) + System::length(\"ab\") + (n > 3 ? 1 : 0) + total(listOf(p))\n")

    def test_every_name_leads_to_itself(self):
        """The definition of any name in a program of every kind of use is the
        name itself, as written where it is declared: never a neighbour, never
        part of a word."""
        import re
        self._write("main.yafl", self._RICH)
        lines = self._RICH.split("\n")
        probes = []   # (id, line, character, word)
        for ln, text in enumerate(lines):
            for m in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*", text):
                probes.append((len(probes) + 2, ln, m.start(), m.group()))
        got = self._session(*[self._at(i, "textDocument/definition", "main.yafl", ln, ch)
                              for i, ln, ch, _ in probes])
        found = 0
        for i, ln, ch, word in probes:
            loc = got.get(i)
            if loc is None:
                continue
            found += 1
            self.assertEqual(word, self._text(loc), (ln, ch, word, loc))
        # Most words in the program are names.
        self.assertGreater(found, len(probes) // 2, (found, len(probes)))

    def test_every_reference_is_the_name(self):
        import re
        self._write("main.yafl", self._RICH)
        lines = self._RICH.split("\n")
        asks = [(10 + k, ln, m.start(), m.group())
                for k, (ln, m) in enumerate((ln, m) for ln, t in enumerate(lines)
                                            for m in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*", t))
                if m.group() in ("p", "n", "x", "area", "twice", "Point", "moved", "label", "acc", "sum")]
        got = self._session(*[self._at(i, "textDocument/references", "main.yafl", ln, ch,
                                       context={"includeDeclaration": True}) for i, ln, ch, _ in asks])
        for i, ln, ch, word in asks:
            locs = got[i]
            for loc in locs:
                self.assertEqual(word, self._text(loc), (ln, ch, word, loc))

    def test_the_server_says_it_navigates(self):
        got = self._session()
        caps = got[1]["capabilities"]
        self.assertTrue(caps["definitionProvider"])
        self.assertTrue(caps["referencesProvider"])


class TestFormatting(_Workspace):
    """Format document and format selection (#189): the formatter `--format`
    uses, over an open document's text. A selection is widened to the
    statements it touches in the innermost block holding it."""

    _MESSY = ("namespace Main\nimport System\n\n"
              "fun area(width: Int, height: Int): Int\n"
              "  let doubled   =   width * 2\n"
              "  let tripled = height*3\n"
              "  ret doubled + tripled\n\n"
              "fun   main(): Int\n"
              "  ret area(1,   2)\n")

    def _session(self, text: str, *asks: dict) -> dict:
        """Each reply by request id, the document open with `text`."""
        self._write("main.yafl", text)
        opened = _notification("textDocument/didOpen", {"textDocument": {
            "uri": self._uri("main.yafl"), "languageId": "yafl", "version": 1, "text": text}})
        return {r["id"]: r for r in self._replies(opened, *asks)}

    def _whole(self, id_) -> dict:
        return _request(id_, "textDocument/formatting", {
            "textDocument": {"uri": self._uri("main.yafl")}, "options": {"tabSize": 2, "insertSpaces": True}})

    def _selection(self, id_, start: tuple, end: tuple) -> dict:
        return _request(id_, "textDocument/rangeFormatting", {
            "textDocument": {"uri": self._uri("main.yafl")},
            "range": {"start": {"line": start[0], "character": start[1]},
                      "end": {"line": end[0], "character": end[1]}},
            "options": {"tabSize": 2, "insertSpaces": True}})

    @staticmethod
    def _applied(text: str, edits: list) -> str:
        """`text` with the edits made; each is whole lines, or the whole text."""
        rows = text.split("\n")
        for e in sorted(edits, key=lambda e: e["range"]["start"]["line"], reverse=True):
            start, end = e["range"]["start"], e["range"]["end"]
            head = "\n".join(rows[:start["line"]]) + ("\n" if start["line"] else "")
            tail = "\n".join(rows[end["line"]:])[end["character"]:]
            text = head + e["newText"] + tail
            rows = text.split("\n")
        return text

    def _formatted(self, text: str) -> str:
        path = self.root / "check.yafl"
        path.write_text(text)
        r = subprocess.run([shared_bootstrap_binary(), "--format", str(path)], capture_output=True, text=True)
        self.assertEqual(0, r.returncode, r.stderr)
        return path.read_text()

    def test_the_server_says_it_formats(self):
        caps = self._session(self._MESSY)[1]["result"]["capabilities"]
        self.assertTrue(caps["documentFormattingProvider"])
        self.assertTrue(caps["documentRangeFormattingProvider"])

    def test_format_document(self):
        got = self._session(self._MESSY, self._whole(2))
        edits = got[2]["result"]
        self.assertEqual(1, len(edits))
        self.assertEqual(self._formatted(self._MESSY), self._applied(self._MESSY, edits))

    def test_a_formatted_document_needs_no_edits(self):
        tidy = self._formatted(self._MESSY)
        self.assertEqual([], self._session(tidy, self._whole(2))[2]["result"])

    def test_selection_in_a_body_formats_only_its_statement(self):
        # Line 4 is `let doubled   =   width * 2`: only it changes, at its depth.
        got = self._session(self._MESSY, self._selection(2, (4, 6), (4, 10)))
        edits = got[2]["result"]
        self.assertEqual([{"range": {"start": {"line": 4, "character": 0}, "end": {"line": 5, "character": 0}},
                           "newText": "  let doubled = width * 2\n"}], edits)

    def test_selection_over_two_statements_formats_both(self):
        got = self._session(self._MESSY, self._selection(2, (4, 0), (5, 3)))
        applied = self._applied(self._MESSY, got[2]["result"])
        self.assertIn("  let doubled = width * 2\n  let tripled = height * 3\n", applied)
        self.assertIn("fun   main(): Int", applied)  # untouched

    def test_selection_at_the_top_level_formats_its_declaration(self):
        got = self._session(self._MESSY, self._selection(2, (8, 0), (8, 5)))
        applied = self._applied(self._MESSY, got[2]["result"])
        self.assertIn("fun main(): Int\n  ret area(1, 2)\n", applied)
        self.assertIn("  let doubled   =   width * 2\n", applied)  # untouched

    def test_text_that_does_not_parse_is_an_error(self):
        broken = "namespace Main\nimport System\n\nfun main(): Int\n  ret (1 +\n"
        got = self._session(broken, self._whole(2), self._selection(3, (4, 2), (4, 4)))
        self.assertEqual(-32803, got[2]["error"]["code"])
        self.assertEqual(-32803, got[3]["error"]["code"])


class TestPackagedLibraries(_Workspace):
    """A library installed as a `.yl` keeps its sources inside the zip; the
    server writes them out, under its own temp folder, for as long as it runs,
    so a definition in one can be opened."""

    def setUp(self):
        super().setUp()
        self.libs = self.root.parent / "libs"
        self.libs.mkdir()

    def _package(self) -> None:
        import zipfile
        with zipfile.ZipFile(self.libs / "zed.yl", "w") as z:
            z.writestr("yafl.toml", 'name = "zed"\nnamespaces = ["Zed"]\n')
            z.writestr("Zed/zed.yafl", "namespace Zed\nimport System\n\nfun zedValue(): Int\n  ret 7\n")

    def test_a_definition_in_a_packaged_library(self):
        import os
        from urllib.parse import unquote, urlparse
        self._package()
        (self.root / "main.yafl").write_text("namespace Main\nimport System\nimport Zed\n"
                                             "fun main(): Int\n  ret zedValue()\n")
        env = dict(os.environ, YAFL_PATH=str(self.libs))
        with subprocess.Popen([shared_bootstrap_binary(), "--lsp"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as p:
            try:
                _ask(p, _request(1, "initialize", {"rootUri": self.root.as_uri(), "capabilities": {}}))
                found = _ask(p, _request(2, "textDocument/definition", {
                    "textDocument": {"uri": (self.root / "main.yafl").as_uri()},
                    "position": {"line": 4, "character": 7}}))["result"]
                # Read while the server runs: its temp folder goes when it exits.
                path = unquote(urlparse(found["uri"]).path)
                self.assertTrue(path.endswith("/libs/zed/Zed/zed.yafl"), path)
                start, end = found["range"]["start"], found["range"]["end"]
                with open(path, encoding="utf-8") as f:
                    line = f.read().split("\n")[start["line"]]
                self.assertEqual("zedValue", line[start["character"]:end["character"]])
                _ask(p, _request(3, "shutdown"))
                p.stdin.write(_frame(_notification("exit")))
                p.stdin.close()
                self.assertEqual(0, p.wait(timeout=60))
            finally:
                if p.poll() is None:
                    p.kill()


class TestLibraryWorkspace(_Workspace):
    """A workspace folder holding a `yafl.toml` is a library, not a program:
    it is analysed as that library, in place of an installed library of the
    same name (#144), and what is built on it is left out."""

    def _pull(self, id_, unit: str) -> dict:
        return _request(id_, "textDocument/diagnostic", {"textDocument": {"uri": self._uri(unit)}})

    def _items(self, unit: str, env: dict | None = None) -> list[dict]:
        replies = self._replies(self._pull(2, unit), env=env)
        return next(r["result"]["items"] for r in replies if r.get("id") == 2)

    def _installed(self, name: str, namespace: str, source: str) -> dict:
        import os
        libs = self.root.parent / "libs"
        (libs / name).mkdir(parents=True, exist_ok=True)
        (libs / name / "yafl.toml").write_text(f'name = "{name}"\nnamespaces = ["{namespace}"]\n')
        (libs / name / f"{name}.yafl").write_text(source)
        return dict(os.environ, YAFL_PATH=str(libs))

    _ALPHA = "namespace Alpha\nimport System\nfun one(): Int\n  ret 1\n"

    def _own_alpha(self, source: str) -> None:
        self._write("yafl.toml", 'name = "alpha"\nnamespaces = ["Alpha"]\n')
        self._write("alpha.yafl", source)

    def test_the_folder_is_the_library_that_it_shadows(self):
        # As a program it would declare into a namespace a library lists.
        env = self._installed("alpha", "Alpha", self._ALPHA)
        self._own_alpha("namespace Alpha\nimport System\nfun two(): Int\n  ret 2\n")
        self.assertEqual([], self._items("alpha.yafl", env))

    def test_its_own_errors_are_in_its_files(self):
        env = self._installed("alpha", "Alpha", self._ALPHA)
        self._own_alpha("namespace Alpha\nimport System\nfun two(): Int\n  ret nosuch\n")
        items = self._items("alpha.yafl", env)
        self.assertTrue(items)
        lines = {i["range"]["start"]["line"] for i in items}
        self.assertIn(3, lines)                  # the use of nosuch
        self.assertLessEqual(lines, {2, 3})      # nothing outside the function

    def test_what_is_built_on_the_shadowed_library_is_left_out(self):
        # beta imports Alpha. Beside the folder's Alpha it cannot be analysed,
        # and it is not an error in the folder.
        env = self._installed("alpha", "Alpha", self._ALPHA)
        self._installed("beta", "Beta", "namespace Beta\nimport System\nimport Alpha\n"
                                         "fun three(): Int\n  ret one() + 2\n")
        self._own_alpha("namespace Alpha\nimport System\nfun two(): Int\n  ret 2\n")
        self.assertEqual([], self._items("alpha.yafl", env))

    def test_a_namespace_that_another_library_lists_is_still_an_error(self):
        env = self._installed("gamma", "Alpha", self._ALPHA)
        self._own_alpha("namespace Alpha\nimport System\nfun two(): Int\n  ret 2\n")
        items = self._items("alpha.yafl", env)
        self.assertEqual(1, len(items))
        self.assertIn("belongs to library 'gamma'", items[0]["message"])

    def test_the_stdlib_folder_is_System(self):
        # The sources as they are in the tree, with the manifest beside them.
        import shutil
        from pathlib import Path
        shutil.rmtree(self.root)
        shutil.copytree(Path(__file__).parent.parent / "stdlib", self.root)
        # The first statement of System is where a program would be told off.
        self.assertEqual([], self._items("System/abort.yafl"))



class TestTestDiscovery(_Workspace):
    """`yafl/tests`: the program's `[test]` functions, found without building
    anything, with the number of the edit they were found at. An editor builds
    its test binary when that number is not the one the binary was built from."""

    _TESTS = ("namespace Demo\nimport System\nimport System::Test\n\n"
              "fun [test(\"adds\")] addition(): None|TestFailure\n"
              "  ret assertEqInt(1 + 1, 2, \"sum\")\n\n"
              "fun helper(): Int\n"
              "  ret 1\n\n"
              "fun [test] another(): None|TestFailure\n"
              "  ret assertEqInt(helper(), 1, \"helper\")\n")

    def _session(self, *messages: dict) -> dict:
        """Each reply's result, by request id."""
        return {r["id"]: r.get("result") for r in self._replies(*messages)}

    @staticmethod
    def _ids(result: dict) -> list:
        return [t["id"] for t in result["tests"]]

    def test_the_test_functions_are_listed_in_id_order(self):
        self._write("main.yafl", self._TESTS)
        got = self._session(_request(2, "yafl/tests"))[2]
        self.assertEqual(["Demo::addition", "Demo::another"], self._ids(got))
        first, second = got["tests"]
        self.assertEqual("adds", first["description"])
        self.assertEqual("", second["description"])
        self.assertEqual(self._uri("main.yafl"), first["uri"])
        # The range is the function's name, as a definition would point at it.
        self.assertEqual({"start": {"line": 4, "character": 19}, "end": {"line": 4, "character": 27}},
                         first["range"])

    def test_a_program_with_no_tests_lists_none(self):
        self._write("main.yafl", "namespace Demo\nimport System\n\nfun main(): Int\n  ret 0\n")
        self.assertEqual([], self._session(_request(2, "yafl/tests"))[2]["tests"])

    def test_tests_come_from_every_file(self):
        self._write("main.yafl", self._TESTS)
        self._write("more/extra.yafl", self._TESTS.replace("Demo", "Extra"))
        got = self._session(_request(2, "yafl/tests"))[2]
        self.assertEqual(["Demo::addition", "Demo::another", "Extra::addition", "Extra::another"],
                         self._ids(got))
        self.assertEqual(self._uri("more/extra.yafl"), got["tests"][2]["uri"])

    def test_an_open_document_replaces_the_file(self):
        self._write("main.yafl", self._TESTS)
        edited = self._TESTS + "\nfun [test] third(): None|TestFailure\n  ret None\n"
        got = self._session(
            _notification("textDocument/didOpen", {"textDocument": {
                "uri": self._uri("main.yafl"), "languageId": "yafl", "version": 1, "text": edited}}),
            _request(2, "yafl/tests"))[2]
        self.assertEqual(["Demo::addition", "Demo::another", "Demo::third"], self._ids(got))

    def test_each_edit_changes_the_number(self):
        self._write("main.yafl", self._TESTS)
        uri = self._uri("main.yafl")
        replies = self._replies(
            _request(2, "yafl/tests"),
            _notification("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": "yafl", "version": 1, "text": self._TESTS}}),
            _request(3, "yafl/tests"),
            _request(4, "yafl/tests"),
            _notification("textDocument/didChange", {"textDocument": {"uri": uri, "version": 2},
                                                     "contentChanges": [{"text": self._TESTS + "\n"}]}),
            _request(5, "yafl/tests"),
            _notification("textDocument/didClose", {"textDocument": {"uri": uri}}),
            _request(6, "yafl/tests"))
        edits = {r["id"]: r["result"]["edit"] for r in replies if r["id"] in (2, 3, 4, 5, 6)}
        self.assertLess(edits[2], edits[3])      # opening a document is an edit
        self.assertEqual(edits[3], edits[4])     # asking again is not
        self.assertLess(edits[4], edits[5])      # a change is
        self.assertLess(edits[5], edits[6])      # and so is a close

    def test_a_file_changed_on_disk_is_an_edit(self):
        # A change the editor never sent (a checkout, another tool) arrives as
        # a watched-file notification, and the next answer reads the disk again.
        self._write("main.yafl", self._TESTS)
        p = subprocess.Popen([shared_bootstrap_binary(), "--lsp"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with p:
            try:
                _ask(p, _request(1, "initialize", {"rootUri": self.root.as_uri(), "capabilities": {}}))
                p.stdin.write(_frame(_notification("initialized")))
                before = _ask(p, _request(2, "yafl/tests"))["result"]
                self._write("main.yafl", self._TESTS + "\nfun [test] third(): None|TestFailure\n  ret None\n")
                p.stdin.write(_frame(_notification("workspace/didChangeWatchedFiles", {
                    "changes": [{"uri": self._uri("main.yafl"), "type": 2}]})))
                after = _ask(p, _request(3, "yafl/tests"))["result"]
            finally:
                p.kill()
        self.assertEqual(2, len(before["tests"]))
        self.assertEqual(3, len(after["tests"]))
        self.assertLess(before["edit"], after["edit"])

    def test_the_ids_are_the_ones_the_test_binary_lists(self):
        # What an editor asks the binary to run is named by the server's ids.
        self._write("main.yafl", self._TESTS)
        self._write("more/extra.yafl", self._TESTS.replace("Demo", "Extra"))
        built = run_compiler(["--test", "-o", str(self.root.parent / "tests"), str(self.root)], self.root.parent)
        self.assertEqual(0, built.returncode, built.stdout + built.stderr)
        listed = subprocess.run([str(self.root.parent / "tests"), "--list", "--format", "json"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(0, listed.returncode, listed.stderr)
        binary_ids = [json.loads(line)["id"] for line in listed.stdout.splitlines() if line]
        self.assertEqual(sorted(binary_ids), self._ids(self._session(_request(2, "yafl/tests"))[2]))

    def test_a_watched_change_to_an_open_document_is_not_an_edit(self):
        # An open document's text replaces the file, so the file changing (a
        # save, say) changes nothing the program is made of.
        self._write("main.yafl", self._TESTS)
        uri = self._uri("main.yafl")
        replies = self._replies(
            _notification("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": "yafl", "version": 1, "text": self._TESTS}}),
            _request(2, "yafl/tests"),
            _notification("workspace/didChangeWatchedFiles", {"changes": [{"uri": uri, "type": 2}]}),
            _request(3, "yafl/tests"))
        edits = {r["id"]: r["result"]["edit"] for r in replies if r["id"] in (2, 3)}
        self.assertEqual(edits[2], edits[3])

    def test_a_program_that_never_parsed_lists_no_tests(self):
        self._write("main.yafl", "namespace Demo\nfun [test\n")
        got = self._session(_request(2, "yafl/tests"))[2]
        self.assertEqual([], got["tests"])
        self.assertIn("edit", got)

    def test_a_program_that_stops_parsing_keeps_the_tests_it_had(self):
        # Mid-edit text does not empty the explorer: the last list that parsed
        # stands, under the edit number of the text that did not.
        self._write("main.yafl", self._TESTS)
        uri = self._uri("main.yafl")
        replies = self._replies(
            _request(2, "yafl/tests"),
            _notification("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": "yafl", "version": 1, "text": self._TESTS + "\nfun [test\n"}}),
            _request(3, "yafl/tests"),
            _notification("textDocument/didChange", {"textDocument": {"uri": uri, "version": 2},
                                                     "contentChanges": [{"text": self._TESTS.replace("addition", "sum")}]}),
            _request(4, "yafl/tests"))
        got = {r["id"]: r["result"] for r in replies if r["id"] in (2, 3, 4)}
        self.assertEqual(["Demo::addition", "Demo::another"], self._ids(got[2]))
        self.assertEqual(["Demo::addition", "Demo::another"], self._ids(got[3]))
        self.assertLess(got[2]["edit"], got[3]["edit"])
        self.assertEqual(["Demo::another", "Demo::sum"], self._ids(got[4]))   # parsed again: the new list
