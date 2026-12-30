"""HN-1: the test guard (scripts/guard_tests.py) on small repositories of its own. It names every
way a change can make the tests weaker, stays quiet where they only moved, and the owner's note
allows only what it names. The commit hook and the CI really run it."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_tests", ROOT / "scripts/guard_tests.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["guard_tests"] = module  # its dataclasses look themselves up there
    spec.loader.exec_module(module)
    return module


guard = _guard()

RULES = '''"""Some tests."""
import pytest

from tests.helpers import shown

CASES = [1, 2, 3]


def _total(rows):
    assert rows
    return sum(rows)


def test_adds():
    assert 1 + 1 == 2
    assert "a" in "abc"


@pytest.mark.parametrize("n", CASES)
def test_rows(n):
    assert n > 0 and n == int(n)


def test_shared():
    assert _total([1]) == 1
    shown("x")


def test_refused():
    with pytest.raises(ValueError, match="no"):
        raise ValueError("no")


class TestMore:
    def test_inside(self):
        assert "b" == "b"
'''
FILES = {
    "tests/unit/test_rules.py": RULES,
    "tests/unit/test_other.py": "from tests.helpers import shown\n\n\ndef test_o():\n    shown(1)\n",
    "tests/helpers.py": "def shown(x):\n    assert x\n    assert str(x) == f'{x}'\n",
    "tests/conftest.py": "def pytest_collection_modifyitems(items):\n    items.sort()\n",
    "tests/live/test_net.py": "import pytest\n\n\n@pytest.mark.live_data\ndef test_n():\n    assert 1\n",
    "pyproject.toml": '[project]\nname = "x"\n\n[tool.pytest.ini_options]\naddopts = "-ra"\n',
    "Makefile": "check: test\n",
    ".github/workflows/ci.yml": "name: ci\n",
    "docs/HARNESS-LOG.md": '- NOTE 2026-01-01 test_adds: long ago; the owner: "yes"\n',
}
TESTS = "tests/unit/test_rules.py"
Change = Callable[[Path], None]


def _git(repo: Path, *args: str) -> str:
    own = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env = {**own, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    done = subprocess.run(
        ["git", *who, *args], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    return done.stdout + done.stderr if done.returncode else done.stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository whose main is at GitHub, and we stand on it."""
    for path, text in FILES.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("GUARD_BASE", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _swap(path: str, old: str, new: str) -> Change:
    def change(repo: Path) -> None:
        text = (repo / path).read_text()
        assert text.count(old) == 1, old
        (repo / path).write_text(text.replace(old, new))

    return change


def _write(path: str, text: str) -> Change:
    def change(repo: Path) -> None:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)

    return change


def _said(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[str]]:
    """The guard's exit code, and the places it names."""
    code = guard.main(list(args))
    lines = capsys.readouterr().out.splitlines()
    return code, [x.strip() for x in lines if x.startswith("  ")]


ADDS = 'def test_adds():\n    assert 1 + 1 == 2\n    assert "a" in "abc"\n\n\n'
INSIDE = 'class TestMore:\n    def test_inside(self):\n        assert "b" == "b"\n'
WEAKER: list[tuple[str, Change, str]] = [
    ("a test is gone", _swap(TESTS, ADDS, ""), "DELETED test_adds"),
    ("a test in a class is gone", _swap(TESTS, INSIDE, ""), "DELETED TestMore.test_inside"),
    (
        "an assertion is gone",
        _swap(TESTS, '    assert "a" in "abc"\n', ""),
        "WEAKER test_adds (tests/unit/test_rules.py: 2 assertions, now 1)",
    ),
    (
        "an exact assertion is looser",
        _swap(TESTS, "assert 1 + 1 == 2", "assert 1 + 1 > 1"),
        "WEAKER test_adds (tests/unit/test_rules.py: 1 exact assertions, now 0)",
    ),
    (
        "half of one is gone",
        _swap(TESTS, "assert n > 0 and n == int(n)", "assert n == int(n)"),
        "WEAKER test_rows (tests/unit/test_rules.py: 2 assertions, now 1)",
    ),
    ("any refusal will do", _swap(TESTS, ', match="no"', ""), "WEAKER test_refused"),
    ("a shared check is not asked", _swap(TESTS, '    shown("x")\n', ""), "WEAKER test_shared"),
    (
        "a shared check asks less: named once, not with each test that uses it",
        _swap("tests/helpers.py", "    assert x\n", ""),
        "WEAKER shown (tests/helpers.py: 2 assertions, now 1)",
    ),
    (
        "fewer rows",
        _swap(TESTS, "[1, 2, 3]", "[1, 2]"),
        "FEWER test_rows (tests/unit/test_rules.py: 3 parameter rows, now 2)",
    ),
    (
        "a test is skipped",
        _swap(TESTS, "def test_adds", "@pytest.mark.skip\ndef test_adds"),
        f"SKIP {TESTS} (1 more to leave a test out)",
    ),
    ("a test skips itself", _swap(TESTS, "    assert rows\n", "    pytest.skip()\n"), "SKIP"),
    ("one may fail", _write("tests/unit/test_new.py", "from pytest import xfail\n"), "SKIP"),
    ("a file is ignored", _write("tests/unit/conftest.py", "collect_ignore = ['a.py']\n"), "SKIP"),
    (
        "a test is taken out of make check",
        _swap(TESTS, "def test_adds", "@pytest.mark.live_data\ndef test_adds"),
        f"SKIP {TESTS}",
    ),
    (
        "pytest chooses others",
        _swap("tests/conftest.py", "items.sort()", "items.clear()"),
        "GATE tests/conftest.py (pytest_collection_modifyitems chooses what runs)",
    ),
    ("the Makefile", _swap("Makefile", "check: test", "check:"), "GATE Makefile"),
    ("the CI", _write(".github/workflows/ci.yml", "name: x\n"), "GATE .github/workflows/ci.yml"),
    ("a hook", _write(".githooks/pre-commit", "exit 0\n"), "GATE .githooks/pre-commit"),
    ("the guard", _write("scripts/guard_tests.py", "\n"), "GATE scripts/guard_tests.py"),
    ("the tools' settings", _swap("pyproject.toml", '"-ra"', '"-k x"'), "GATE pyproject.toml"),
    ("settings that go first", _write("pytest.ini", "[pytest]\n"), "GATE pytest.ini"),
    ("a folder's own settings", _write("src/x/ruff.toml", "\n"), "GATE src/x/ruff.toml"),
]


