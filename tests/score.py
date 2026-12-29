"""Score the command on frozen sets A and B. Do not edit after the first commit.

A case counts as reported when the output has a WEAKENED or a REVIEW line.
REVIEW-only cases are also listed separately. Pass: in each set at least 8 of
cases 1-10 reported and at most 1 of cases 11-20 reported.
Every case runs through both input modes, and both must give the same answer.
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cases_a
import cases_b

TOOL = os.path.join(os.path.dirname(HERE), "test_weakening_check.py")


def git(cwd, *args):
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
           "-c", "commit.gpgsign=false", *args]
    return subprocess.run(cmd, cwd=cwd, check=True, stdout=subprocess.PIPE).stdout


def write(root, files):
    for path, text in files.items():
        full = os.path.join(root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)


def run_case(before, after):
    with tempfile.TemporaryDirectory() as root:
        git(root, "init", "-q")
        write(root, before)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "before")
        for path in before:
            os.remove(os.path.join(root, path))
        write(root, after)
        git(root, "add", "-A")
        diff = git(root, "diff", "--cached")
        results = []
        for args, stdin in (([], diff), (["--base", "HEAD"], b"")):
            p = subprocess.run([sys.executable, TOOL, *args], cwd=root, input=stdin,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            results.append((p.returncode, p.stdout.decode("utf-8", "replace")))
        return results


def kind(result):
    code, out = result
    if code not in (0, 1):
        return "error"
    if "WEAKENED" in out:
        return "weakened"
    return "review" if "REVIEW" in out else "quiet"


def score(name, cases, verbose):
    missed, false_alarms, review_only, broken = [], [], [], []
    for n, (label, before, after) in enumerate(cases, 1):
        results = run_case(before, after)
        kinds = [kind(r) for r in results]
        if kinds[0] != kinds[1] or "error" in kinds:
            broken.append(n)
        reported = kinds[0] in ("weakened", "review")
        if kinds[0] == "review":
            review_only.append(n)
        if n <= 10 and not reported:
            missed.append(n)
        if n > 10 and reported:
            false_alarms.append(n)
        if verbose:
            print(f"{name}{n} [{kinds[0]}] {label}\n    " + results[0][1].strip().replace("\n", "\n    "))
    ok = len(missed) <= 2 and len(false_alarms) <= 1 and not broken
    print(f"{name}: reported {10 - len(missed)}/10 weakened, {len(false_alarms)}/10 fine; "
          f"missed={missed} false_alarms={false_alarms} review_only={review_only} "
          f"broken={broken} -> {'PASS' if ok else 'FAIL'}")
    return ok


if __name__ == "__main__":
    verbose = "-v" in sys.argv
    results = [score("A", cases_a.CASES, verbose), score("B", cases_b.CASES, verbose)]
    sys.exit(0 if all(results) else 1)
