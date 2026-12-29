import json
import subprocess
import sys
import tempfile
import unittest

from test_entry_points import TOOL, STRONG, WEAK, commit, git, write


class JsonOutput(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        git(self.root, "init", "-q")

    def report(self, code, verdict, *args, data=None):
        p = subprocess.run([sys.executable, TOOL, "--json", *args], cwd=self.root,
                           stdin=subprocess.DEVNULL if data is None else None,
                           input=data, capture_output=True)
        self.assertEqual(p.returncode, code, p)
        result = json.loads(p.stdout)
        self.assertEqual(result["verdict"], verdict)
        return result

    def test_input(self):
        self.assertIn("no diff", self.report(2, "incomplete")["error"])
        self.assertTrue(self.report(2, "incomplete", data=b"invalid")["error"])
        self.assertTrue(self.report(2, "incomplete", "--base")["error"])
        self.assertEqual(self.report(0, "empty_input", data=b"")["files_checked"], 0)

    def test_partial_results(self):
        commit(self.root, STRONG)
        self.assertEqual(self.report(0, "pass", "--staged")["unchecked"], [])
        write(self.root, WEAK)
        result = self.report(1, "weakened", "--base", "HEAD")
        finding, = result["findings"]
        self.assertEqual(finding["path"], "test_x.py")
        self.assertEqual(finding["line"], 2)
        self.assertIn("WEAKENED", finding["label"])
        self.assertIn("==", finding["before"])
        self.assertIn(">=", finding["after"])
        write(self.root, {"test_bad.py": "def test_bad(:\n"})
        git(self.root, "add", "test_bad.py")
        for code, args in [(2, ["--staged"]), (1, ["--base", "HEAD"])]:
            partial = self.report(code, "incomplete", *args)
            self.assertEqual(partial["files_checked"], int(code == 1))
            self.assertEqual(partial["findings"], [finding] if code == 1 else [])
            bad, = partial["unchecked"]
            self.assertEqual(bad["path"], "test_bad.py")
            self.assertTrue(bad["reason"])
