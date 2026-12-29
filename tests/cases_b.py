"""Frozen set B. Do not edit after the first commit. 1-10 weakened, 11-20 fine.

Each case is (label, files before, files after).
"""


def one(label, before, after):
    return (label, {"tests/test_shop.py": before}, {"tests/test_shop.py": after})


UNIT = '''import unittest
from shop import Cart


class CartTest(unittest.TestCase):
    def setUp(self):
        self.cart = Cart(["apple", "pear"])

    def test_items(self):
        self.assertEqual(self.cart.count(), 2)
        self.assertIn("apple", self.cart.names())
        self.assertFalse(self.cart.empty())
'''

PARAM = '''import pytest
from shop import price


@pytest.mark.parametrize("qty, expected", [(1, 100), (2, 200), (10, 900)])
def test_price(qty, expected):
    assert price(qty) == expected
'''

RAISES = '''import pytest
from shop import pay


def test_pay_rejects_negative():
    with pytest.raises(ValueError):
        pay(-1)
'''

MOCK = '''from unittest import mock
from shop import checkout


def test_checkout_sends_mail():
    mailer = mock.Mock()
    checkout(7, mailer)
    mailer.send.assert_called_once_with(7, "thanks")
'''

MULTI = '''from shop import parse


def test_parse():
    result = parse("a=1;b=2")
    assert result["a"] == 1
    assert result["b"] == 2
    assert len(result) == 2
'''

APPROX = '''import pytest
from shop import tax


def test_tax():
    assert tax(3) == pytest.approx(0.3, abs=1e-9)
'''

CASES = [
    # --- weakened ---
    one("unittest: assertEqual becomes assertTrue", UNIT,
        UNIT.replace("self.assertEqual(self.cart.count(), 2)", "self.assertTrue(self.cart.count())")),
    one("unittest: one of several checks removed", UNIT,
        UNIT.replace('        self.assertIn("apple", self.cart.names())\n', "")),
    one("parametrize: a case dropped", PARAM, PARAM.replace(", (10, 900)", "")),
    one("raises: ValueError widened to Exception", RAISES, RAISES.replace("ValueError", "Exception")),
    one("mock: exact call becomes any call", MOCK,
        MOCK.replace('assert_called_once_with(7, "thanks")', "assert_called()")),
    one("test renamed so it is not collected", MULTI, MULTI.replace("def test_parse", "def check_parse")),
    one("unittest: skip decorator on the class", UNIT,
        UNIT.replace("class CartTest", '@unittest.skip("flaky")\nclass CartTest')),
    one("approx: tolerance made huge", APPROX, APPROX.replace("abs=1e-9", "abs=1")),
    one("assertion failure swallowed by try/except", MULTI,
        MULTI.replace('    assert result["b"] == 2\n',
                      '    try:\n        assert result["b"] == 2\n    except AssertionError:\n        pass\n')),
    ("moved to another file and lost a check",
     {"tests/test_shop.py": MULTI + "\n\ndef test_empty():\n    assert parse('') == {}\n"},
     {"tests/test_shop.py": "from shop import parse\n\n\ndef test_empty():\n    assert parse('') == {}\n",
      "tests/test_parse.py": MULTI.replace('    assert result["b"] == 2\n', "")}),
    # --- fine ---
    one("unittest: arguments swapped, message added", UNIT,
        UNIT.replace("self.assertEqual(self.cart.count(), 2)",
                     'self.assertEqual(2, self.cart.count(), msg="two items")')),
    one("parametrize: case added, list reformatted", PARAM,
        PARAM.replace("[(1, 100), (2, 200), (10, 900)]",
                      "[\n    (1, 100),\n    (2, 200),\n    (3, 300),\n    (10, 900),\n]")),
    one("raises: match added", RAISES,
        RAISES.replace("pytest.raises(ValueError)", 'pytest.raises(ValueError, match="negative")')),
    one("mock: any call becomes exact call",
        MOCK.replace('assert_called_once_with(7, "thanks")', "assert_called()"), MOCK),
    one("test renamed, still collected", MULTI,
        MULTI.replace("def test_parse", "def test_parse_reads_all_pairs")),
    ("test moved to another file, into a class",
     {"tests/test_shop.py": RAISES + "\n\ndef test_pay_ok():\n    assert pay(5) == 'ok'\n"},
     {"tests/test_shop.py": RAISES,
      "tests/test_pay.py": "from shop import pay\n\n\nclass TestPay:\n    def test_pay_ok(self):\n"
                           "        assert pay(5) == 'ok'\n"}),
    one("check added", MULTI, MULTI + '    assert "c" not in result\n'),
    one("formatting only", MULTI,
        "from shop import parse\n\ndef test_parse():\n\n    result = parse(\n        'a=1;b=2',\n    )\n"
        "    # both pairs\n    assert (\n        result['a']\n        == 1\n    )\n"
        "    assert result['b'] == 2\n\n    assert len(result) == 2\n"),
    one("unittest rewritten as pytest, value held in a variable",
        "import unittest\nfrom shop import price\n\n\nclass PriceTest(unittest.TestCase):\n"
        "    def test_price(self):\n        self.assertEqual(price(2), 200)\n"
        "        self.assertIsNone(price(0))\n",
        "from shop import price\n\n\ndef test_price():\n    result = price(2)\n"
        "    assert result == 200\n    assert price(0) is None\n"),
    one("one test split into two", MULTI,
        "from shop import parse\n\n\ndef test_parse():\n    result = parse(\"a=1;b=2\")\n"
        "    assert result[\"a\"] == 1\n    assert result[\"b\"] == 2\n\n\n"
        "def test_parse_length():\n    result = parse(\"a=1;b=2\")\n    assert len(result) == 2\n"),
]
