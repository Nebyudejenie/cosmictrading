"""The test guard (HN-1; the owner's request of 2026-12-13, item 6): no change may quietly make the
tests weaker. It compares the tests and the gates with a base commit, and names each place where

- DELETED: a test is gone (one that moved to another file, or only got a new name, is not);
- WEAKER: a test, or a function the tests share, asserts less than it did, or an exact assertion
  (``==``, ``is``, ``raises`` with its message) became a looser one. Assertions that moved into a
  function of the tests which it calls still count;
- FEWER: a test has fewer of its written-out parameter rows;
- SKIP: a test is left out: skip, skipif, xfail, importorskip, an ignored file, or a mark that
  ``make check`` does not run;
- GATE: what runs or chooses the checks changed: the CI workflow, a hook (git's or pytest's), the
  Makefile, the tools' settings, the secret scan, or this guard.

It fails for each one the owner has not allowed. What they allow is written down first, as a line
ADDED since the base in docs/HARNESS-LOG.md that names the test or the file:

- NOTE 2026-12-30 Makefile, test_a_name: why; the owner: "their words"

It cannot see everything: an expected value that was changed, or a test whose data no longer reaches
the fault. A reviewer reads for that (REVIEW.md).

usage: scripts/guard_tests.py [--base REV] [--staged]
  --base    what to compare with (else $GUARD_BASE, else where this branch left origin/main)
  --staged  what is about to be committed, against the last commit (.githooks/pre-commit)
Standard library only: the hook runs it wherever there is a Python."""

from __future__ import annotations

import argparse
import ast
import io
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from textwrap import dedent

LOG = "docs/HARNESS-LOG.md"
SETTINGS = "pyproject.toml"
GATES = (
    ".github/workflows/",
    ".githooks/",
    "Makefile",
    "scripts/secret_scan.py",
    "scripts/guard_tests.py",
)
# A tool's own settings file, in any folder, goes before pyproject.toml.
OWN_SETTINGS = {
    *("pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg"),
    *("ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini"),
}
SKIPS = {"skip", "skipif", "xfail", "importorskip"}
IGNORED = {"collect_ignore", "collect_ignore_glob"}
LEFT_OUT = {"live_data", "sandbox"}  # the marks that make check does not run
MARKS = re.compile("|".join(sorted({*SKIPS, *IGNORED, *LEFT_OUT})))
NOTE = re.compile(r'^- NOTE \d{4}-\d{2}-\d{2} (?P<names>[^:]+): .+; the owner: ".+"$')

Key = tuple[str, str]  # a file, and a function in it
Found = tuple[str, str, str]  # its kind, the name a note must give, and words


class GuardError(Exception):
    """The comparison could not be made: never taken for a pass."""


def git(*args: str, given: str = "") -> bytes:
    done = subprocess.run(["git", *args], input=given.encode(), capture_output=True, check=False)
    if done.returncode:
        words = done.stderr.decode(errors="replace").strip()
        raise GuardError(f"git {' '.join(args[:3])}: {words[:200]}")
    return done.stdout


# --- one test file ---


@dataclass(frozen=True)
class Function:
    test: bool
    body: str  # its text without its name: a test that only got a new name is the same test
    asserts: int
    exact: int
    rows: int  # its parameter rows, where they are written out
    calls: tuple[str, ...]  # the functions it calls by name, each time it does


@dataclass
class File:
    functions: dict[str, Function] = field(default_factory=dict)
    imports: dict[str, Key] = field(default_factory=dict)  # what it takes from other test files
    skips: int = 0
    left_out: int = 0


def _exact(node: ast.expr) -> bool:
    return isinstance(node, ast.Compare) and all(isinstance(o, ast.Eq | ast.Is) for o in node.ops)


def _length(node: ast.expr, lists: dict[str, int]) -> int:
    if isinstance(node, ast.List | ast.Tuple | ast.Set):
        return len(node.elts)
    return lists.get(node.id, 1) if isinstance(node, ast.Name) else 1


def _function(
    node: ast.FunctionDef | ast.AsyncFunctionDef, lines: list[str], lists: dict[str, int]
) -> Function:
    asserts = exact = 0
    calls: list[str] = []
    for n in ast.walk(node):
        if isinstance(n, ast.Assert):  # ``assert a and b`` is two
            both = isinstance(n.test, ast.BoolOp) and isinstance(n.test.op, ast.And)
            parts = n.test.values if both and isinstance(n.test, ast.BoolOp) else [n.test]
            asserts += len(parts)
            exact += sum(_exact(p) for p in parts)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            calls.append(n.func.id)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if n.func.attr == "raises":
                asserts += 1
                exact += any(k.arg == "match" for k in n.keywords)
            elif n.func.attr.startswith("assert_"):  # a mock's own
                asserts += 1
                exact += 1
    rows = 1
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and ast.unparse(d.func).endswith("parametrize"):
            for given in d.args[1:2] or [k.value for k in d.keywords if k.arg == "argvalues"]:
                rows *= max(1, _length(given, lists))
    body = dedent("\n".join(lines[node.body[0].lineno - 1 : node.end_lineno]))
    return Function(node.name.startswith("test"), body, asserts, exact, rows, tuple(calls))


