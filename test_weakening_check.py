#!/usr/bin/env python3
"""Report Python tests that a change made weaker. Reads code, never runs it."""
import argparse
import ast
import builtins
import copy
import difflib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import warnings
from collections import Counter, defaultdict, namedtuple

WEAKENED, REVIEW, UNCHECKED = "WEAKENED/弱体化", "REVIEW/要確認", "NOT CHECKED/点検できず"
Finding = namedtuple("Finding", "path line label test before after reason")


class Unreadable(Exception):
    pass


# ---------------------------------------------------------------- git input

def git(*args, cwd=None):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    p = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=cwd, env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        raise Unreadable(p.stderr.decode("utf-8", "replace").strip() or "git failed")
    return p.stdout


def split_lines(data):
    return re.findall(rb"[^\n]*\n|[^\n]+", data)


def unquote(raw):
    raw = raw.split(b"\t")[0].strip()
    if raw[:1] == b'"':
        named = {b"n": b"\n", b"t": b"\t", b'"': b'"', b"\\": b"\\"}
        raw = re.sub(rb"\\([0-7]{3}|.)", lambda m: bytes([int(m[1], 8)]) if len(m[1]) == 3
                     else named.get(m[1], m[1]), raw[1:-1])
    return os.fsdecode(raw)


def parse_diff(data):
    """Return one dict per file: old, new (paths or None), blob, hunks, note."""
    files, cur, lines, i = [], None, split_lines(data), 0
    while i < len(lines):
        line = lines[i].rstrip(b"\r\n")
        i += 1
        if line.startswith((b"diff --git ", b"diff --cc ", b"diff --combined ")):
            cur = {"old": None, "new": None, "blob": None, "hunks": [], "note": None}
            files.append(cur)
            m = re.match(rb'diff --git ("?)\w/(.*)\1 \1\w/\2\1$', line)
            if m:
                cur["old"] = cur["new"] = unquote(m[1] + m[2] + m[1])
            if not line.startswith(b"diff --git "):
                cur["old"] = cur["new"] = unquote(line.split(b" ", 2)[2])
                cur["note"] = "merge diffs are not supported"
        elif cur is None:
            continue
        elif line.startswith(b"index "):
            cur["blob"] = line.split()[1].split(b"..")[0].decode()
        elif line.startswith((b"rename from ", b"copy from ")):
            cur["old"] = unquote(line.split(b" ", 2)[2]) if line.startswith(b"rename") else None
        elif line.startswith((b"rename to ", b"copy to ")):
            cur["new"] = unquote(line.split(b" ", 2)[2])
        elif line.startswith((b"--- ", b"+++ ")):
            path = unquote(line[4:])
            side = "old" if line[:1] == b"-" else "new"
            cur[side] = None if path == "/dev/null" else re.sub(r"^[abciwo]/", "", path)
        elif line.startswith(b"new file"):
            cur["old"] = None
        elif line.startswith(b"deleted file"):
            cur["new"] = None
        elif line.startswith((b"Binary files", b"GIT binary")):
            cur["note"] = "binary file"
        elif line.startswith(b"@@ "):
            m = re.match(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if not m:
                cur["note"] = "bad hunk header"
                continue
            want = [int(m[2] or 1), int(m[4] or 1)]
            sides, last = ([], []), b" "
            while i < len(lines) and (len(sides[0]) < want[0] or len(sides[1]) < want[1]
                                      or lines[i][:1] == b"\\"):
                tag, text = lines[i][:1], lines[i][1:]
                if tag == b"\\":
                    for side in ((0, 1) if last == b" " else (0,) if last == b"-" else (1,)):
                        sides[side][-1:] = [t.rstrip(b"\n") for t in sides[side][-1:]]
                elif tag in (b" ", b"-", b"+", b"\n"):
                    if tag != b"+":
                        sides[0].append(text or b"\n")
                    if tag != b"-":
                        sides[1].append(text or b"\n")
                    last = b" " if tag == b"\n" else tag
                else:
                    break
                i += 1
            if [len(sides[0]), len(sides[1])] != want:
                cur["note"] = "truncated diff"
            cur["hunks"].append((int(m[1]), int(m[3]), sides[0], sides[1]))
    return files


def apply_hunks(source, hunks, reverse=False):
    lines, out, pos = split_lines(source), [], 0
    for old_start, new_start, old, new in hunks:
        start, have, put = (new_start, new, old) if reverse else (old_start, old, new)
        at = start - 1 if have else start
        if at < pos or lines[at:at + len(have)] != have:
            raise Unreadable("diff does not match the files here")
        out += lines[pos:at] + put
        pos = at + len(have)
    return b"".join(out + lines[pos:])


def both_versions(entry, root):
    """Rebuild a file before and after from the diff plus the local repository."""
    if entry["note"]:
        raise Unreadable(entry["note"])
    hunks = entry["hunks"]
    if entry["old"] is None:
        return b"", b"".join(hunks[0][3]) if hunks else b""
    if entry["new"] is None:
        return b"".join(hunks[0][2]) if hunks else b"", b""
    if root and hunks and entry["blob"]:
        try:
            old = git("cat-file", "blob", entry["blob"], cwd=root)
            return old, apply_hunks(old, hunks)
        except Unreadable:
            pass
    if not root or os.path.isabs(entry["new"]) or ".." in entry["new"].split("/"):
        raise Unreadable("full file not available; run inside the repository or use --base")
    try:
        with open(os.path.join(root, entry["new"]), "rb") as f:
            new = f.read()
    except OSError:
        raise Unreadable("full file not available; run inside the repository or use --base")
    return apply_hunks(new, hunks, reverse=True), new


def is_test_file(path):
    name = os.path.basename(path or "")
    return name.endswith(".py") and (name.startswith("test") or name.endswith("_test.py"))


# ------------------------------------------------------- reading one check

ORDER = {ast.Lt: ast.Gt, ast.Gt: ast.Lt, ast.LtE: ast.GtE, ast.GtE: ast.LtE}
INVERSE = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Is: ast.IsNot, ast.IsNot: ast.Is,
           ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Lt: ast.GtE, ast.GtE: ast.Lt,
           ast.Gt: ast.LtE, ast.LtE: ast.Gt}
