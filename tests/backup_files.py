"""Backup sets on disk, shaped like deploy/backup/cosmic-backup.sh writes them (for tests)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path


def make_set(directory: Path, when: datetime, *, skip: str | None = None, lie: bool = False) -> str:
    """Four files per set; ``skip`` leaves one out, ``lie`` makes the manifest's sizes wrong."""
    stem = f"cosmic-{when:%Y%m%dT%H%M%SZ}"
    files = []
    for suffix, size in (("dump.age", 9000), ("config.tar.age", 300)):
        (directory / f"{stem}.{suffix}").write_bytes(b"x" * size)
        files.append({"name": f"{stem}.{suffix}", "bytes": size + (1 if lie else 0)})
    (directory / f"{stem}.sha256").write_text("checksums\n")
    (directory / f"{stem}.manifest.json").write_text(json.dumps({"stem": stem, "files": files}))
    if skip:
        (directory / f"{stem}.{skip}").unlink()
    return stem


def record_drill(directory: Path, stem: str, when: datetime, result: str = "PASS") -> None:
    """One line, as scripts/drill-backups.sh appends it."""
    line = {"stem": stem, "drilled_at": when.isoformat(), "result": result, "checks": 10}
    with (directory / "restore-drills.jsonl").open("a") as f:
        f.write(json.dumps({**line, "where": "workstation"}) + "\n")


# S141e2: a set with real checksums over random bytes (the workstation's copy checks them; the
# off-site copy hashes them).
def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_set(directory: Path, stem: str, size: int = 5000) -> int:
    """A backup set as ``deploy/backup`` writes it (random bytes for the encrypted files)."""
    directory.mkdir(parents=True, exist_ok=True)
    dump, config = os.urandom(size), os.urandom(300)
    (directory / f"{stem}.dump.age").write_bytes(dump)
    (directory / f"{stem}.config.tar.age").write_bytes(config)
    (directory / f"{stem}.sha256").write_text(
        f"{_sha(dump)}  {stem}.dump.age\n{_sha(config)}  {stem}.config.tar.age\n"
    )
    manifest = {
        "stem": stem,
        "files": [
            {"name": f"{stem}.dump.age", "bytes": len(dump), "sha256": _sha(dump)},
            {"name": f"{stem}.config.tar.age", "bytes": len(config), "sha256": _sha(config)},
        ],
    }
    (directory / f"{stem}.manifest.json").write_text(json.dumps(manifest))
    return sum(p.stat().st_size for p in directory.glob(f"{stem}.*"))
