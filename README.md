# test-weakening-check

AI coding agents sometimes weaken, delete or skip a failing test, then report "all tests pass" and CI stays green.
This command reads a git diff and reports existing Python tests (pytest, unittest) that the change made weaker. Python 3.9+, no dependencies.
It does not run your code, judge intent, fix anything or send anything; [what it misses](https://github.com/capmasa/test-weakening-check#what-it-cannot-do) is listed below.

```sh
uvx test-weakening-check --base main
```

Example output, after four tests in one file were changed:

```
test_app.py:6: WEAKENED/弱体化: test_total: assert total([4, 6]) == 10 -> assert total([4, 6]) >= 0 (replaced by a weaker check)
test_app.py:11: WEAKENED/弱体化: test_count: assert x == 10 -> assert x is not None (replaced by a weaker check)
test_app.py:15: REVIEW/要確認: test_tax: assert tax(100) == 8 -> assert tax(100) == 9 (expected value changed)
test_app.py:18: WEAKENED/弱体化: test_export: (not skipped) -> pytest.mark.skip (skip added)
1 test file(s) compared: 3 weakened, 1 to review, 0 not checked
```

It compares syntax trees of the test files before and after. It never runs or imports your code, uses no
network and has no config file. Besides Python, it only needs `git`.

## Use

Run it without installing, with [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/), or install it:

```sh
uvx test-weakening-check --base main
pipx run test-weakening-check --base main
pip install test-weakening-check
```

Run it inside the repository, with the same Python version as the project if possible
(`uvx --python 3.12 test-weakening-check`, for example):

```sh
git diff | test-weakening-check         # unstaged changes
test-weakening-check --staged           # staged changes
test-weakening-check --base main        # working tree (with untracked tests) against main
```

It is also a single file that works without a package manager:

```sh
curl -fsSLO https://raw.githubusercontent.com/capmasa/test-weakening-check/main/test_weakening_check.py
git diff | python3 test_weakening_check.py
```

A file that cannot be read is reported too, and is not a pass:

```
test_bad.py: NOT CHECKED/点検できず: cannot parse: invalid syntax (<unknown>, line 1)
```

| Exit code | Meaning |
|---|---|
| 0 | Nothing weakened. **`REVIEW` lines may still be printed: read them.** |
| 1 | At least one `WEAKENED` line (also when some files were not checked) |
| 2 | Nothing weakened was found, but something could not be checked, or no diff was given. This is not a pass. |

A changed expected value alone exits 0, because it is right when the specification changed. The tool
cannot tell which case it is. For removed code, the line number is that of the old file.

Without `--base` or `--staged`, the diff must come from standard input. If there is none (a terminal or
`/dev/null`), the command shows how to use it and exits 2. An empty pipe exits 0, because `git diff` prints
nothing when nothing changed, with a note on standard error that nothing was checked.

### pre-commit

Add this to `.pre-commit-config.yaml` ([pre-commit](https://pre-commit.com) 3.2 or later), then run
`pre-commit install`:

```yaml
repos:
  - repo: https://github.com/capmasa/test-weakening-check
    rev: v0.2.1
    hooks:
      - id: test-weakening-check
```

It checks the staged changes and stops the commit on exit codes 1 and 2. If a weakening is intended, skip it
once with `SKIP=test-weakening-check git commit`. `pre-commit run --all-files` finds nothing when nothing is
staged, so in CI use the action.

### GitHub Actions

```yaml
on: pull_request
permissions:
  contents: read
jobs:
  test-weakening-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 2  # the merge commit and the base it is compared with
      - uses: capmasa/test-weakening-check@v0.2.1
        with:
          warn-only: false  # true: report without failing the job, also for exit code 2
```

The result is in the job summary and the log. Only the `pull_request` event is supported. Nothing is sent
anywhere; with a shallower checkout, the action fetches the base commit from your own repository.

**For AI agents:** run it after every change that touches tests. For each `WEAKENED` or `REVIEW` line,
restore the check or tell the user what changed and why. Do not report a plain "tests pass".

## What it reports

- `WEAKENED`: test, check or parameter set removed; check that can never fail (`assert True`,
  `x == x`, `or True`, failure swallowed by `except`); weaker comparison, wider tolerance or exception;
  skip, xfail or early return added; check now under a new `if`
- `REVIEW`: expected value, exception, message or parameter set changed; check rewritten

Renames, moves between files, reformatting, split tests and simple helper functions are followed.

## What it cannot do

- It does not judge intent. Deleting a feature together with its tests is reported as `WEAKENED`.
- It misses weakening outside the checks: changed inputs, fixtures, `conftest.py`, mocks that replace the
  code under test, pytest/CI settings, special cases in the product code.
- It only looks at `test*.py` and `*_test.py`, and only at tests that already existed. A new test that
  checks nothing is not reported.
- It does not evaluate names: `timezone.utc` to `UTC` is a `REVIEW` even though both are equal.
- A test that is renamed and rewritten at once may be reported as removed.
- Helpers imported from other files, custom assertion libraries and `pytest_generate_tests` are not followed.
- A comparison of constants (`1 + 1 == 2`) is only compared with a check that also can never fail. Removing it
  from a test that stays is not reported.
- Syntax newer than the Python running the tool is `NOT CHECKED`. So are merge (`--cc`) diffs, and diffs
  whose full files are not in the current repository.

## Evaluation

In the [repository](https://github.com/capmasa/test-weakening-check), `python3 tests/score.py` (`-v` for details) runs two sets of 20 cases (1-10 weakened, 11-20 fine) that were
committed before the implementation. `python3 -m unittest discover -s tests` runs the edge cases
and the `--staged` and action tests.

| Set | Weakened, reported | Fine, reported by mistake |
|---|---|---|
| A: one-line replacements | 10/10 (9 `WEAKENED`, 1 `REVIEW`) | 0/10 |
| B: other shapes | 10/10 | 0/10 |
| Independent: 16 cases by another AI model, not used for tuning | 6/8 | 1/8 |

Sets A and B are small, and the same author wrote set B and the tool. Trust the independent row more
(`python3 tests/score_independent.py`). It missed a test that replaced the code under test with a stub and
one that dropped an injected error, and it wrongly reported two tests merged into one `parametrize`.

On the 100 most recent non-merge commits that touch test files in
[pydantic](https://github.com/pydantic/pydantic) (MIT, up to `9b7d695f1`), the first version printed 240
`WEAKENED` and 127 `REVIEW` lines; 14 of 20 sampled lines were right by eye. That run showed two causes of
false reports (duplicate parameter sets and repeated skip conditions), now fixed: 234 and 113 lines, 15 of 20
right. This second figure is on the same commits, so it is not an independent result. "Right" means the
described change really happened, not that it was a bad change: 205 of the 234 come from one commit that
removed old features. Missed weakenings were not counted. The slowest commit took about 8 seconds.

## Compared with other free tools

All 56 cases above, run on December 29, 2026 (any finding counts as reported):

| Tool | Weakened, reported | Fine, reported by mistake |
|---|---|---|
| test-weakening-check | 26/28 | 1/28 |
| [fakegreen](https://github.com/fitzyracing1/fakegreen) 0.1.1 | 13/28 | 4/28 |
| [test-integrity-guard](https://github.com/nikatose/test-integrity-guard) at `842f753`, red or yellow | 26/28 | 15/28 |
| test-integrity-guard, blocking (red) only | 8/28 | 0/28 |

40 of those 56 cases are sets A and B, chosen by us, which favours this tool. Both other tools do more: they
also cover JavaScript, CI files and agent hooks. If you need those, use them.

## About

Written and tested by an AI agent (Claude Code) for this account's owner. MIT License. Python tests only.
If it misses something or complains wrongly, please open an issue with the before and after of the test.