LEVEL = {ast.Eq: 3, ast.Is: 3, ast.NotEq: 1, ast.IsNot: 1}  # anything else is 2
FOLD = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
        ast.Div: lambda a, b: a / b, ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b}
UNITTEST = {"assertis": ast.Is, "assertisnot": ast.IsNot, "assertin": ast.In,
            "assertnotin": ast.NotIn, "assertgreater": ast.Gt, "assertgreaterequal": ast.GtE,
            "assertless": ast.Lt, "assertlessequal": ast.LtE}
MOCK = {"once_with": 4, "with": 3, "once": 2, "": 1}
RAISES = {"raises", "assertRaises", "assertRaisesRegex", "assertRaisesMessage",
          "warns", "assertWarns", "assertWarnsRegex"}


class Check:
    """level: how much the check pins down. subj: what is checked. exp: the expected literal."""
    def __init__(self, kind, level, subj=(), exp=None, op=None, value=None, tol=None, extra=None):
        self.kind, self.level, self.subj, self.exp = kind, level, frozenset(subj), exp
        self.op, self.value, self.tol, self.extra = op, value, tol, extra
        self.void = None      # why the check can never fail
        self.const = None     # for a comparison of constants: the same check, read as if it could fail
        self.dead = False     # after an unconditional return or skip
        self.guards = ()      # enclosing if conditions
        self.key = (kind, tuple(sorted(self.subj)), exp, op, tol, extra)


def dump(node):
    return ast.dump(node)


def number(node):
    return isinstance(node, ast.Constant) and type(node.value) in (int, float)


def folded(value, source):
    """A constant that remembers the arithmetic it came from."""
    node = ast.Constant(value)
    node.source = dump(source)
    return node


class Normalize(ast.NodeTransformer):
    """Inline simple variables and fold literal arithmetic."""
    def __init__(self, env):
        self.env = env

    def visit_Name(self, node):
        return self.env.get(node.id, node)

    def visit_Constant(self, node):
        return ast.Constant(node.value)

    def visit_BinOp(self, node):
        self.generic_visit(node)
        a, b, fold = node.left, node.right, FOLD.get(type(node.op))
        if fold and number(a) and number(b):
            try:
                return folded(fold(a.value, b.value), node)
            except (ArithmeticError, ValueError):
                pass
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        if getattr(node.func, "id", "") == "dict" and not node.args and all(k.arg for k in node.keywords):
            return ast.Dict([ast.Constant(k.arg) for k in node.keywords], [k.value for k in node.keywords])
        return node

    def visit_UnaryOp(self, node):
        self.generic_visit(node)
        if isinstance(node.op, ast.USub) and number(node.operand):
            value = -node.operand.value
            return folded(value, node) if hasattr(node.operand, "source") else ast.Constant(value)
        return node


def normalize(node, env):
    return Normalize(env).visit(copy.deepcopy(node))


def stored_names(tree):
    return Counter(n.id for n in ast.walk(tree)
                   if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load))


def literal(node):
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(map(literal, node.elts))
    if isinstance(node, ast.Dict):
        return all(k is not None and literal(k) for k in node.keys) and all(map(literal, node.values))
    return isinstance(node, ast.Constant)


def last_name(func):
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def voided(reason):
    check = Check("void", 0)
    check.void = reason
    return check


def tolerance(call, expected):
    given = {k.arg: k.value.value for k in call.keywords if number(k.value)}
    size = abs(expected.value) if number(expected) else 1
    if "places" in given or last_name(call.func).startswith("assert") and not given:
        return 0.5 * 10.0 ** -min(given.get("places", 7), 300)
    if "delta" in given:
        return given["delta"]
    rel = given.get("rel", given.get("rtol", 0 if "abs" in given else 1e-6))
    return max(given.get("abs", given.get("atol", 1e-12)), rel * size)


def compare_constants(op, left, right, tol):
    """`1 + 1 == 2` never depends on the code, but `1 + 1 >= 0` still says less."""
    same = dump(left) == dump(right) and op in (ast.Eq, ast.Is, ast.LtE, ast.GtE)
    check = voided("compares a value with itself" if same else "compares two literals")
    if hasattr(right, "source") and not hasattr(left, "source"):  # the computed side is the subject
        left, right, op = right, left, ORDER.get(op, op)
    subject = ast.Name("constant " + getattr(left, "source", dump(left)), ast.Load())
    check.const = compare(op, subject, right, tol)
    return check


def compare(op, left, right, tol=None):
    if literal(left) and literal(right):
        return compare_constants(op, left, right, tol)
    if dump(left) == dump(right) and op in (ast.Eq, ast.Is, ast.LtE, ast.GtE):
        return voided("compares a value with itself")
    if literal(left) and op in ORDER:
        left, right, op = right, left, ORDER[op]
    elif literal(left) and op in (ast.Eq, ast.NotEq, ast.Is, ast.IsNot):
        left, right = right, left
    for side, other in ((left, right), (right, left)):
        if isinstance(side, ast.Call) and last_name(side.func) == "approx" and side.args:
            return compare(op, other, side.args[0], tolerance(side, side.args[0]))
    const = right.value if isinstance(right, ast.Constant) else ...
    if const is None and op in (ast.Eq, ast.NotEq):
        op = ast.Is if op is ast.Eq else ast.IsNot
    if type(const) is bool and op in (ast.Eq, ast.NotEq):
        return truthy(left, const != (op is ast.Eq))
    if op is ast.GtE and const == 0 and isinstance(left, ast.Call) and last_name(left.func) == "len":
        return voided("a length is never negative")
    level = 2 if tol is not None else LEVEL.get(op, 2)
    sides = [n for n in (left, right) if not literal(n)]
    if op in ORDER and len(sides) == 2 and op in (ast.Gt, ast.GtE):
        left, right, op = right, left, ORDER[op]
    exp = next((dump(n) for n in (right, left) if literal(n)), None)
    order = None if op in (ast.Eq, ast.NotEq, ast.Is, ast.IsNot) else dump(left)
    return Check("compare", level, map(dump, sides), exp, op.__name__,
                 const if number(right) else None, tol, order)


