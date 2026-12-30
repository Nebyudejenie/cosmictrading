"""Trade autopsy (TA-1, ADR-063): the page with one card for every closed trade of a robot, its one
cause label and the facts behind it. It only reads."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from cosmic.identity.capabilities import Capability
from cosmic.reporting import autopsy, autopsy_facts
from cosmic.web.deps import authorize, state
from cosmic.web.views import render

router = APIRouter()

SHOWN = 20  # cards on one page
Page = Annotated[int, Query(ge=1, le=1000)]


@router.get("/gold/autopsy", include_in_schema=False)
async def autopsy_page(request: Request, robot: str = "", page: Page = 1) -> Response:
    """The robots' closed trades, the newest first: all of them, or one robot's (``?robot=A``)."""
    principal = await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    letters = {r.name[-1]: r for r in autopsy_facts.ROBOTS}
    chosen = robot.strip().upper()
    robots = [letters[chosen]] if chosen in letters else autopsy_facts.ROBOTS
    async with st.db.connect() as conn:
        trades, older = await autopsy_facts.closed(
            conn, robots, limit=SHOWN, offset=(page - 1) * SHOWN
        )
    return await render(
        request,
        "gold_autopsy.html",
        principal,
        cards=[(autopsy.judge(t), autopsy.told(t)) for t in trades],
        means=autopsy.MEANS,
        letters=list(letters),
        chosen=chosen if chosen in letters else "",
        page=page,
        older=older,
    )
