"""The two ways in besides the command line: --staged (pre-commit) and the script in action.yml."""
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from score import TOOL, git, write

ROOT = os.path.dirname(TOOL)
STRONG = {"test_x.py": "def test_a():\n    assert g() == 1\n"}
WEAK = {"test_x.py": "def test_a():\n    assert g() >= 0\n"}
FINE = {"test_x.py": "def test_a():\n    assert g() == 1\n    assert g(2) == 4\n"}
BROKEN = {"test_x.py": "def test_a(:\n"}


def commit(root, files, message="c"):
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-qm", message, "--allow-empty")
    return git(root, "rev-parse", "HEAD").decode().strip()


class Staged(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        git(self.root, "init", "-q")

    def run_tool(self, *args):
        p = subprocess.run([sys.executable, TOOL, "--staged", *args], cwd=self.root,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode

    def test_exit_codes(self):
        write(self.root, STRONG)
        git(self.root, "add", "-A")
        self.assertEqual(self.run_tool(), 0)  # before the first commit
        commit(self.root, {})
        self.assertEqual(self.run_tool(), 0)  # nothing staged
        for files, code in ((WEAK, 1), (FINE, 0), (BROKEN, 2)):
            with self.subTest(files=files):
                write(self.root, files)
                git(self.root, "add", "-A")
                self.assertEqual(self.run_tool(), code)
        git(self.root, "rm", "-qf", "test_x.py")
        self.assertEqual(self.run_tool(), 1)
        self.assertEqual(self.run_tool("--base", "HEAD"), 2)

    def test_only_the_index_counts(self):
        commit(self.root, STRONG)
        write(self.root, WEAK)
        self.assertEqual(self.run_tool(), 0)  # weakened but not staged
        git(self.root, "add", "-A")
        write(self.root, STRONG)
        self.assertEqual(self.run_tool(), 1)  # staged, then undone in the working tree only


class StandardInput(unittest.TestCase):
    """Without options the diff comes from standard input. A missing one must not look like a pass."""
    def run_tool(self, *args, **kwargs):
        with tempfile.TemporaryDirectory() as root:
            git(root, "init", "-q")
            p = subprocess.run([sys.executable, TOOL, *args], cwd=root, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=60, **kwargs)
        return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")

    def assert_usage(self, result):
        code, out, err = result
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        for text in ("nothing was checked", "--base main", "--staged", "git diff | "):
            self.assertIn(text, err)

    def test_dev_null(self):
        self.assert_usage(self.run_tool(stdin=subprocess.DEVNULL))

    def test_terminal(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.assert_usage(self.run_tool(stdin=slave))

    def test_closed(self):
        self.assert_usage(self.run_tool(preexec_fn=lambda: os.close(0)))

    def test_empty_pipe_is_an_unchanged_tree(self):
        code, out, err = self.run_tool(input=b"")
        self.assertEqual(code, 0)
        self.assertEqual(out, "0 test file(s) compared: 0 weakened, 0 to review, 0 not checked\n")
        self.assertIn("nothing was checked", err)
        self.assertIn("--base main", err)

    def test_empty_file_is_silent(self):  # the action redirects a file
        with tempfile.TemporaryFile() as empty:
            code, out, err = self.run_tool(stdin=empty)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("0 test file(s) compared", out)

    def test_options_ignore_standard_input(self):
        for stdin in ({"stdin": subprocess.DEVNULL}, {"input": b""}):
            with self.subTest(stdin=stdin):
                code, _, err = self.run_tool("--staged", **stdin)
                self.assertEqual((code, err), (0, ""))

    def test_diff_without_tests_has_no_note(self):
        diff = b"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
        code, out, err = self.run_tool(input=diff)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("0 test file(s) compared", out)

    def test_silent_pipe_gets_a_hint(self):
        p = subprocess.Popen([sys.executable, TOOL], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        self.addCleanup(p.communicate)
        self.addCleanup(p.kill)
        self.assertIn(b"waiting for a git diff", p.stderr.readline())


def action_script():
    with open(os.path.join(ROOT, "action.yml"), encoding="utf-8") as f:
        return textwrap.dedent(f.read().split("run: |\n", 1)[1])


class Action(unittest.TestCase):
    """Runs the script the way GitHub does, against a merge commit like refs/pull/N/merge."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def pull_request(self, files, depth=0, checkout="merge", **env):
        origin, clone = os.path.join(self.tmp, "origin"), os.path.join(self.tmp, "clone")
        os.mkdir(origin)
        git(origin, "init", "-q")
        git(origin, "checkout", "-qb", "main")
        base_sha = commit(origin, dict(STRONG, **{"test_other.py": "def test_o():\n    assert o() == 1\n"}))
        git(origin, "checkout", "-qb", "pr")
        commit(origin, files)
        git(origin, "checkout", "-q", "main")  # the base moves on after the pull request was opened
        commit(origin, {"test_other.py": "def test_o():\n    assert o() >= 0\n"})
        git(origin, "checkout", "-qb", "merge")
        git(origin, "merge", "-q", "--no-ff", "-m", "merge\n\nparent of all", "pr")
        merge_sha = git(origin, "rev-parse", "HEAD").decode().strip()
        git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        git(self.tmp, "clone", "-q", *(["--depth", str(depth)] if depth else []), "-b", checkout,
            "file://" + origin, clone)
        self.summary = os.path.join(self.tmp, "summary.md")
        script = os.path.join(self.tmp, "step.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write(action_script())
        env = dict(os.environ, **{"WARN_ONLY": "false", "BASE_SHA": base_sha, "GITHUB_SHA": merge_sha,
                                  "GITHUB_EVENT_NAME": "pull_request", "GITHUB_ACTION_PATH": ROOT,
                                  "GITHUB_STEP_SUMMARY": self.summary, **env})
        p = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", script], cwd=clone, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        with open(self.summary, encoding="utf-8") as f:
            return p.returncode, p.stdout.decode("utf-8"), f.read()

    def test_weakened(self):
        code, log, summary = self.pull_request(WEAK)
        self.assertEqual(code, 1, log)
        self.assertIn("    test_x.py:2: WEAKENED", summary)
        self.assertNotIn("test_other.py", summary)  # changed on the base branch, not here

    def test_fine(self):
        self.assertEqual(self.pull_request(FINE)[0], 0)

    def test_no_difference(self):
        code, _, summary = self.pull_request({})
        self.assertEqual(code, 0)
        self.assertIn("0 test file(s) compared", summary)

    def test_shallow_fetches_the_base(self):
        code, log, summary = self.pull_request(WEAK, depth=1)
        self.assertEqual(code, 1, log)
        self.assertIn("WEAKENED", summary)

    def test_shallow_fine(self):
        self.assertEqual(self.pull_request(FINE, depth=1)[0], 0)

    def test_depth_2_needs_no_fetch(self):
        code, log, _ = self.pull_request(WEAK, depth=2, GIT_ALLOW_PROTOCOL="none")
        self.assertEqual(code, 1, log)

    def test_shallow_without_access(self):
        code, _, summary = self.pull_request(FINE, depth=1, GIT_ALLOW_PROTOCOL="none")
        self.assertEqual(code, 2)
        self.assertIn("fetch-depth: 2", summary)

    def test_pull_request_head(self):
        code, log, summary = self.pull_request(WEAK, checkout="pr")
        self.assertEqual(code, 1, log)
        self.assertNotIn("test_other.py", summary)

    def test_shallow_pull_request_head(self):
        self.assertEqual(self.pull_request(FINE, depth=1, checkout="pr")[0], 2)

    def test_not_checked(self):
        self.assertEqual(self.pull_request(BROKEN)[0], 2)

    def test_warn_only(self):
        code, log, summary = self.pull_request(WEAK, WARN_ONLY="true")
        self.assertEqual(code, 0)
        self.assertIn("::warning", log)
        self.assertIn("WEAKENED", summary)

    def test_wrong_setup_is_not_a_pass(self):
        self.assertEqual(self.pull_request(FINE, GITHUB_EVENT_NAME="push")[0], 2)

    def test_wrong_input(self):
        self.assertEqual(self.pull_request(FINE, WARN_ONLY="yes")[0], 2)

    def test_file_names_cannot_give_commands(self):
        name = "a\n::error::x/test_y.py"
        code, log, summary = self.pull_request({name: "def test_b(:\n"})
        self.assertEqual(code, 2)
        self.assertNotIn("\n::error::x", log)
        self.assertNotIn("\n::error::x", summary)

    def test_no_expression_in_the_script(self):
        self.assertIsNone(re.search(r"\$\{\{", action_script()))


if __name__ == "__main__":
    unittest.main()