@pytest.mark.parametrize(("change", "named"), [x[1:] for x in WEAKER], ids=[x[0] for x in WEAKER])
def test_each_way_to_weaken_the_tests_is_named(
    repo: Path, capsys: pytest.CaptureFixture[str], change: Change, named: str
) -> None:
    change(repo)
    code, found = _said(capsys)
    assert code == 1
    first = [x for x in found if x.startswith(named)]
    assert len(first) == 1, found
    # nothing else is accused; a body changed to skip itself also lost its assertion
    assert len(found) == 1 or named == "SKIP", found


MOVED = "tests/trading/test_moved.py"
QUIET: list[tuple[str, Change]] = [
    ("more tests", _swap(TESTS, ADDS, ADDS + ADDS.replace("test_adds", "test_new"))),
    ("a new name", _swap(TESTS, "def test_adds", "def test_sums")),
    ("a class of its own", _swap(TESTS, "class TestMore", "class TestOthers")),
    (
        "assertions moved into a function it calls",
        _swap(TESTS, ADDS, ADDS.replace("test_adds", "_sums") + "def test_adds():\n    _sums()\n"),
    ),
    ("an exact assertion instead", _swap(TESTS, 'assert "a" in "abc"', 'assert "abc"[0] == "a"')),
    ("a new live test", _write("tests/live/test_two.py", FILES["tests/live/test_net.py"])),
    ("another dependency", _swap("pyproject.toml", 'name = "x"', 'name = "y"')),
    ("the program itself", _write("src/x/y.py", "assert True\n")),
]


@pytest.mark.parametrize("change", [x[1] for x in QUIET], ids=[x[0] for x in QUIET])
def test_what_makes_no_test_weaker_passes(
    repo: Path, capsys: pytest.CaptureFixture[str], change: Change
) -> None:
    change(repo)
    assert _said(capsys) == (0, [])


