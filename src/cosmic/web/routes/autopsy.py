"""Trade autopsy (TA-1 to TA-3, ADR-063): the page with one card for every closed trade of a robot,
its one cause label and the facts behind it; the page of the signals that became no trade; and each
robot's week by cause. They only read."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, date, datetime, time
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from cosmic.identity.capabilities import Capability
from cosmic.reporting import (
    autopsy,
    autopsy_facts,
    autopsy_signals,
    autopsy_signals_facts,
    autopsy_week,
    race,
)
from cosmic.reporting.autopsy_facts import Robot
from cosmic.web.deps import authorize, state
from cosmic.web.views import render

router = APIRouter()

SHOWN = 20  # cards on one page
FIRST_WEEK = datetime(2025, 12, 29, tzinfo=UTC)  # no robot traded before 2026
Page = Annotated[int, Query(ge=1, le=1000)]
LETTERS = {r.name[-1]: r for r in autopsy_facts.ROBOTS}


def _chosen(robot: str) -> tuple[Collection[Robot], dict[str, Any]]:
    """The robots a page is about, and what both pages show of the choice."""
    letter = robot.strip().upper()
    found = LETTERS.get(letter)
    of = autopsy_facts.ROBOTS if found is None else [found]
    return of, {"letters": list(LETTERS), "chosen": "" if found is None else letter}


@router.get("/gold/autopsy", include_in_schema=False)
async def autopsy_page(request: Request, robot: str = "", page: Page = 1) -> Response:
    """The robots' closed trades, the newest first: all of them, or one robot's (``?robot=A``)."""
    principal = await authorize(request, Capability.READ_ACCOUNT)
    robots, choice = _chosen(robot)
    async with state(request).db.connect() as conn:
        trades, older = await autopsy_facts.closed(
            conn, robots, limit=SHOWN, offset=(page - 1) * SHOWN
        )
    return await render(
        request,
        "gold_autopsy.html",
        principal,
        cards=[(autopsy.judge(t), autopsy.told(t)) for t in trades],
        means=autopsy.MEANS,
        page=page,
        older=older,
        **choice,
    )


@router.get("/gold/autopsy/signals", include_in_schema=False)
async def signals_page(
    request: Request, robot: str = "", kind: str = "", page: Page = 1
) -> Response:
    """Their refused and missed signals, the newest first (``?kind=refused``: only those), and this
    week's numbers with the signals that have no card."""
    principal = await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    robots, choice = _chosen(robot)
    only = kind.strip().upper()
    only = only if only in autopsy_signals.MEANS else ""
    now = st.clock.now()
    monday = race.monday(now)
    async with st.db.connect() as conn:
        cards, older = await autopsy_signals_facts.cards(
            conn, robots, now=now, kind=only or None, limit=SHOWN, offset=(page - 1) * SHOWN
        )
        week = await autopsy_signals_facts.tally(conn, robots, monday, now)
    return await render(
        request,
        "gold_autopsy_signals.html",
        principal,
        cards=[(s, autopsy_signals.told(s)) for s in cards],
        means=autopsy_signals.MEANS,
        week=[
            (r.name, found, autopsy_signals.counted(found.others))
            for r in robots
            if (found := week.get(r.name)) is not None
        ],
        monday=monday,
        kind=only,
        page=page,
        older=older,
        **choice,
    )


def _week(of: str, this: datetime) -> datetime:
    """When the week that a date is in began: from the first one to this one; this one when it is
    no date."""
    try:
        began = race.monday(datetime.combine(date.fromisoformat(of.strip()), time(), UTC))
    except (ValueError, OverflowError):
        return this
    return min(max(began, FIRST_WEEK), this)


@router.get("/gold/autopsy/week", include_in_schema=False)
async def week_page(request: Request, of: str = "") -> Response:
    """Each robot's week by cause: this one, or the one a date is in (``?of=2026-12-21``)."""
    principal = await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    this = race.monday(st.clock.now())
    monday = _week(of, this)
    async with st.db.connect() as conn:
        found = await autopsy_week.read(conn, monday, monday + autopsy_week.LONG)
    weeks = [w for w in found if not w.empty]
    return await render(
        request,
        "gold_autopsy_week.html",
        principal,
        weeks=weeks,
        quiet=[w.robot for w in found if w.empty],
        labels=[x for x in autopsy.LABELS if any(x in w.labels for w in weeks)],
        monday=monday,
        before=None if monday == FIRST_WEEK else (monday - autopsy_week.LONG).date(),
        after=None if monday == this else (monday + autopsy_week.LONG).date(),
    )