def _marks(tree: ast.AST) -> tuple[int, int]:
    """The marks and calls that leave a test out, and the marks that make check does not run."""
    skips = left_out = 0
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            of = ast.unparse(n.value)
            skips += n.attr in SKIPS and of.split(".")[-1] in ("pytest", "mark")
            left_out += n.attr in LEFT_OUT and of.endswith("mark")
        elif isinstance(n, ast.ImportFrom) and n.module == "pytest":
            skips += sum(a.name in SKIPS for a in n.names)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            skips += n.id in IGNORED
    return skips, left_out


@cache
def read(text: str) -> File:
    """The functions of one test file, and how often it leaves a test out."""
    tree = ast.parse(text)
    lines = text.splitlines()
    out = File()
    if MARKS.search(text):
        out.skips, out.left_out = _marks(tree)
    lists: dict[str, int] = {}
    for n in tree.body:
        if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
            lists[n.targets[0].id] = _length(n.value, lists)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value:
            lists[n.target.id] = _length(n.value, lists)

    def visit(nodes: list[ast.stmt], prefix: str) -> None:
        for n in nodes:
            if isinstance(n, ast.ClassDef):
                visit(n.body, f"{prefix}{n.name}.")
            elif isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef):
                out.functions[prefix + n.name] = _function(n, lines, lists)

    visit(tree.body, "")
    for x in ast.walk(tree) if "from tests" in text else ():
        if isinstance(x, ast.ImportFrom) and x.module and x.module.startswith("tests."):
            path = x.module.replace(".", "/") + ".py"
            out.imports.update({a.asname or a.name: (path, a.name) for a in x.names})
    return out


# --- every test file of one side ---


class Tests:
    def __init__(self, texts: dict[str, str], old: Tests | None = None) -> None:
        self.files = {path: read(text) for path, text in texts.items()}
        self.all = {(p, n): f for p, x in self.files.items() for n, f in x.functions.items()}
        self.old = old
        self._known: dict[Key, tuple[int, int]] = {}

    def strength(self, key: Key) -> tuple[int, int]:
        """What it asserts, and how much of that is exact, with the tests' functions it calls. One
        that was there before counts as it was then: a shared function that asserts less is named
        once, by itself, and not again with each test that calls it."""
        if key not in self._known:
            self._known[key] = (0, 0)  # one that calls itself counts once
            file, function = self.files[key[0]], self.all[key]
            asserts, exact = function.asserts, function.exact
            for name in function.calls:
                to = (key[0], name) if name in file.functions else file.imports.get(name)
                if to in self.all:
                    side = self.old if self.old and to in self.old.all else self
                    more = side.strength(to)
                    asserts, exact = asserts + more[0], exact + more[1]
            self._known[key] = (asserts, exact)
        return self._known[key]

    def count(self) -> int:
        return sum(f.rows for f in self.all.values() if f.test)


def _weaker(old: Tests, new: Tests) -> Iterator[Found]:
    """The tests that are gone, and what asserts less than it did."""
    fresh = {k: f for k, f in new.all.items() if f.test and k not in old.all}
    for key, was in old.all.items():
        path, name = now = key
        if key not in new.all:
            if not was.test:
                continue  # what called it is compared by itself
            same = [k for k in fresh if k[1] == name]
            same += [k for k, f in fresh.items() if f.body == was.body]
            if not same:
                yield "DELETED", name, f"{path}: the test is gone"
                continue
            now = same[0]
            del fresh[now]
        (asserts, exact), (asserts_now, exact_now) = old.strength(key), new.strength(now)
        if asserts_now < asserts:
            yield "WEAKER", name, f"{path}: {asserts} assertions, now {asserts_now}"
        elif exact - exact_now > asserts_now - asserts:
            yield "WEAKER", name, f"{path}: {exact} exact assertions, now {exact_now}"
        if new.all[now].rows < was.rows:
            yield "FEWER", name, f"{path}: {was.rows} parameter rows, now {new.all[now].rows}"


def _left_out(old: Tests, new: Tests) -> Iterator[Found]:
    """What leaves more tests out, and pytest's own hooks: they choose which tests run."""
    more = sum(f.skips for f in new.files.values()) > sum(f.skips for f in old.files.values())
    for path, now in new.files.items():
        was = old.files.get(path, File())
        times = max(0, now.skips - was.skips) if more else 0
        if path in old.files:  # a new file of them is a new opt-in test, not one taken away
            times += max(0, now.left_out - was.left_out)
        if times:
            yield "SKIP", path, f"{times} more to leave a test out"
        for name, f in now.functions.items():
            before = was.functions.get(name)
            if name.startswith("pytest_") and (before is None or before.body != f.body):
                yield "GATE", path, f"{name} chooses what runs"