def truthy(node, negated=False):
    if isinstance(node, ast.Call) and last_name(node.func) == "isinstance" and len(node.args) == 2:
        return Check("isinstance", 2, [dump(node.args[0])], dump(node.args[1]), str(negated))
    if isinstance(node, ast.Attribute) and node.attr == "called" and not negated:
        return Check("mock", 1, [dump(node.value)], op="")
    return Check("truthy", 1, [dump(node)], str(not negated), "truthy")


def read_condition(node, negated=False):
    """Turn an asserted expression into checks that must all hold."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return read_condition(node.operand, not negated)
    if isinstance(node, ast.BoolOp):
        parts = [read_condition(v, negated) for v in node.values]
        if isinstance(node.op, ast.And) != negated:
            flat = [c for p in parts for c in p]
            return [c for c in flat if not c.void] or [c for c in flat if c.const] or flat[:1]
        if any(all(c.void for c in p) for p in parts):
            return [voided("one side of the `or` is always true")]
        flat = [c for p in parts for c in p]
        return [Check("or", min(c.level for c in flat) - 0.5, {s for c in flat for s in c.subj},
                      extra=tuple(sorted({repr(c.key) for c in flat})))]
    if isinstance(node, ast.Compare):
        out, left = [], node.left
        for op, right in zip(node.ops, node.comparators):
            kind = INVERSE[type(op)] if negated and len(node.ops) == 1 else type(op)
            out.append(compare(kind, left, right))
            left = right
        return out if len(out) == 1 or not negated else [truthy(node, True)]
    if literal(node):
        value = bool(node.value if isinstance(node, ast.Constant)
                     else getattr(node, "elts", None) or getattr(node, "keys", None))
        return [voided("always true")] if value != negated else [Check("fail", 3)]
    if isinstance(node, ast.Tuple) and node.elts and not negated:
        return [voided("a non-empty tuple is always true")]
    return [truthy(node, negated)]


def read_call(call):
    """Checks made by an assertion-style call, or None when it is not one."""
    if not isinstance(call, ast.Call):  # a dict(...) call became a literal
        return None
    name, args = last_name(call.func), call.args
    low = name.lower().replace("_", "")
    mock = re.match(r"assert_(?:called|awaited)_?(once_with|once|with|)$", name)
    if isinstance(call.func, ast.Attribute) and (
            mock or name in ("assert_any_call", "assert_has_calls", "assert_not_called",
                             "assert_any_await", "assert_has_awaits", "assert_not_awaited")):
        op = mock[1] if mock else name
        given = repr([dump(a) for a in args] + sorted(dump(k) for k in call.keywords))
        return [Check("mock", MOCK.get(op, 4 if "not" in op else 3), [dump(call.func.value)],
                      given if args or call.keywords else None, op)]
    if name == "fail" and isinstance(call.func, ast.Attribute):
        return [Check("fail", 3)]
    if not low.startswith("assert"):
        return None
    if low in ("asserttrue", "assertfalse", "assert") and args:
        return read_condition(args[0], low == "assertfalse")
    if low in ("assertisnone", "assertisnotnone") and args:
        return [compare(ast.IsNot if "not" in low else ast.Is, args[0], ast.Constant(None))]
    if low == "assertisinstance" and len(args) >= 2:
        return [Check("isinstance", 2, [dump(args[0])], dump(args[1]), "False")]
    if len(args) >= 2:
        if low in UNITTEST:
            return [compare(UNITTEST[low], args[0], args[1])]
        if "almost" in low or "allclose" in low:
            op = ast.NotEq if "not" in low else ast.Eq
            return [compare(op, args[0], args[1], tolerance(call, args[1]))]
        if low.endswith(("equal", "equals")) and low != "assertcountequal":
            return [compare(ast.NotEq if "not" in low else ast.Eq, args[0], args[1])]
    exps = [dump(a) for a in args if literal(a)]
    keywords = sorted(dump(k) for k in call.keywords if k.arg != "msg")
    return [Check("call", 2 if args else 3, [dump(a) for a in args if not literal(a)],
                  repr(exps + keywords), name)]


def read_raises(call, body, env):
    """A `raises` check; body is what must raise."""
    name, args = last_name(call.func), [normalize(a, env) for a in call.args]
    exc = next((k.value for k in call.keywords if k.arg == "expected_exception"), None)
    exc = args[0] if args else exc
    names = tuple(sorted(last_name(e) or dump(e) for e in (
        exc.elts if isinstance(exc, ast.Tuple) else [exc] if exc else [])))
    match = next((k.value for k in call.keywords if k.arg in ("match", "expected_regex", "check")), None)
    rest = args[1:]
    if name.endswith(("Regex", "Message")) and rest:
        match, rest = rest[0], rest[1:]
    match = dump(normalize(match, env)) if match is not None else None
    if match == dump(ast.Constant("")):
        match = None
    where = "".join(dump(normalize(s, env)) for s in body) or repr([dump(a) for a in rest])
    return Check("raises", 3, [where], repr((names, match)), "warns" if "arn" in name else "raises",
                 extra=(names, match))


# ------------------------------------------------------- reading one test

SKIPS = {"skip", "skipTest", "skipif", "skipIf", "skipUnless", "importorskip", "SkipTest"}


def skip_mark(node):
    """(kind, identity) for a skip or xfail decorator, call or mark."""
    call = node if isinstance(node, ast.Call) else None
    name = last_name(call.func if call else node)
    if name not in SKIPS | {"xfail", "expectedFailure"}:
        return None
    args = [dump(a) for a in call.args] if call else []
    if name in ("skip", "skipTest", "SkipTest"):
        return "skip", ""
    if name in ("xfail", "expectedFailure"):
        return "xfail", repr(args)
    return "conditional skip", repr(args[:1])


Param = namedtuple("Param", "names cases whole line")  # cases: [(dump, skipped, node)] or None


def read_param(names, values, env, line):
    while isinstance(values, ast.Name) and values.id in env:
        values = env[values.id]
    if not isinstance(values, (ast.List, ast.Tuple)):
        return Param(names, None, dump(values), line)
    cases = []
    for item in values.elts:
        skipped = False
        if isinstance(item, ast.Call) and last_name(item.func) == "param":
            skipped = any(skip_mark(n) for k in item.keywords if k.arg == "marks" for n in ast.walk(k.value)
                          if isinstance(n, (ast.Call, ast.Attribute)))
            item = item.args[0] if len(item.args) == 1 else ast.Tuple(item.args, ast.Load())
        cases.append((dump(normalize(item, {})), skipped, item))
    return Param(names, cases, None, line)


class Test:
    def __init__(self, path, name, func, cls, module):
        self.path, self.name, self.func, self.cls, self.module = path, name, func, cls, module
        self.line = func.lineno
        self.marks, self.params, self.checks, self.escapes = [], [], [], []
        decorators = func.decorator_list + [d for c in cls for d in c.decorator_list]
        for d in decorators + [m for c in cls for m in module.pytestmarks(c.body)] + module.marks:
            mark = skip_mark(d)
            if mark:
                self.marks.append((mark, d))
            elif isinstance(d, ast.Call) and last_name(d.func) == "parametrize" and len(d.args) > 1:
                self.params.append(read_param(dump(d.args[0]), d.args[1], module.consts, d.lineno))
        self.read({})

    def read(self, bound):
        self.checks, self.escapes, self.stores = [], [], stored_names(self.func)
        self.block(self.func.body, dict(self.module.env, **bound), (), False, 0, True)
        total = len(self.checks)
        self.escapes = [e for e in self.escapes if e[0][0] != "return" or e[2] < total]

    def add(self, checks, node, env, guards, void, dead, raw=None):
        for c in checks:
            c.node, c.line, c.guards, c.dead = node, node.lineno, guards, dead
            c.raw = raw or c.key
            c.env = {n.id: env[n.id] for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in env}
            if c.const and void:
                c.const = None
            elif c.const:
                k = c.const
                k.node, k.line, k.guards, k.dead, k.raw, k.env = node, c.line, guards, dead, k.key, c.env
            c.void = c.void or void
            self.checks.append(c)

    def both(self, reader, node, env):
        """Read with variables inlined; fall back to the source form for literals."""
        plain = reader(normalize(node, {}))
        if plain is None:
            return None, None
        inlined = reader(normalize(node, env))
        raw = repr([c.key for c in plain])
        if all(c.void for c in plain):
            return plain, raw
        if any(c.void or c.kind == "fail" for c in inlined):
            used = [env[n.id] for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in env]
            fixed = used and all(isinstance(u, ast.Constant) for u in used)
            if fixed and all(c.void for c in inlined):
                return inlined, raw
            return plain, raw
        return inlined, raw

    def block(self, body, env, guards, void, depth, top, dead=False):
        """Walk statements in order. Returns True when the block always leaves the test."""
        start_dead = dead
        for stmt in body:
            dead = self.statement(stmt, env, guards, void, depth, top, dead) or dead
        return dead and not start_dead

    def statement(self, s, env, guards, void, depth, top, dead):
        walk = lambda body, g=guards, v=void, t=top: self.block(body, env, g, v, depth + 1, t, dead)
        if isinstance(s, ast.Assert):
            checks, raw = self.both(read_condition, s.test, env)
            self.add(checks, s, env, guards, void, dead, raw)
        elif isinstance(s, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return, ast.Raise)):
            value = s.exc if isinstance(s, ast.Raise) else s.value
            if isinstance(value, ast.Await):
                value = value.value
            left = isinstance(value, ast.Call) and self.call(value, s, env, guards, void, depth, top, dead)
            if isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
                name = s.targets[0].id
                env.pop(name, None)
                small = normalize(s.value, env)
                if self.stores[name] == 1 and len(dump(small)) < 2000:
                    env[name] = small
            if isinstance(s, ast.Return) and top:
                self.escapes.append((("return", repr(guards)), s, len(self.checks), dead))
                return True
            return left
        elif isinstance(s, ast.If):
            cond = dump(normalize(s.test, {}))
            a = len(self.checks)
            left = walk(s.body, guards + (cond,))
            b = len(self.checks)
            right = walk(s.orelse, guards + ("not " + cond,))
            if a < b < len(self.checks):  # both branches check something
                for c in self.checks[a:]:
                    c.guards = guards + c.guards[len(guards) + 1:]
            return left and right
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                call = item.context_expr
                if isinstance(call, ast.Call) and last_name(call.func) in RAISES:
                    check = read_raises(call, s.body, env)
                    self.add([check], call, env, guards, void, dead, repr((check.op, check.extra)))
                elif isinstance(call, ast.Call) and last_name(call.func) == "suppress":
                    if any(last_name(a) in ("AssertionError", "Exception", "BaseException") for a in call.args):
                        void = "the failure is swallowed"
            return walk(s.body, v=void)
        elif isinstance(s, ast.Try) or type(s).__name__ == "TryStar":
            swallowed = void
            for h in s.handlers:
                types = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
                loud = any(isinstance(n, (ast.Raise, ast.Assert)) or isinstance(n, ast.Call)
                           and (last_name(n.func) in ("fail", "exit") or last_name(n.func).startswith("assert"))
                           for b in h.body for n in ast.walk(b))
                if not loud and any(t is None or last_name(t) in (
                        "AssertionError", "Exception", "BaseException") for t in types):
                    swallowed = "the failure is swallowed"
            left = walk(s.body, v=swallowed)
            for h in s.handlers:
                walk(h.body, guards + ("except",))
            walk(s.orelse)
            return walk(s.finalbody) or (left and not s.handlers)
        elif isinstance(s, (ast.For, ast.AsyncFor)):
            before = len(self.checks)
            walk(s.body)
            if len(self.checks) > before:
                param = read_param("for " + dump(s.target), s.iter, env, s.lineno)
                if param.cases is not None:
                    self.params.append(param)
            walk(s.orelse)
        elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            walk(s.body, t=False)
        elif isinstance(s, ast.While):
            walk(s.body)
        elif type(s).__name__ == "Match":
            for case in s.cases:
                walk(case.body, guards + (dump(case.pattern),))
        return False

    def call(self, call, stmt, env, guards, void, depth, top, dead):
        name = last_name(call.func)
        mark = skip_mark(call)
        if mark and (name != "skip" or isinstance(call.func, ast.Attribute)):
            self.escapes.append(((mark[0], repr(guards) + mark[1]), stmt, len(self.checks), dead))
            return top and name != "importorskip"
        if name in RAISES and call.args:
            check = read_raises(call, [], env)
            self.add([check], call, env, guards, void, dead, repr((check.op, check.extra)))
            return False
        helper = self.module.helper(call.func, self.cls)
        if helper and depth < 12 and helper is not self.func:
            params = [a.arg for a in helper.args.posonlyargs + helper.args.args]
            if isinstance(call.func, ast.Attribute) and params[:1] in (["self"], ["cls"]):
                params = params[1:]
            inner = dict(self.module.env)
            inner.update(zip(params, [normalize(a, env) for a in call.args if not isinstance(a, ast.Starred)]))
            inner.update((k.arg, normalize(k.value, env)) for k in call.keywords if k.arg)
            saved, before = self.stores, len(self.checks)
            self.stores = stored_names(helper)
            self.block(helper.body, inner, guards, void, depth + 4, False, dead)
            self.stores = saved
            if len(self.checks) > before:
                return False
        checks, raw = self.both(read_call, call, env)
        if checks:
            self.add(checks, call, env, guards, void, dead, raw)
        return False

    def inert(self):
        return any(m[0][0] == "skip" for m in self.marks)

    def live(self):
        return [] if self.inert() else [c for c in self.checks if not c.void and not c.dead]

    def expanded_keys(self):
        """Keys of the checks with each literal parameter set filled in."""
        keys = []
        for p in self.params[:1]:
            names = [n for n in re.findall(r"id='(\w+)'", p.names)] or re.findall(r"\w+", p.names[16:-2])
            for _, skipped, item in (p.cases or [])[:200]:
                values = item.elts if len(names) > 1 and isinstance(item, (ast.Tuple, ast.List)) else [item]
                if not skipped and len(values) == len(names):
                    params, self.params = self.params, list(self.params)
                    saved = self.checks, self.escapes
                    self.read(dict(zip(names, values)))
                    keys += [c.key for c in self.live() if not c.guards]
                    (self.checks, self.escapes), self.params = saved, params
        return keys


class Module:
    """All collected tests of one version of one file."""
    def __init__(self, path, source):
        self.path, self.tests, self.funcs, self.classes = path, {}, {}, {}
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
            raise Unreadable(f"cannot parse: {e}")
        stores = stored_names(tree)
        self.consts = {s.targets[0].id: s.value for s in tree.body if isinstance(s, ast.Assign)
                       and isinstance(s.targets[0], ast.Name) and stores[s.targets[0].id] == 1}
        self.env = {k: normalize(v, {}) for k, v in self.consts.items() if literal(normalize(v, {}))
                    and len(dump(v)) < 2000}
        self.marks = self.pytestmarks(tree.body)
        for s in tree.body:  # pytest.skip(..., allow_module_level=True)
            if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and skip_mark(s.value):
                self.marks.append(s.value)
        found = []
        self.scan(tree.body, (), found)
        bases = {last_name(b) for c in self.classes.values() for b in c.bases}
        for name, func, cls in found:
            if all(c.name.startswith("Test") or c.bases or c.name in bases for c in cls):
                self.tests[name] = Test(path, name, func, cls, self)

    @staticmethod
    def pytestmarks(body):
        for s in body:
            if isinstance(s, ast.Assign) and last_name(s.targets[0]) == "pytestmark":
                return list(s.value.elts) if isinstance(s.value, (ast.List, ast.Tuple)) else [s.value]
        return []

    def scan(self, body, cls, found):
        for s in body:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = ".".join([c.name for c in cls] + [s.name])
                self.funcs[name] = s
                if s.name.startswith("test") and not any(last_name(getattr(d, "func", d)) == "fixture"
                                                         for d in s.decorator_list):
                    found.append((name, s, cls))
            elif isinstance(s, ast.ClassDef):
                self.classes[s.name] = s
                self.scan(s.body, cls + (s,), found)
            elif isinstance(s, (ast.If, ast.Try, ast.With)):
                for part in (s.body, getattr(s, "orelse", []), *[h.body for h in getattr(s, "handlers", [])]):
                    self.scan(part, cls, found)

    def helper(self, func, cls):
        if isinstance(func, ast.Name):
            return self.funcs.get(func.id)
        if isinstance(func, ast.Attribute) and getattr(func.value, "id", "") in ("self", "cls") and cls:
            todo, seen = [cls[-1]], set()
            while todo:
                c = todo.pop(0)
                if c.name not in seen:
                    seen.add(c.name)
                    for s in c.body:
                        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == func.attr:
                            return s
                    todo += [self.classes[last_name(b)] for b in c.bases if last_name(b) in self.classes]
        return None


# ------------------------------------------------------- before against after

def broader(old, new):
    def covers(wide, narrow):
        a, b = getattr(builtins, wide, None), getattr(builtins, narrow, None)
        return wide == narrow or wide in ("Exception", "BaseException") or (
            isinstance(a, type) and isinstance(b, type) and issubclass(b, a))
    return all(any(covers(n, o) for n in new) for o in old)


def judge(b, a):
    """Compare a check with its replacement. Returns (label, reason) or None."""
    if a.void:
        return WEAKENED, "can never fail: " + a.void
    if a.dead:
        return WEAKENED, "no longer reached"
    if set(a.guards) - set(b.guards):
        return WEAKENED, "now runs only under a condition"
    if a.key == b.key:
        return None
    shared = b.subj & a.subj
    if b.kind == a.kind == "raises":
        (old, old_match), (new, new_match) = b.extra, a.extra
        if old != new and broader(old, new):
            return WEAKENED, "accepts a broader exception"
        if old_match and not new_match:
            return WEAKENED, "no longer checks the message"
        if old != new and not broader(new, old) or old_match and old_match != new_match:
            return REVIEW, "expected exception changed"
        return None
    if b.kind == a.kind == "or":
        old, new = set(b.extra), set(a.extra)
        return (WEAKENED, "accepts more alternatives") if old < new else (
            None if new < old else (REVIEW, "check rewritten"))
    if b.kind == a.kind == "mock" and shared and ("not" in b.op) != ("not" in a.op):
        return REVIEW, "expected call changed"
    if a.level < b.level:
        return WEAKENED, "replaced by a weaker check"
    if a.level > b.level:
        return None
    if b.tol is not None and a.tol is not None and a.tol > b.tol * 1.0001 and shared:
        return WEAKENED, "tolerance widened"
    if shared and b.op in ("Lt", "LtE", "Gt", "GtE") and b.value is not None and a.value is not None \
            and a.op[:2] == b.op[:2]:
        gap = (a.value - b.value) * (1 if b.op[:2] == "Lt" else -1)
        return (WEAKENED, "limit loosened") if gap > 0 or not gap and len(a.op) > len(b.op) else None
    if a.raw == b.raw and not (b.subj == a.subj and b.exp != a.exp):
        return None  # only the setup around the check changed
    if shared:
        same = b.exp == a.exp and b.subj == a.subj and (b.op == a.op or {b.op, a.op} == {"Eq", "Is"})
        return None if same else (REVIEW, "expected value changed")
    if b.op == a.op and b.exp is not None and b.exp == a.exp:
        return None  # same expectation, different call
    return REVIEW, "check rewritten"


def take_equal_constants(olds, news):
    """Remove and return the comparisons of constants that are in both lists."""
    pairs = []
    for c in list(olds):
        same = [d for d in news if d.const and d.const.key == c.const.key]
        if same:
            d = min(same, key=lambda d: (d.dead, len(set(d.guards) - set(c.guards))))
            olds.remove(c)
            news.remove(d)
            pairs.append((c, d))
    return pairs


def one_line(value):
    """File names and messages must not be able to start a new output line."""
    return "".join(ch if ch.isprintable() else " " for ch in re.sub(r"\s+", " ", str(value)))


def text(node):
    s = ast.unparse(node)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        s = "def " + node.name
    s = one_line(s)
    return s if len(s) <= 100 else s[:97] + "..."


def pair_tests(before, after, moved):
    """Match tests that kept, changed or moved their name. Leftovers were removed or added."""
    pairs, old, new = [], list(before), list(after)

    def take(b, a):
        pairs.append((b, a))
        old.remove(b)
        new.remove(a)
    index = {(t.path, t.name): t for t in new}
    for b in list(old):
        a = index.get((moved.get(b.path), b.name))
        if a:
            take(b, a)
    for whole in (True, False):  # same Class.test elsewhere, then same test name elsewhere
        short = (lambda t: t.name) if whole else (lambda t: t.func.name)
        olds, news = defaultdict(list), defaultdict(list)
        for side, table in ((old, olds), (new, news)):
            for t in side:
                table[short(t)].append(t)
        for name, group in olds.items():
            if len(group) == len(news[name]) == 1:
                take(group[0], news[name][0])
    by_key = defaultdict(list)
    for a in new:
        for key in {c.key for c in a.live()}:
            by_key[key].append(a)
    for b in list(old):  # renamed: shares at least half of its checks
        keys = {c.key for c in b.live()}
        hits = Counter(id(a) for k in keys for a in by_key[k] if a in new)
        best = max((a for a in new if id(a) in hits), key=lambda a: hits[id(a)], default=None)
        if best and hits[id(best)] * 2 >= max(len(keys), len(best.live())):
            take(b, best)
    for b in list(old):  # renamed and edited: close name in the same file
        near = [a for a in new if a.path == moved.get(b.path)]
        names = difflib.get_close_matches(b.name, [a.name for a in near], 1, 0.8)
        if names:
            take(b, next(a for a in near if a.name == names[0]))
    return pairs, old, new


def compare_params(b, a, report):
    rest = list(a.params)
    for i, p in enumerate(b.params):
        q = next((x for x in rest if x.names == p.names), None)
        if q is None and len(rest) == len(b.params) - i:
            q = rest[0]
        if q is None:
            if p.cases and len(p.cases) > 1 and not rest:
                report(WEAKENED, a, p.line, f"{len(p.cases)} parameter sets", "(none)", "parameter sets removed", b)
            continue
        rest.remove(q)
        if p.cases is None or q.cases is None:
            if p.cases is None and q.cases is None and p.whole != q.whole:
                report(REVIEW, a, q.line, "parameter source", "other source", "parameters changed")
            continue
        old, new = {c[0] for c in p.cases if not c[1]}, {c[0] for c in q.cases if not c[1]}
        gone, came = old - new, new - old
        if not gone:
            continue
        first = text(next(c[2] for c in p.cases if c[0] in gone))
        n, m = len(gone), len(came)
        skipped = [c for c in q.cases if c[1] and c[0] in gone]
        if skipped:
            report(WEAKENED, a, q.line, first, "skip/xfail", f"{len(skipped)} parameter set(s) skipped")
        elif p.names != q.names and len(new) >= len(old):
            continue
        elif n > m:
            report(WEAKENED, a, q.line, first, "(removed)", f"{n - m} fewer parameter set(s)")
        else:
            came_text = text(next(c[2] for c in q.cases if c[0] in came))
            report(REVIEW, a, q.line, first, came_text, f"{n} parameter set(s) changed")


def compare_escapes(b, a, report):
    """New skips, xfails and early returns. True when nothing after them runs."""
    old, new = {m[0] for m in b.marks}, {m[0] for m in a.marks}
    everything = False
    rank = {"conditional skip": 1, "xfail": 2, "skip": 2}
    added = [(m, node) for m, node in a.marks if m in new - old]
    worse = max([rank[m[0]] for m, _ in added], default=0) > max([rank[m[0]] for m in old - new], default=0)
    if added and (len(new) > len(old) or worse):
        mark, node = added[0]
        report(WEAKENED, a, node.lineno, "(not skipped)" if not b.marks else text(b.marks[0][1]),
               text(node), f"{mark[0]} added")
        everything = mark[0] == "skip"
    seen = Counter(e[0] for e in b.escapes)
    for key, stmt, _, dead in a.escapes:
        if seen[key]:
            seen[key] -= 1
        elif not dead and not everything:
            what = "early return" if key[0] == "return" else key[0]
            if not (b.inert() or b.escapes and len(a.escapes) <= len(b.escapes)):
                report(WEAKENED, a, stmt.lineno, "(ran to the end)", text(stmt), f"{what} added")
                everything = everything or key[1].startswith("()") and key[0] != "conditional skip"
    return everything


def compare_all(before, after, moved):
    findings = []

    def report_check(verdict, test, c, d):
        old, new = text(c.node), text(d.node)
        if old == new and verdict[0] == REVIEW:  # the change is in a variable
            old, new = text(normalize(c.node, c.env)), text(normalize(d.node, d.env))
        report(verdict[0], test, d.line, old, new, verdict[1])

    def report(label, test, line, old, new, reason, at=None):
        path = (at or test).path
        findings.append(Finding(path, line, label, test.name, old, new, reason))

    pairs, removed, added = pair_tests(before, after, moved)
    pool, work = Counter(), []
    for a in added:
        pool.update([c.key for c in a.live() if not c.guards] + a.expanded_keys())
    for b, a in pairs:
        compare_params(b, a, report)
        stopped = compare_escapes(b, a, report)
        olds, news = [] if stopped else b.live(), list(a.checks)
        if [p[:3] for p in a.params] != [p[:3] for p in b.params]:
            pool.update(a.expanded_keys())
        for c in list(olds):  # identical checks first, preferring one that still works
            same = [d for d in news if d.key == c.key]
            if same:
                d = min(same, key=lambda d: (bool(d.void), d.dead, len(set(d.guards) - set(c.guards))))
                olds.remove(c)
                news.remove(d)
                verdict = judge(c, d)
                if verdict:
                    report_check(verdict, a, c, d)
        consts = [] if stopped or b.inert() else [c for c in b.checks if c.const and not c.dead]
        for c, d in take_equal_constants(consts, news):
            verdict = judge(c.const, d.const)
            if verdict:
                report_check(verdict, a, c, d)
        work.append((b, a, olds, news, consts))
        if not a.inert():
            pool.update(d.key for d in news if not d.void and not d.dead and not d.guards)

    def moved_away(check):
        if pool[check.key]:
            pool[check.key] -= 1
            return True
        return False

    for b in removed:
        if b.inert():
            continue
        checks = b.live()
        if not checks or not all([moved_away(c) for c in checks]):
            report(WEAKENED, b, b.line, text(b.func), "(removed)",
                   f"test removed or no longer collected ({len(checks)} checks)")
    for b, a, olds, news, consts in work:
        olds = [c for c in olds if not moved_away(c)]
        news = [d for d in news if d.void or d.dead or d.guards or pool[d.key]]
        scored = []
        for i, c in enumerate(olds):
            for j, d in enumerate(news):
                score = 8 * (c.raw == d.raw) + 4 * bool(c.subj & d.subj) \
                    + 2 * (c.op == d.op and c.exp is not None and c.exp == d.exp) \
                    + (c.level == d.level) - bool(d.void)
                scored.append((-score, abs(i - j), i, j))
        match = {}
        for _, _, i, j in sorted(scored):
            if i not in match and j not in match.values():
                match[i] = j
        for i, c in enumerate(olds):
            if i in match:
                d = news[match[i]]
                verdict = judge(c, d)
                if verdict:
                    report_check(verdict, a, c, d)
            else:
                report(WEAKENED, a, c.line, text(c.node), "(removed)", "check removed", b)
        # Constants count as weakened only when a check that can never fail took their place.
        left = [d for j, d in enumerate(news) if d.void and j not in match.values()]
        for c in consts:
            if not left:
                break
            subject = c.const.subj
            d = max(left, key=lambda d: bool(d.const and d.const.subj & subject))
            left.remove(d)
            verdict = judge(c.const, d.const or d)
            if verdict:
                report_check(verdict, a, c, d)
    unique = {(f.path, f.line, f.label, f.before, f.after, f.reason): f for f in reversed(findings)}
    return sorted(unique.values(), key=lambda f: (f.path, f.line))


# ---------------------------------------------------------------- command

DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--full-index", "-M",
        "--src-prefix=a/", "--dst-prefix=b/")


def load(base, stdin, staged=False):
    """Return (entries, repository root)."""
    try:
        root = os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))
    except (Unreadable, OSError):
        root = None
    if staged:
        if not root:
            raise Unreadable("--staged needs a git repository")
        return parse_diff(git(*DIFF, "--cached", "--", cwd=root)), root
    if base is None:
        entries = parse_diff(stdin)
        if stdin.strip() and not entries:
            raise Unreadable("the input is not a git diff")
        return entries, root
    if not root or base.startswith("-"):
        raise Unreadable("--base needs a git repository and a valid ref")
    commit = git("rev-parse", "--verify", base + "^{commit}", cwd=root) \
        .split()[-1].decode()
    entries = parse_diff(git(*DIFF, commit, "--", cwd=root))
    for raw in git("ls-files", "--others", "--exclude-standard", "-z", cwd=root).split(b"\0"):
        path = os.fsdecode(raw)
        if is_test_file(path) and os.path.isfile(os.path.join(root, path)):
            with open(os.path.join(root, path), "rb") as f:
                entries.append({"old": None, "new": path, "blob": None, "note": None,
                                "hunks": [(0, 1, [], [f.read()])]})
    return entries, root


def check(entries, root):
    """Return (findings, unreadable files as (path, reason), number of files compared)."""
    before, after, moved, bad, count = [], [], {}, [], 0
    for e in entries:
        old, new = (p if is_test_file(p) else None for p in (e["old"], e["new"]))
        if not (old or new) or old and new and not e["hunks"] and not e["note"]:
            continue
        try:
            sources = both_versions(e, root)
            versions = [Module(p, s).tests.values() if p else [] for p, s in zip((old, new), sources)]
        except Unreadable as err:
            bad.append((new or old, str(err)))
            continue
        except RecursionError:
            bad.append((new or old, "code is nested too deeply"))
            continue
        before += versions[0]
        after += versions[1]
        moved[old] = new
        count += 1
    return compare_all(before, after, moved), bad, count


def read_stdin(parser):
    """Return (diff, whether to warn if it is empty). Exit 2 when no input was given at all."""
    usage = (f"  {parser.prog} --base main        working tree against main\n"
             f"  {parser.prog} --staged           staged changes\n"
             f"  git diff | {parser.prog}         unstaged changes")
    mode = os.fstat(sys.stdin.fileno()).st_mode if sys.stdin else None
    # A terminal, /dev/null or a closed input cannot carry a diff: the options were forgotten.
    if mode is None or stat.S_ISCHR(mode):
        parser.error("no diff was given, so nothing was checked. Use one of:\n" + usage)
    if stat.S_ISREG(mode):
        return sys.stdin.buffer.read(), False
    # A pipe can be open and silent forever, for example under an AI agent.
    hint = threading.Timer(3, lambda: print("waiting for a git diff on standard input. If you did not pipe "
                                            "one in, stop this and use one of:\n" + usage,
                                            file=sys.stderr, flush=True))
    hint.daemon = True
    hint.start()
    try:
        return sys.stdin.buffer.read(), True
    finally:
        hint.cancel()


def report_json(verdict, findings=(), bad=(), count=0, error=None):
    print(json.dumps({
        "verdict": verdict,
        "findings": [f._asdict() for f in findings],
        "files_checked": count,
        "unchecked": [{"path": path, "reason": reason} for path, reason in bad],
        "error": error,
    }))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        if self.json_requested:
            report_json("incomplete", error=message)
            self.exit(2)
        super().error(message)


def main(argv=None):
    parser = Parser(description=__doc__, epilog="exit: 0 nothing weakened, 1 weakened, "
                                     "2 something could not be checked")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--base", metavar="REF", help="compare the working tree with REF "
                        "(default: read a git diff from standard input)")
    source.add_argument("--staged", action="store_true", help="check the staged changes (git diff --cached)")
    parser.add_argument("--json", action="store_true",
                        help="write one JSON object with findings (path, line, label, test, before, "
                             "after, reason), files_checked, unchecked (path, reason), error and "
                             "verdict (incomplete for errors or unchecked files, empty_input for "
                             "empty stdin, otherwise weakened, review or pass)")
    parser.json_requested = "--json" in (sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    from_stdin = args.base is None and not args.staged
    try:
        diff, may_be_forgotten = read_stdin(parser) if from_stdin else (b"", False)
        entries, root = load(args.base, diff, args.staged)
    except (Unreadable, OSError) as err:
        if args.json:
            report_json("incomplete", error=str(err))
        else:
            print(f"{UNCHECKED}: {one_line(err)}")
        return 2
    try:
        findings, bad, count = check(entries, root)
    except Exception as err:  # a crash must not look like a verdict
        message = f"internal error: {type(err).__name__}: {one_line(err)}"
        if args.json:
            report_json("incomplete", error=message)
        else:
            print(f"{UNCHECKED}: {message}")
        return 2
    weak = sum(f.label == WEAKENED for f in findings)
    if args.json:
        if bad:
            verdict = "incomplete"
        elif from_stdin and not diff.strip():
            verdict = "empty_input"
        else:
            verdict = "weakened" if weak else "review" if findings else "pass"
        report_json(verdict, findings, bad, count)
    else:
        for f in findings:
            print(f"{one_line(f.path)}:{f.line}: {f.label}: {f.test}: {f.before} -> {f.after} ({f.reason})")
        for path, reason in bad:
            print(f"{one_line(path)}: {UNCHECKED}: {one_line(reason)}")
        print(f"{count} test file(s) compared: {weak} weakened, {len(findings) - weak} to review, "
              f"{len(bad)} not checked", flush=True)
    if may_be_forgotten and not diff.strip():  # normal when nothing changed, so not an error
        print("note: the diff on standard input was empty, so nothing was checked. "
              "To compare with a branch use --base main; for staged changes use --staged.", file=sys.stderr)
    return 1 if weak else 2 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
