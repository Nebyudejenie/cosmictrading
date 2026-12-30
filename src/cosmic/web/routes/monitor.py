"""The Trade Monitor (TM-1, ADR-064): the page with every open trade of the robots, read again every
minute. It only reads."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import Response
from markupsafe import Markup

from cosmic.core.money import ZERO
from cosmic.identity.capabilities import Capability
from cosmic.reporting import monitor
from cosmic.reporting.autopsy import utc
from cosmic.reporting.monitor import Watched
from cosmic.web.charts import Mark, track
from cosmic.web.deps import authorize, state
from cosmic.web.views import render

router = APIRouter()
APART = Decimal("1.3")  # a target nearer than this many R hides the +1 R mark


def drawn(w: Watched) -> Markup | None:
    """The trade between its stop and its target; None when a level of it is not on record."""
    one, t = w.one_r, w.trade
    ends = w.r(w.made(t.stop)), w.r(w.made(t.take_profit))
    if one is None or t.entry is None or ends[0] is None or ends[1] is None:
        return None
    if not ends[0] < ZERO < ends[1]:
        return None  # a stop moved past the entry has its own picture in part 2, not this one
    ahead = t.entry + one if w.buy else t.entry - one
    marks = [
        Mark(float(ends[0]), "Stop", f"{t.stop:,.2f}"),
        Mark(0.0, "Entry", f"{t.entry:,.2f}"),
        *([Mark(1.0, "+1 R", f"{ahead:,.2f}")] if ends[1] >= APART else []),
        Mark(float(ends[1]), "Target", f"{t.take_profit:,.2f}"),
    ]
    now, worst, best = w.now_r, w.r(w.worst), w.r(w.best)
    said = "not known now" if now is None else f"now {now:+.2f} R"
    return track(
        marks,
        now=None if now is None else float(now),
        worst=None if worst is None else float(worst),
        best=None if best is None else float(best),
        label=f"{monitor.held_words(w)} between its stop and its target: {said}",
    )


@router.get("/gold/monitor", include_in_schema=False)
async def monitor_page(request: Request) -> Response:
    principal = await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    now = st.clock.now()
    async with st.db.connect() as conn:
        found, unread = await monitor.read(conn, now)
    return await render(
        request,
        "gold_monitor.html",
        principal,
        cards=[(w, drawn(w), monitor.told(w, utc)) for w in found],
        unread=unread,
        news=monitor.news_line(now, utc),
        pip=monitor.PIP,
    )
