"""The program's index from its files' indexes (#253): each file of the System
library indexed on its own and the indexes merged in file order must be the
index one walk over all of its statements builds, table by table. The library
declares one name in several files (overloads across a namespace's files) and
one bare name in several namespaces, so the merge joins buckets and both levels
of the bare-name views. A table is looked up by name, never walked, so the order
of its names is free; the order within a bucket is the order of the candidates
a lookup returns, and counts."""
from __future__ import annotations

from pathlib import Path

import pyast.resolver as g
from parsing.parser import parse
from parsing.tokenizer import tokenize

from tests.testutil import TimedTestCase as TestCase

_LIBRARY = Path(__file__).parent.parent / "stdlib"


class TestMergeIndexes(TestCase):
    def test_merged_file_indexes_equal_one_walk(self):
        files = []
        for path in sorted(_LIBRARY.rglob("*.yafl")):
            result = parse(tokenize(path.read_text(), str(path.relative_to(_LIBRARY))))
            self.assertFalse(result.errors, path)
            files.append(list(result.value))
        self.assertGreater(len(files), 1)

        merged = g.merge_indexes([g.index_statements(statements) for statements in files])
        whole = g.index_statements([statement for statements in files for statement in statements])
        for table in g.Statements.__slots__:
            with self.subTest(table=table):
                self.assertEqual(getattr(merged, table), getattr(whole, table))