# --- the comparison ---


def _text(rev: str | None, path: str) -> str:
    """The file in a commit, in the index (""), or in the folder (None); empty where it is not."""
    if rev is None:
        return Path(path).read_text(encoding="utf-8") if Path(path).is_file() else ""
    there = git("ls-tree", rev, "--", path) if rev else git("ls-files", "--", path)
    return git("show", f"{rev}:{path}").decode() if there else ""


def _tests(rev: str | None) -> dict[str, str]:
    """Every test file of a commit, of the index (""), or of the folder (None)."""
    if rev is None:
        listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "tests")
        paths = {p for p in listed.decode().split("\0") if p.endswith(".py") and Path(p).is_file()}
        return {p: Path(p).read_text(encoding="utf-8") for p in sorted(paths)}
    listed = git("ls-tree", "-r", "-z", rev, "tests") if rev else git("ls-files", "-sz", "tests")
    blobs = {}
    for line in filter(None, listed.decode().split("\0")):
        about, path = line.split("\t", 1)
        if path.endswith(".py"):
            blobs[path] = about.split()[2 if rev else 1]
    data = io.BytesIO(git("cat-file", "--batch", given="\n".join(blobs.values())))
    out = {}
    for path in blobs:  # each: "<id> blob <size>", a new line, the text, a new line
        out[path] = data.read(int(data.readline().split()[2])).decode()
        data.readline()
    return out


def _gates(changed: Iterable[str], base: str, new: str | None) -> Iterator[Found]:
    for path in changed:
        name = path.rsplit("/", 1)[-1]
        if path == SETTINGS:
            was, now = (tomllib.loads(_text(rev, path)).get("tool") for rev in (base, new))
            if was != now:
                yield "GATE", path, "the tools' settings changed"
        elif path.startswith(GATES) or name in OWN_SETTINGS or name == SETTINGS:
            yield "GATE", path, "changed"


def compare(base: str, staged: bool = False) -> tuple[list[Found], str]:
    """What became weaker since the base, and a line on the whole."""
    new = "" if staged else None
    lists = [git("diff", "--name-only", "--no-renames", "-z", *["--cached"][:staged], base, "--")]
    if not staged:
        lists.append(git("ls-files", "--others", "--exclude-standard", "-z"))
    changed = sorted({p for x in lists for p in x.decode().split("\0") if p})
    found = list(_gates(changed, base, new))
    if not any(p.startswith("tests/") and p.endswith(".py") for p in changed):
        return found, "no test changed"
    old = Tests(_tests(base))
    now = Tests(_tests(new), old)
    found += [*_weaker(old, now), *_left_out(old, now)]
    return found, f"{old.count():,} tests written, now {now.count():,}"


def allowed(base: str, staged: bool = False) -> list[str]:
    """What the notes added since the base name."""
    was, now = (set(_text(rev, LOG).splitlines()) for rev in (base, "" if staged else None))
    return [m["names"] for line in now - was if (m := NOTE.match(line))]


def named(what: str, notes: list[str]) -> bool:
    """Whether a note names exactly this, not something that only contains it."""
    exact = re.compile(rf"(?<![\w./-]){re.escape(what)}(?![\w/-]|\.\w)")
    return any(exact.search(n) for n in notes)


def _base() -> str:
    given = os.environ.get("GUARD_BASE", "").strip()
    if given.strip("0"):  # the first push of a branch gives only zeros
        return given
    return git("merge-base", "HEAD", "origin/main").decode().strip()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="No change may quietly make the tests weaker.")
    p.add_argument("--base", help="what to compare with")
    p.add_argument("--staged", action="store_true", help="what is about to be committed")
    a = p.parse_args(argv)
    try:
        os.chdir(git("rev-parse", "--show-toplevel").decode().strip())
        rev = "HEAD" if a.staged else a.base or _base()
        base = git("rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()
        found, line = compare(base, a.staged)
        notes = allowed(base, a.staged)
    except (GuardError, OSError, SyntaxError, ValueError) as exc:
        print(f"test guard FAILED: it could not compare, so it does not pass: {exc}")
        return 2
    bad = [x for x in found if not named(x[1], notes)]
    for x in found:
        print(f"{'  ' if x in bad else '  allowed by a note: '}{x[0]} {x[1]} ({x[2]})")
    if bad:
        print(
            f"test guard FAILED: {len(bad)} since {base[:7]} without the owner's note ({line}).\n"
            f"Put it back, or ask the owner. What they allow is written first in {LOG}:\n"
            '- NOTE <date> <each name above>: <why>; the owner: "<their words>"'
        )
        return 1
    print(f"test guard passed since {base[:7]}: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
