"""Edge cases found while building; not part of the frozen sets.

Run: python3 -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import test_weakening_check as twc


def labels(before, after):
    def tests(source):
        return twc.Module("test_x.py", source.encode()).tests.values()
    found = twc.compare_all(tests(before), tests(after), {"test_x.py": "test_x.py"})
    return {f.label.split("/")[0] for f in found}


def func(*lines, name="test_a"):
    return "def %s():\n" % name + "".join("    %s\n" % line for line in lines)


PARAMS = "@pytest.mark.parametrize('x', [%s])\ndef test_a(x):\n    assert g(x) == 1\n"
OLD = func("x = g()", "assert x == 1")


class Edges(unittest.TestCase):
    def test_weakened(self):
        two = func("assert g() == 1") + func("assert g(2) == 1", name="test_b")
        for before, after in [
            (two, two.replace("test_b", "test_a")),  # the second definition hides the first
            (OLD, func("x = 1", "assert x == 1")),
            (OLD, func("x = g()", "if not x:", "    return", "assert x == 1")),
            (OLD, func("x = g()", "assert (x == 1, 'message')")),
            (OLD, func("x = g()", "assert x == 1 or x == 2")),
            (OLD, func("x = g()", "if DEBUG:", "    assert x == 1")),
            (func("assert g() < 5"), func("assert g() < 50")),
            (OLD, "pytestmark = pytest.mark.skip\n" + OLD),
            (PARAMS % "1, 2", PARAMS % "1, pytest.param(2, marks=pytest.mark.xfail)"),
        ]:
            with self.subTest(after=after):
                self.assertEqual(labels(before, after), {"WEAKENED"})

    def test_review(self):
        self.assertEqual(labels(func("e = 10", "assert g() == e"), func("e = 9", "assert g() == e")), {"REVIEW"})
        self.assertEqual(labels(PARAMS % "1, 2", PARAMS % "1, 3"), {"REVIEW"})

    def test_quiet(self):
        skip = "@pytest.mark.skipif(OLD, reason='a')\n"
        for before, after in [
            (OLD, OLD + func("dict(a=1)", name="test_b")),
            (PARAMS % "1, 1, 2", PARAMS % "1, 2"),  # duplicate set removed
            (skip + OLD, "pytestmark = pytest.mark.skipif(OLD, reason='b')\n" + skip + OLD),
            (func("assert g() == dict(a=1)"), func("assert g() == {'a': 1}")),
            (OLD, "def check(v, n):\n    assert v == n\n" + func("check(g(), 1)")),
            (func("assert g(1) == 1") + func("assert g(2) == 4", name="test_b"),
             "@pytest.mark.parametrize('x, y', [(1, 1), (2, 4)])\ndef test_all(x, y):\n    assert g(x) == y\n"),
        ]:
            with self.subTest(after=after):
                self.assertEqual(labels(before, after), set())

    def test_bad_input_is_not_a_pass(self):
        for source in ("def (", "x = '\0'"):
            with self.assertRaises(twc.Unreadable):
                twc.Module("test_x.py", source)
        cut = b"diff --git a/test_x.py b/test_x.py\n--- a/test_x.py\n+++ b/test_x.py\n@@ -1,3 +1,3 @@\n a\n"
        _, bad, _ = twc.check(twc.parse_diff(cut), None)
        self.assertEqual(bad, [("test_x.py", "truncated diff")])


if __name__ == "__main__":
    unittest.main()
