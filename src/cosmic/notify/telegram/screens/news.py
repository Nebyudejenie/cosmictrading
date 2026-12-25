"""/news (T1, the owner's request of 2026-12-25): the next news windows, in the owner's time.

From the news guard's own calendar (``trading.news``, S141d), so it can never show another window
than the one the robots hold. It reads no database: free on every press."""

from __future__ import annotations

from cosmic.notify.telegram.screens.common import OWNER_ZONE, Ask, Screen, Shown, your_time
from cosmic.trading import news

SHOWN = 5


async def build(ask: Ask) -> Shown:
    now = ask.now
    lines = [
        "📅 News windows: no new robot trade in them (open trades keep their stop and target)."
    ]
    open_now = news.window_at(now)
    if open_now is not None:
        lines.append(
            f"NOW: {open_now.what}, no new trade until {open_now.end.astimezone(OWNER_ZONE):%H:%M} "
            "your time."
        )
    coming = [r for r in news.RELEASES if r.start > now][:SHOWN]
    if not news.known(now):
        lines.append(
            "The calendar ends here: every new robot trade waits until next year's dates are added."
        )
    elif not coming:
        lines.append("No window is left in the calendar.")
    for r in coming:
        lines.append(f"• {your_time(r.start)} to {r.end.astimezone(OWNER_ZONE):%H:%M}: {r.what}")
    if news.known(now) and news.ending(now):
        lines.append(
            f"The calendar is known to {news.KNOWN_UNTIL:%d %b %Y}; next year's dates are needed."
        )
    lines.append(f"Rule: {news.RULE}.")
    return Shown("\n".join(lines))


NEWS = Screen("news", "📅 News windows", "Understand", build, reads_db=False)
