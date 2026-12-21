"""The program as its files from codegen on (codegen/application_files.py).
Python only: the order of a file's entities is not something a [test] sees,
yet it is the order of the C."""
from tests.testutil import TimedTestCase as TestCase

import codegen.typedecl as t
from codegen.application_files import ApplicationFile, PROGRAM_FILE, on_program, with_program
from codegen.gen import Application
from codegen.ir import Function


def _function(name: str) -> Function:
    return Function(name=name, params=t.Struct(fields=(("this", t.DataPointer()),)), result=t.Void(),
                    stack_vars=t.Struct(fields=()), ops=())


def _file(name: str, *functions: str) -> ApplicationFile:
    return ApplicationFile(name, Application(functions={function: _function(function) for function in functions}))


def _names(files: list[ApplicationFile]) -> list[tuple[str, list[str]]]:
    return [(file.name, list(file.application.functions)) for file in files]


class TestWithProgram(TestCase):
    def test_a_file_takes_the_order_of_the_program_view(self):
        # A pass over the program view that puts it in order (trim sorts by
        # name) puts each file in that order, so a file's order never depends
        # on the order its entities were found in.
        files = [_file("a.yafl", "b", "a"), _file(PROGRAM_FILE, "z", "y")]
        sort = lambda application: Application(functions=dict(sorted(application.functions.items())))
        self.assertEqual(_names(on_program(files, sort)), [("a.yafl", ["a", "b"]), (PROGRAM_FILE, ["y", "z"])])

    def test_what_a_pass_made_goes_to_its_home(self):
        files = [_file("a.yafl", "a"), _file(PROGRAM_FILE, "z")]
        program = Application(functions={name: _function(name) for name in ("a", "a$async", "z")})
        self.assertEqual(_names(with_program(files, program, {"a$async": 0})),
                         [("a.yafl", ["a", "a$async"]), (PROGRAM_FILE, ["z"])])

    def test_what_a_pass_dropped_leaves_its_file(self):
        files = [_file("a.yafl", "a", "b")]
        program = Application(functions={"b": _function("b")})
        self.assertEqual(_names(with_program(files, program)), [("a.yafl", ["b"])])

    def test_something_made_without_a_home_goes_to_the_program_file(self):
        # What belongs to no one file (a literal named by its value) is the
        # program's own: a pass places only what belongs to a file.
        files = [_file("a.yafl", "a"), _file(PROGRAM_FILE)]
        program = Application(functions={name: _function(name) for name in ("a", "literal")})
        self.assertEqual(_names(with_program(files, program)), [("a.yafl", ["a"]), (PROGRAM_FILE, ["literal"])])

    def test_files_that_share_a_name_stay_apart(self):
        # A library's unit and the program's file can have the same name (a
        # `test.yafl` in each): files are told apart by their place, never
        # their name, or each would take the other's entities too.
        files = [_file("test.yafl", "library"), _file("test.yafl", "program"), _file(PROGRAM_FILE)]
        self.assertEqual(_names(on_program(files, lambda application: application)),
                         [("test.yafl", ["library"]), ("test.yafl", ["program"]), (PROGRAM_FILE, [])])
