"""/why (T2, the owner's request of 2026-12-25: "/why A (or B): the last decision in plain
words"): why a robot did or did not trade. Without a letter, each robot's last decision; with one,
also its last setups and what came of each."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.notify.telegram.screens import decisions, facts
from cosmic.notify.telegram.screens.common import Ask, Screen, Shown, your_time

SETUPS = 6


async def _all(conn: AsyncConnection, ask: Ask) -> Shown:
    lines = [f"❓ Why (no) trade · {your_time(ask.now)}"]
    for spec, n in await facts.each(conn, ask.now):
        lines.append("")
        if n is None:
            lines.append(facts.unread(spec))
            continue
        mark, doing = facts.state(n)
        lines.append(f"{mark} {spec.name}: {doing}")
        if n.run is not None:
            held = {h.intent_id for h in n.held}
            seen = await decisions.last(conn, (n.run.id,))
            lines.append(f"   {decisions.decided(seen, ask.now, held)}")
            if seen is None or seen.side not in decisions.SIDES:  # its last setup beside it
                for s in await decisions.setups(conn, n.runs, 1):
                    lines.append(f"   Last setup {decisions.line(s, ask.now, held)}")
    lines += ["", "Press a robot for its last setups."]
    return Shown("\n".join(lines))


async def build(ask: Ask) -> Shown:
    assert ask.conn is not None
    spec = facts.spec_of(ask.args)
    if spec is None:
        return await _all(ask.conn, ask)
    n = await facts.read(ask.conn, ask.now, spec)
    mark, doing = facts.state(n)
    lines = [f"❓ {spec.name} · {your_time(ask.now)}", f"{mark} {doing}"]
    held = {h.intent_id for h in n.held}
    if n.run is not None:
        seen = await decisions.last(ask.conn, (n.run.id,))
        lines.append(f"Its last decision: {decisions.decided(seen, ask.now, held)}")
    found = await decisions.setups(ask.conn, n.runs, SETUPS)
    lines.append("")
    if found:
        lines.append("Its last setups, the newest first:")
        lines += [f"• {decisions.line(s, ask.now, held)}" for s in found]
    else:
        lines.append("It has seen no setup yet.")
    return Shown("\n".join(lines))


WHY = Screen("why", "❓ Why (no) trade", "Understand", build, cache_seconds=15, by_robot=True)
