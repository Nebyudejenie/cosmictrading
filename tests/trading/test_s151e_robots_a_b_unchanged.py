"""S151e (Robots C and D trade): what Robots A and B decide, record, say and send is unchanged.

``golden_s151e_robots_a_b.json`` holds their whole story (``robots_a_b_story``) as told by the code of
2f7114e (S151d), BEFORE S151e changed a line: through the real ``gold.sim_tick`` handler, each
chapter's decision rows, orders, approval packets, messages, statuses, commands to their bridges,
and every statement each ran up to its hand-off, in order. Never regenerate the file to make this
pass. (It was captured a second time, again on 2f7114e's own code, before this slice was committed:
the story now counts the risk policy's versions from its start, forgets the usual gap the robots
share before each chapter, and no longer hides the risk checks' codes.)"""

from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import trend_cd_step
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_4, BRIDGE_EXNESS_5
from cosmic.trading.mandates import Mandate
from tests.trading.robots_a_b_story import story
from tests.trading.test_hfm import Hfm
from tests.trading.test_robots_c_d_step import start_cd
from tests.trading.test_robots_on_exness import _exness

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


@pytest.mark.parametrize("fault", [False, True], ids=["trading", "raising"])
async def test_robots_a_and_b_are_the_same_beside_robots_c_and_d(
    settings: Settings,
    worker_db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: bool,
) -> None:
    """The same story with C and D started on their own demos: once they trade every signal beside
    A, once every step of theirs raises. Row for row, word for word, statement for statement."""
    runs = {}

    async def started(h: Hfm, world: dict[str, Any]) -> list[Mandate]:
        both = [await start_cd(h, settings, world["adapters"], key) for key in "CD"]
        runs.update({m.id: key for m, key in zip(both, "CD", strict=True)})
        return both

    raised: list[str] = []

    async def raises(_db: Any, d: trend_cd_step.Due, _now: Any) -> None:
        raised.append(d.p.label)
        raise RuntimeError(f"{d.p.label}'s step")

    if fault:
        monkeypatch.setattr(trend_cd_step, "decide", raises)
    more = {
        BRIDGE_EXNESS_4: _exness(44_440_004, D(10_000)),
        BRIDGE_EXNESS_5: _exness(55_550_005, D(10_000)),
    }
    told, _ = await story(settings, worker_db, tmp_path, monkeypatch, more=more, beside=started)
    same(told, tmp_path)
    async with worker_db.connect() as conn:
        d = gold_hfm_decisions.c
        rows = (
            await conn.execute(
                select(d.mandate_id, d.action, d.reasons)
                .where(d.mandate_id.in_(runs))
                .order_by(d.at)
            )
        ).all()
    did = {(runs[r.mandate_id], r.action) for r in rows}
    told_why = [(runs[r.mandate_id], r.action, r.reasons[-1][-200:]) for r in rows]
    if fault:
        assert set(raised) == {"Robot C", "Robot D"} and did == set()
    else:
        assert {("C", "PROPOSED"), ("D", "PROPOSED"), ("C", "EXIT"), ("D", "EXIT")} <= did, told_why
