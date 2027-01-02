"""An account locked after losing trades in a row (R08), said in words to the owner.

R08 refuses every new trade once the account's last trades lost as many times in a row as the
owner's risk policy allows; they kept that lock on 2026-12-21 and, for Robots C and D, on
2026-12-28. A trade that does not lose ends the count. A locked account opens none, so the lock
ends only when one still open then does not lose (Robot B may hold two at once), or when the owner
sets a higher limit.

Found on 2026-12-29: Robot B's demo had been locked since 2026-12-23 15:37 UTC, and its card, the
home page, /robots, System health and the morning report all still said RUNNING. What the owner
reads asks this module; no robot's decision does, and R08 alone locks."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.errors import ConflictError
from cosmic.db.schema_execution import post_trade_reviews, trade_intents
from cosmic.db.schema_trading import positions, risk_policies
from cosmic.notify.outbox import notify_owners
from cosmic.trading import context_builder
from cosmic.trading.accounts import get_account
from cosmic.trading.policy import active_policy


@dataclass(frozen=True)
class Locked:
    losses: int  # its losing trades in a row
    limit: int  # as many lock the account
    since: datetime | None  # when it was locked (``began``)
    key: str | None = None  # this lock's own name, so that it is told once
    holding: bool = False  # it still holds a trade, which ends the lock unless it loses too

    @property
    def state(self) -> str:
        """Beside its status: "RUNNING, locked after 10 losses in a row"."""
        return f"locked after {self.losses} losses in a row"

    @property
    def words(self) -> str:
        since = "" if self.since is None else f" since {self.since:%d %b %H:%M} UTC"
        unless = " unless its open trade wins" if self.holding else ""
        return (
            f"its account is locked{since}: {self.losses} losing trades in a row (your limit is "
            f"{self.limit}); it opens nothing more on this demo{unless}"
        )


def began(
    run: Sequence[tuple[uuid.UUID, datetime]],
    policies: Sequence[tuple[int, datetime, int | None]],
) -> tuple[datetime, str] | None:
    """When the lock began, and its own name: with the trade that reached the limit, or with the
    risk policy that set the limit at what was lost already. A policy that found the account
    locked begins nothing: a START of Robot C or D writes a new one, the same limit in it.

    ``run``: its losing trades in a row, the oldest first (their reviews). ``policies``: every
    version with its time and its limit, the newest first."""
    found: tuple[datetime, str] | None = None
    for version, at, limit in policies:
        if limit is None or len(run) < limit:
            break  # open under this one, still at its end
        trade, reached = run[limit - 1]
        if found is not None and reached >= found[0]:
            break  # still open when the next policy came
        if reached >= at:
            return reached, str(trade)
        found = at, f"policy {version}"
    return found


async def of(
    conn: AsyncConnection, account_id: uuid.UUID, rule: str | None = None
) -> Locked | None:
    """The account's lock now, by R08's own count and limit; None when it is open, or without a
    readable risk policy (every check then refuses, and says so itself). ``rule``: the rule its
    robot trades; None too while that rule's first START would begin the count again (GC-3: Gold's
    Clock on the demo the 1-minute rule's ten losses locked)."""
    if rule is not None and await context_builder.counts_afresh(conn, account_id, rule):
        return None
    try:
        _, policy = await active_policy(conn)
    except ConflictError:
        return None
    limit = policy.max_loss_streak
    _, losses = await context_builder.loss_history(conn, account_id)
    if losses < limit:  # nor by a count that began later (``fresh_count``)
        return None
    fresh = context_builder.fresh_count(await get_account(conn, account_id=account_id))
    if fresh:
        _, losses = await context_builder.loss_history(conn, account_id, fresh=True)
        if losses < limit:
            return None
    r, p = post_trade_reviews.c, risk_policies.c
    reviews = post_trade_reviews.join(trade_intents, trade_intents.c.id == r.intent_id)
    own = context_builder.counted(account_id, fresh=fresh)  # the trades R08 counts
    not_lost = (
        select(func.max(r.created_at))
        .select_from(reviews)
        .where(own, or_(r.realized_pnl.is_(None), r.realized_pnl >= 0))
        .scalar_subquery()
    )
    run = [  # all of them: R08's own count stops at 50
        (x.id, x.created_at)
        for x in await conn.execute(
            select(r.id, r.created_at)
            .select_from(reviews)
            .where(own, or_(not_lost.is_(None), r.created_at > not_lost))
            .order_by(r.created_at)
        )
    ]
    limits = [
        (x.version, x.created_at, x.limit)
        for x in await conn.execute(
            select(
                p.version, p.created_at, p.params["max_loss_streak"].as_integer().label("limit")
            ).order_by(desc(p.version))
        )
    ]
    held = await conn.scalar(
        select(func.count())
        .select_from(positions)
        .where(positions.c.account_id == account_id, positions.c.quantity != 0)
    )
    since, key = began(run, limits) or (None, None)
    return Locked(max(losses, len(run)), limit, since, key, bool(held))


async def tell(conn: AsyncConnection, account_id: uuid.UUID, robot: str, now: datetime) -> int:
    """The owner told once that a robot's account is locked: once for each lock, however many more
    are lost by trades still open then."""
    locked = await of(conn, account_id)
    if locked is None or locked.key is None:
        return 0
    keeps = " That trade keeps its stop-loss and target at the broker." if locked.holding else ""
    return await notify_owners(
        conn,
        kind="gold_sim",
        payload={"text": f"🔒 {robot}: {locked.words}.{keeps}"},
        now=now,
        dedup_key=f"loss-lock:{account_id}:{locked.key}",
    )
