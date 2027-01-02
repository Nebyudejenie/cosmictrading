"""S141e2: the workstation's own backup copy (scripts/copy-backups-home.sh), run for real with a
stand-in ``ssh`` that runs the server's side in a local folder: the newest complete set is
copied and checked, kept 7 daily + 4 weekly + 3 monthly, and recorded on the server; a set
whose checksums do not match is never kept."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.backup_files import write_set

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/copy-backups-home.sh"
FAKE_SSH = """#!/bin/sh
# ssh [-o option]... host command: the command runs here, its input passed on
while [ "$1" = "-o" ]; do shift 2; done
shift
exec sh -c "$*"
"""


@pytest.fixture
def places(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    remote, home, bin_ = tmp_path / "server", tmp_path / "home", tmp_path / "bin"
    remote.mkdir()
    bin_.mkdir()
    (bin_ / "ssh").write_text(FAKE_SSH)
    (bin_ / "ssh").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_}:{os.environ['PATH']}",
        "COSMIC_SSH": "server",
        "COSMIC_REMOTE_BACKUPS": str(remote),
        "COSMIC_HOME_BACKUPS": str(home),
        "COSMIC_PYTHON": sys.executable,
    }
    return remote, home, env


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=120, check=False
    )


def test_the_newest_complete_set_is_copied_checked_kept_and_recorded(
    places: tuple[Path, Path, dict[str, str]],
) -> None:
    remote, home, env = places
    for day in range(1, 11):  # ten nightly sets
        write_set(remote, f"cosmic-202612{day:02d}T023000Z")
    (remote / "cosmic-20261211T023000Z.dump.age").write_bytes(b"being written")  # incomplete
    first = _run(env)
    assert first.returncode == 0, first.stderr
    assert "copied: cosmic-20261210T023000Z" in first.stdout
    copied = home / "cosmic-20261210T023000Z.dump.age"
    assert copied.read_bytes() == (remote / copied.name).read_bytes()
    assert oct(copied.stat().st_mode & 0o777) == "0o600"
    [line] = (remote / "home-copies.jsonl").read_text().splitlines()
    record = json.loads(line)
    assert record["stem"] == "cosmic-20261210T023000Z" and record["sets"] == 1
    assert record["where"] == "workstation" and record["bytes"] > 0
    again = _run(env)
    assert again.returncode == 0 and "already here: cosmic-20261210T023000Z" in again.stdout
    assert len((remote / "home-copies.jsonl").read_text().splitlines()) == 2


def test_the_copies_here_are_kept_seven_daily_four_weekly_three_monthly(
    places: tuple[Path, Path, dict[str, str]],
) -> None:
    remote, home, env = places
    for month, day in [(m, d) for m in (9, 10, 11) for d in (1, 15)] + [
        (12, d) for d in range(1, 21)
    ]:
        write_set(home, f"cosmic-2026{month:02d}{day:02d}T023000Z", size=10)
    write_set(remote, "cosmic-20261221T023000Z", size=10)
    done = _run(env)
    assert done.returncode == 0, done.stderr
    kept = sorted(p.name[7:15] for p in home.glob("*.manifest.json"))
    assert kept[-7:] == [f"202612{d}" for d in range(15, 22)]  # the last 7 days
    assert "20261101" in kept or "20261115" in kept  # a monthly one
    assert len(kept) <= 7 + 4 + 3
    assert json.loads((remote / "home-copies.jsonl").read_text())["sets"] == len(kept)


def test_a_copy_that_does_not_match_its_checksums_is_never_kept(
    places: tuple[Path, Path, dict[str, str]],
) -> None:
    remote, home, env = places
    write_set(remote, "cosmic-20261223T023000Z")
    dump = remote / "cosmic-20261223T023000Z.dump.age"
    whole = dump.read_bytes()
    dump.write_bytes(whole[:-1] + bytes([whole[-1] ^ 1]))  # never the byte it was: one is random
    failed = _run(env)
    assert failed.returncode == 1 and "does not match its checksums" in failed.stderr
    assert not list(home.glob("cosmic-*")) and not list(home.glob(".partial-*"))
    assert not (remote / "home-copies.jsonl").exists()


def test_a_set_dated_in_the_future_is_refused(
    places: tuple[Path, Path, dict[str, str]],
) -> None:
    """The review: a server not well (or not ours) could fill every kept slot here with sets
    from the future, and the real copies would be pruned."""
    remote, home, env = places
    write_set(remote, "cosmic-20261222T023000Z")
    write_set(remote, "cosmic-20991231T023000Z")
    done = _run(env)
    assert done.returncode == 0, done.stderr
    assert "refused: cosmic-20991231T023000Z is dated in the future" in done.stderr
    assert "copied: cosmic-20261222T023000Z" in done.stdout
    assert not list(home.glob("cosmic-2099*"))


def test_a_set_holding_a_link_is_never_kept(
    places: tuple[Path, Path, dict[str, str]], tmp_path: Path
) -> None:
    remote, home, env = places
    write_set(remote, "cosmic-20261222T023000Z")
    target = tmp_path / "elsewhere"
    target.write_text("not the backup's")
    target.chmod(0o644)
    config = remote / "cosmic-20261222T023000Z.config.tar.age"
    config.unlink()
    config.symlink_to(target)
    failed = _run(env)
    assert failed.returncode == 1 and "not a plain file" in failed.stderr
    assert oct(target.stat().st_mode & 0o777) == "0o644"  # untouched
    assert not list(home.glob("cosmic-*")) and not (remote / "home-copies.jsonl").exists()


def test_the_script_can_be_run_as_the_runbook_says() -> None:
    """S141e2's first copy in production failed with "Permission denied": the runbook and ADR-060
    run it as ``scripts/copy-backups-home.sh``, but it was committed without its executable mode
    (these tests run it through ``bash``, so they did not see it)."""
    assert os.access(SCRIPT, os.X_OK)
    assert (ROOT / "scripts/drill-backups.sh").stat().st_mode & 0o111
