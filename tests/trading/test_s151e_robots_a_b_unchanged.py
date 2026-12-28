"""S151e (Robots C and D trade): what Robots A and B decide, record, say and send is unchanged.

``golden_s151e_robots_a_b.json`` holds their whole story (``robots_a_b_story``) as told by the code of
2f7114e (S151d), BEFORE S151e changed a line: through the real ``gold.sim_tick`` handler, each
chapter's decision rows, orders, approval packets, messages, statuses, commands to their bridges,
and every statement each ran up to its hand-off, in order. Never regenerate the file to make this
pass."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from tests.trading.robots_a_b_story import story

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
GOLDEN = Path(__file__).parent / "golden_s151e_robots_a_b.json"
# what each chapter must be about: a chapter captured as something else would prove nothing
ABOUT = {
    "A: no signal": ("A:WAIT", ""),
    "B: a buy": ("B:PROPOSED", ""),
    "A: a buy": ("A:PROPOSED", "BUY"),
    "A: a signal while it holds one": ("A:WAIT", "holds one trade at a time"),
    "A: out after 24 hours": ("A:EXIT", "after 24 hours"),
    "A: a sell": ("A:PROPOSED", "SELL"),
    "B: a sell": ("B:PROPOSED", ""),
    "both: a news window": ("A:WAIT", "news window"),
    "both: paused": ("A:WAIT", "paused"),
    "A: refused by the risk checks": ("A:REFUSED", "refused"),
    "A: stopped for good": ("A:WAIT", "stopped for good"),
}


def same(told: dict[str, Any], tmp_path: Path) -> None:
    """The story as captured; what was told now is kept beside the test for a look."""
    (tmp_path / "told.json").write_text(json.dumps(told, indent=1, sort_keys=True))
    golden = json.loads(GOLDEN.read_text())
    assert list(told) == list(ABOUT) and set(told) == set(golden)
    for name, now in told.items():
        for part, value in golden[name].items():
            assert now[part] == value, f"{name}: {part} (all of it: {tmp_path / 'told.json'})"


def test_each_chapter_is_about_what_its_name_says() -> None:
    golden = json.loads(GOLDEN.read_text())
    assert golden.keys() == ABOUT.keys()
    for name, (decided, words) in ABOUT.items():
        assert decided in golden[name]["order"], name
        rows = [r for r in golden[name]["decisions"] if r["robot"] == decided[0]]
        assert rows and words in rows[-1]["reasons"][-1], name


async def test_robots_a_and_b_as_on_2f7114e(
    settings: Settings, worker_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    told, _ = await story(settings, worker_db, tmp_path, monkeypatch)
    same(told, tmp_path)
