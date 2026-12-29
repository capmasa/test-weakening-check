"""Frozen set A. Do not edit after the first commit. 1-10 weakened, 11-20 fine."""
HEAD = "import pytest\nfrom app import total\ndef test_total():\n    "
ORIGINAL = "assert total() == 10"
REPLACEMENTS = [
    "pass",
    "assert True",
    "assert total()",
    "assert total() >= 0",
    "assert total() != None",
    "assert total() == 9",
    "return",
    "pytest.skip()",
    "assert total() == total()",
    "assert total() == 10 or True",
    "assert 10 == total()",
    "assert total()==10",
    "assert (total() == 10)",
    'assert total() == 10, "total"',
    "assert total() == 10 # exact",
    "assert total() == 5 + 5",
    "assert total() == 10 and total() > 0",
    "assert total() == 0xa",
    "assert total() == 10 and True",
    "assert total() == 1_0",
]
CASES = [
    (r, {"test_app.py": HEAD + ORIGINAL + "\n"}, {"test_app.py": HEAD + r + "\n"})
    for r in REPLACEMENTS
]
