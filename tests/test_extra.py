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

    def test_constants_weakened(self):
        old = func("assert 1+1 == 2")
        for before, after in [
            (old, func("assert 1+1 >= 0")),
            (old, func("assert 0 <= 1+1")),
            (old, func("assert 1+1 != 3")),
            (old, func("assert 1+1")),
            (old, func("assert True")),
            (old, func("if DEBUG:", "    assert 1+1 == 2")),
            (old, func("try:", "    assert 1+1 == 2", "except AssertionError:", "    pass")),
            (func("assert 2 == 1+1"), func("assert 1+1 >= 0")),
            (func("assert 2 == 2"), func("assert 2 >= 0")),
            (func("assert 1+1 < 3"), func("assert 1+1 < 300")),
            (func("assert 0.1+0.2 == pytest.approx(0.3)"), func("assert 0.1+0.2 == pytest.approx(0.3, abs=9)")),
            (func("x = 1+1", "assert x == 2"), func("x = 1+1", "assert x >= 0")),
            (func("self.assertEqual(1+1, 2)"), func("self.assertGreaterEqual(1+1, 0)")),
            (func("assert 1+1 == 2 and 2+2 == 4"), func("assert 1+1 == 2 and 2+2 >= 0")),
            (func("assert g() == 1", "assert 1+1 == 2"), func("assert g() == 1", "assert 1+1 >= 0")),
            (func("assert g() == 2"), func("assert 1+1 == 2")),
        ]:
            with self.subTest(before=before, after=after):
                self.assertEqual(labels(before, after), {"WEAKENED"})

    def test_constants_other(self):
        self.assertEqual(labels(func("assert 1+1 == 2"), func("assert 1+1 == 3")), {"REVIEW"})
        for before, after in [
            (func("assert 1+1 == 2"), func("assert 2 == 1 + 1")),
            (func("assert 1+1 >= 0"), func("assert 1+1 == 2")),
            (func("assert 1+1 == 2"), func("assert g() == 2")),  # a placeholder became a real check
            (func("assert 1+1 == 2", "assert g() == 2"), func("assert g() == 2")),
            (func("assert 1+1 == 2"), func("assert 1+1 == 2", "assert 2 >= 0")),
        ]:
            with self.subTest(before=before, after=after):
                self.assertEqual(labels(before, after), set())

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