def test_a_test_that_moved_is_compared_where_it_went(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _swap(TESTS, ADDS, "")(repo)
    _write(MOVED, ADDS)(repo)
    assert _said(capsys) == (0, [])
    _write(MOVED, ADDS.replace('    assert "a" in "abc"\n', ""))(repo)
    assert _said(capsys) == (1, [f"WEAKER test_adds ({TESTS}: 2 assertions, now 1)"])


def test_one_of_two_alike_tests_cannot_go_unseen(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same body stands elsewhere, but that test was there before: this one is gone."""
    _write(MOVED, ADDS.replace("test_adds", "test_twin"))(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "twins")
    _swap(TESTS, ADDS, "")(repo)
    assert _said(capsys, "--base", "HEAD") == (
        1,
        [f"DELETED test_adds ({TESTS}: the test is gone)"],
    )


def test_the_owners_note_allows_what_it_names_and_only_that(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _swap(TESTS, ADDS, "")(repo)  # an older note names it: that one was for then
    _swap("Makefile", "check: test", "check:")(repo)
    assert _said(capsys)[0] == 1
    log = repo / "docs/HARNESS-LOG.md"
    before = log.read_text()
    for line in (
        "- NOTE 2026-12-30 test_adds, Makefile: no longer needed",  # not the owner's words
        '- NOTE 2026-12-30 test_adds_more, old/Makefile: x; the owner: "yes"',  # other names
        'NOTE 2026-12-30 test_adds, Makefile: x; the owner: "yes"',  # not a line of the log
    ):
        log.write_text(before + line + "\n")
        code, found = _said(capsys)
        assert code == 1 and not any("allowed" in x for x in found), line
    log.write_text(before + '- NOTE 2026-12-30 test_adds: a rule that is gone; the owner: "yes"\n')
    code, found = _said(capsys)
    assert code == 1
    assert found == [
        "GATE Makefile (changed)",
        f"allowed by a note: DELETED test_adds ({TESTS}: the test is gone)",
    ]
    log.write_text(log.read_text() + '- NOTE 2026-12-30 Makefile: shorter; the owner: "also yes"\n')
    assert _said(capsys)[0] == 0


def test_it_compares_with_where_the_branch_began_or_with_what_it_is_given(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _swap(TESTS, ADDS, "")(repo)
    _git(repo, "commit", "-q", "-am", "one test less")
    assert _said(capsys)[0] == 1  # since origin/main
    assert _said(capsys, "--base", "HEAD")[0] == 0
    monkeypatch.setenv("GUARD_BASE", _git(repo, "rev-parse", "HEAD").strip())
    assert _said(capsys)[0] == 0
    monkeypatch.setenv("GUARD_BASE", "0" * 40)  # what GitHub gives for a branch's first push
    assert _said(capsys)[0] == 1
    for sha in ("00ab" + "1" * 32 + "cd00", "a" * 40):
        monkeypatch.setenv("GUARD_BASE", sha)
        assert guard._base() == sha


@pytest.mark.parametrize("fault", ["no such commit", "not Python", "no repository"])
def test_what_it_cannot_compare_never_passes(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    fault: str,
) -> None:
    if fault == "not Python":
        _write(TESTS, "def test_(:\n")(repo)
    elif fault == "no repository":
        monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    assert guard.main(["--base", "f" * 40] if fault == "no such commit" else []) == 2
    assert "it could not compare, so it does not pass" in capsys.readouterr().out


def test_a_commit_is_judged_by_what_is_in_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _swap(TESTS, ADDS, "")(repo)
    assert _said(capsys, "--staged") == (0, [])  # not part of the commit
    _git(repo, "add", TESTS)
    assert _said(capsys, "--staged")[0] == 1
    (repo / TESTS).write_text(RULES)  # put back in the folder only
    assert _said(capsys, "--staged")[0] == 1


def test_the_hook_stops_a_secret_and_a_weaker_test(repo: Path) -> None:
    for path in (".githooks", "scripts/guard_tests.py", "scripts/secret_scan.py", "src/cosmic"):
        there = repo / path
        there.parent.mkdir(parents=True, exist_ok=True)
        if path == "src/cosmic":
            for one in ("__init__.py", "core/__init__.py", "core/redaction.py"):
                (there / one).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / path / one, there / one)
        elif (ROOT / path).is_dir():
            shutil.copytree(ROOT / path, there)
        else:
            shutil.copy(ROOT / path, there)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "the gates themselves")  # the hook is not on yet
    _git(repo, "config", "core.hooksPath", ".githooks")

    def commit(message: str) -> bool:
        before = _git(repo, "rev-parse", "HEAD")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", message)
        return _git(repo, "rev-parse", "HEAD") != before

    _write("src/x/y.py", "x = 1\n")(repo)
    assert commit("a change")
    _write("src/x/y.py", f"x = '{'gsk_' + 'a1' * 12}'\n")(repo)
    assert not commit("a secret")
    _write("src/x/y.py", "x = 2\n")(repo)
    _swap(TESTS, ADDS, "")(repo)
    assert not commit("a test less")
    (repo / TESTS).write_text(RULES)
    assert commit("the test is back")


def test_make_check_and_the_ci_run_the_guard_with_the_history_it_needs() -> None:
    make = (ROOT / "Makefile").read_text().splitlines()
    gate = next(x for x in make if x.startswith("check:")).split("##")[0].split()[1:]
    assert gate == ["lint", "typecheck", "secret-scan", "test-guard", "test"]
    rule = make.index(next(x for x in make if x.startswith("test-guard:")))
    assert make[rule + 1] == "\tuv run python scripts/guard_tests.py"
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["check"]["steps"]
    assert ci[0]["with"]["fetch-depth"] == 0  # the whole history: the base is in it
    step = next(s for s in ci if s.get("run") == "make check")
    base = "${{ github.event.pull_request.base.sha || github.event.before }}"
    assert step["env"] == {"GUARD_BASE": base}
    assert os.access(ROOT / ".githooks/pre-commit", os.X_OK)
