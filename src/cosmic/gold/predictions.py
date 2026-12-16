"""The 1-minute rule's forward test, and the owner's approvals in advance (S85).

**Forward test, without a single trade.** At every new 1-minute candle of HFM the model's
probabilities are stored once (``gold_predictions``), whether or not a robot runs. Later the
same candles say what happened to each direction with the model's own trade shape: the
take-profit first, the stop-loss first, or neither within four hours
(``gold_prediction_outcomes``). Predicted against happened is the model's calibration on data
it has never seen (``accuracy``): the evidence a new model version needs before it may replace
this one. Nothing here changes the model.

**Approvals in advance (tickets).** A 1-minute trade is over in about two minutes (lab Run 7),
so an approval asked after the signal would come too late. The owner instead approves the
robot's next trade, once, with their authenticator code; the robot takes the next setup under
it, and the approval is used up. One waiting per robot; it lapses after an hour.
"""

from __future__ import annotations

import asyncio
import bisect
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import case, desc, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor
from cosmic.audit.service import record as audit
from cosmic.core.errors import ConflictError
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema_gold import gold_prediction_outcomes, gold_predictions, robot_tickets
from cosmic.gold import probability, sim
from cosmic.gold.probability import BUY, SELL, WAIT, Model, Prediction
from cosmic.market import hfm_candles
from cosmic.trading import mandates
from cosmic.trading.brokers.hfm_trade_check import NEW_YORK, session_closed

CANDLES = {"1m": 240, "5m": 200, "15m": 200}  # complete candles the estimate reads
HORIZON = 240  # minutes: a direction not decided by then is "neither"
# minutes of open market a window may lack between two candles and still be judged (a quiet
# minute has no candle); more is a gap in the feed, and a level may have been reached in it
GAP_ALLOWED = 5
MINUTE = timedelta(minutes=1)
# S140: outcomes missed while the robot made each candle's prediction first (2026-12-09, none
# scored after 05:40 UTC) are caught up. S140a: as far back as the broker's history is read, so
# that a prediction before a long closure (Christmas and its weekend) is judged when the market
# reopens; every candle from the oldest pending prediction's on is read for it
SCORE_WINDOW = hfm_candles.BROKER_READ_WINDOW
TICKET_LIFE = timedelta(minutes=60)
TP, SL, NONE = "TP", "SL", "NONE"
USED, REFUSED, CANCELLED, EXPIRED = "USED", "REFUSED", "CANCELLED", "EXPIRED"
ACTOR = Actor.system("gold_robot")


def _prediction(r: Any) -> Prediction:
    return Prediction(r.bar, r.model, r.p_buy, r.p_sell, r.setup, r.why, dict(r.features or {}))


async def ensure(conn: AsyncConnection, now: datetime, model: Model | None = None) -> Prediction:
    """The prediction at HFM's last complete 1-minute candle: read if stored, else made and
    stored (once per candle and model). No estimate, with the reason, when the candles are too
    few or too old, gold stops trading within the half hour, or HFM gives no price."""
    model = model or probability.MODEL
    m1 = await hfm_candles.candles(conn, "1m", CANDLES["1m"])
    if m1:
        row = (
            await conn.execute(
                select(gold_predictions).where(
                    gold_predictions.c.bar == m1[-1].open_time,
                    gold_predictions.c.model == model.version,
                )
            )
        ).first()
        if row is not None:
            return _prediction(row)
    m5 = await hfm_candles.candles(conn, "5m", CANDLES["5m"])
    m15 = await hfm_candles.candles(conn, "15m", CANDLES["15m"])
    pred = probability.predict(model, now, m1, m5, m15, session_closed(now))
    if pred.bar is None:
        return pred
    price = await sim.price_now(conn, now)
    if price is None and pred.p_buy is not None:
        pred = replace(pred, p_buy=None, p_sell=None, setup=WAIT, why="no current price")
    await conn.execute(
        pg_insert(gold_predictions)
        .values(
            id=uuid7(),
            bar=pred.bar,
            model=pred.model,
            at=now,
            bid=price.bid if price else None,
            ask=price.ask if price else None,
            p_buy=pred.p_buy,
            p_sell=pred.p_sell,
            setup=pred.setup,
            why=pred.why,
            features=pred.features,
        )
        .on_conflict_do_nothing(constraint="gold_predictions_bar_model")
    )
    return pred


async def latest(conn: AsyncConnection, model: Model | None = None) -> Any | None:
    """The newest stored prediction of the model in force (for the screen)."""
    model = model or probability.MODEL
    return (
        await conn.execute(
            select(gold_predictions)
            .where(gold_predictions.c.model == model.version)
            .order_by(desc(gold_predictions.c.bar))
            .limit(1)
        )
    ).first()


@dataclass(frozen=True)
class Session:
    """A broker's gold hours, in New York time (its hours move with New York's summer time)."""

    closes: time  # each day's first minute without trading, Friday's too
    opens: time  # the next day's first minute, Monday to Thursday evenings
    sunday: time  # the week's first minute


# Each broker's gold as its own candles show it (S140a, Qodo's review of 8c721ae). Exness: the
# 13,483 one-minute candles stored 2026-11-26 to 12-10 end each day, Fridays too, with the one
# opening at 16:57 New York and start again at 18:00, on Sundays at 18:01; its hourly history
# (2021 on) has the same daily break at 17:00 New York in summer and in winter. HFM's (dormant,
# S139) ran to 16:59.
SESSIONS: dict[str, Session] = {
    "Exness": Session(time(16, 58), time(18, 0), time(18, 1)),
    "HFM": Session(time(17, 0), time(18, 0), time(18, 0)),
}


def gold_open(t: datetime) -> bool:
    """Whether the market data's broker (``hfm_candles.FEED``) trades gold in the minute opening
    at ``t``: from Sunday's opening to Friday's close, but for each day's break. A minute it
    calls closed has no candle in the broker's own history: a read that ends just before a close
    is all of the hours up to it (``confirms``)."""
    s = SESSIONS[hfm_candles.FEED.broker]
    ny = t.astimezone(NEW_YORK)
    day, clock = ny.weekday(), ny.time()  # Monday 0
    if day == 5:
        return False
    if day == 6:
        return clock >= s.sunday
    if day == 4:
        return clock < s.closes
    return not s.closes <= clock < s.opens


def _open_minutes(after: datetime, before: datetime) -> int:
    """The minutes gold traded that open strictly between ``after`` and ``before``."""
    n, t = 0, after + MINUTE
    while t < before:
        n += gold_open(t)
        t += MINUTE
    return n


def _window(
    bar: datetime,
    candles: Sequence[hfm_candles.Candle],
    confirmed: bool = False,
    start: int = 0,
) -> tuple[list[hfm_candles.Candle], bool]:
    """The candles that may judge the prediction made at ``bar``, and whether they are all of its
    four hours (S140, Qodo's second and third reviews of PR #6). ``candles[start:]`` are those
    after its candle, oldest first (S140a: read in place, never copied for each prediction).

    - only candles that opened within four hours of its candle: one that opened later never
      decides it, however few candles came between (a gap in the feed);
    - ``confirmed``: the broker's own history of those four hours was read after they ended and
      reaches their end (``confirms``). Its candles are all there are: a minute without one is a
      closed market (a holiday too), so they are complete as they stand;
    - otherwise only up to the first gap in the feed (more than ``GAP_ALLOWED`` minutes of open
      market without a candle): a level may have been reached in it, so nothing after it can say
      which came first, and "neither" cannot be said either, until the broker's own history is
      read (each hour, ``gold.candle_history``);
    - otherwise complete when the feed has passed the four hours' end with no such gap."""
    deadline = bar + timedelta(minutes=HORIZON)
    out: list[hfm_candles.Candle] = []
    prev = bar
    for k in range(start, len(candles)):
        c = candles[k]
        if confirmed:
            if c.open_time > deadline:
                break
            out.append(c)
            continue
        if _open_minutes(prev, min(c.open_time, deadline + MINUTE)) > GAP_ALLOWED:
            return out, False
        if c.open_time > deadline:
            return out, True
        out.append(c)
        prev = c.open_time
    return out, confirmed


def confirms(read: hfm_candles.BrokerRead | None, bar: datetime) -> bool:
    """Whether the broker's own history, as last read, is all of the four hours after ``bar``:
    read after they ended, from before them, and reaching their end (S140a, Qodo's fourth review
    of PR #6): its newest candle is their last minute or later, or the market was closed from it
    to their end (a weekend, its daily break). Not a single minute of open market may be left
    unseen after it (Qodo's review of PR #7: a level reached in the five minutes the interior
    allowed would have been lost to a "neither" nothing could correct). A read that stops
    earlier, while the market was open, may be a terminal that had lost its broker, its history
    stopping where the link did (``gold.candle_history`` stores none then): not a closed market,
    whatever its age. A holiday's early close is judged once a read after the market reopened
    reaches past it."""
    ended = bar + timedelta(minutes=HORIZON) + MINUTE
    return (
        read is not None
        and read.asked >= ended
        and read.first <= bar
        and _open_minutes(read.last, ended) == 0
    )


def _levels(side: str, p: Any, model: Model) -> tuple[Decimal, Decimal]:
    """(stop, target) of ``side`` at the prediction, in bid prices."""
    spread = p.ask - p.bid
    if side == BUY:  # closed at the bid: the stop below the ask paid, the target above it
        return p.ask - model.stop, p.ask + model.target
    # a short closes at the ask: the bid levels are a spread lower
    return p.bid + model.stop - spread, p.bid - model.target - spread


def _judge(
    side: str, p: Any, model: Model, window: list[hfm_candles.Candle], complete: bool
) -> tuple[str, datetime, int] | None:
    """``_outcome`` on a window already taken (``_window``), shared by both sides (S140a)."""
    stop, target = _levels(side, p, model)
    for c in window:
        hit_stop = c.low <= stop if side == BUY else c.high >= stop
        hit_target = c.high >= target if side == BUY else c.low <= target
        minutes = int((c.open_time - p.bar) / MINUTE)
        if hit_stop:
            return SL, c.open_time + MINUTE, minutes
        if hit_target:
            return TP, c.open_time + MINUTE, minutes
    if complete:
        return NONE, p.bar + timedelta(minutes=HORIZON) + MINUTE, HORIZON
    return None


def _outcome(
    side: str, p: Any, model: Model, after: list[hfm_candles.Candle], confirmed: bool = False
) -> tuple[str, datetime, int] | None:
    """What the bid candles after the prediction did to ``side`` within four hours of its candle:
    (outcome, when, minutes since its candle), or None while undecided or when the feed cannot
    tell (``_window``). Both levels inside one candle count as the stop, as in the study."""
    window, complete = _window(p.bar, after, confirmed)
    return _judge(side, p, model, window, complete)


async def score(conn: AsyncConnection, now: datetime, model: Model | None = None) -> int:
    """Record the outcomes that the broker's candles have decided since; returns how many.

    Every prediction of the window still without both outcomes is read, never only the oldest
    few hundred (S140, Qodo's third review of PR #6: ones a gap in the feed held back filled the
    batch, and newer ones were never scored). The window is that of the broker's history read
    (S140a, Qodo's fourth review): a prediction just before a long closure (Christmas, its
    weekend) is judged when the market reopens, not dropped after a day. Each prediction's
    window is taken once for both sides, and the event loop is let go between predictions."""
    model = model or probability.MODEL
    scored = (
        select(func.count())
        .select_from(gold_prediction_outcomes)
        .where(gold_prediction_outcomes.c.prediction_id == gold_predictions.c.id)
        .scalar_subquery()
    )
    pending = list(
        await conn.execute(
            select(gold_predictions)
            .where(
                gold_predictions.c.model == model.version,
                gold_predictions.c.p_buy.is_not(None),
                gold_predictions.c.bar > now - SCORE_WINDOW,
                scored < 2,
            )
            .order_by(gold_predictions.c.bar)
        )
    )
    if not pending:
        return 0
    read = await hfm_candles.broker_read(conn, now)
    done = {
        (r.prediction_id, r.side)
        for r in await conn.execute(
            select(gold_prediction_outcomes.c.prediction_id, gold_prediction_outcomes.c.side).where(
                gold_prediction_outcomes.c.prediction_id.in_([p.id for p in pending])
            )
        )
    }
    # every complete candle from the oldest pending prediction's on (Qodo's review of PR #7: the
    # newest 1,600 left a catch-up after a long outage without the candles it needed)
    candles = await hfm_candles.candles_from(conn, "1m", pending[0].bar)
    times = [c.open_time for c in candles]
    written = 0
    for p in pending:
        await asyncio.sleep(0)  # the robots' steps share this event loop
        if not times or p.bar < times[0]:
            continue  # its own candle is not stored: nothing after it can be placed against it
        window, complete = _window(
            p.bar, candles, confirms(read, p.bar), bisect.bisect_right(times, p.bar)
        )
        for side in (BUY, SELL):
            if (p.id, side) in done:
                continue
            found = _judge(side, p, model, window, complete)
            if found is None:
                continue
            await conn.execute(
                pg_insert(gold_prediction_outcomes)
                .values(
                    prediction_id=p.id,
                    side=side,
                    outcome=found[0],
                    resolved_at=found[1],
                    minutes=found[2],
                )
                .on_conflict_do_nothing()
            )
            written += 1
    return written


async def tick(db: Database, now: datetime, model: Model | None = None) -> None:
    """Once per new 1-minute candle: this candle's prediction (a robot's decision may have stored
    it first). The outcomes are scored by a job of their own (``score_now``), never in the
    robots' one-second loop (S140a, Qodo's fourth review of PR #6)."""
    model = model or probability.MODEL
    async with db.connect() as conn:
        last = await hfm_candles.candles(conn, "1m", 1)
        if not last:
            return
        seen = await conn.scalar(
            select(gold_predictions.c.id).where(
                gold_predictions.c.bar == last[-1].open_time,
                gold_predictions.c.model == model.version,
            )
        )
    if seen is not None:
        return
    async with db.transaction() as conn:
        await ensure(conn, now, model)


async def score_now(db: Database, now: datetime, model: Model | None = None) -> int:
    """The forward test's outcomes now known (``score``), by their own job
    (``gold.predictions_score``, every 5 minutes, 30 s off the closes).

    S140: they were scored in the robots' loop, at each new candle; Robot B's decision there
    stored the candle's prediction first, and no outcome was scored while it ran (2026-12-09:
    none after 05:40 UTC). S140a (Qodo's fourth review): a long pass must never delay a robot's
    step, and a read of the broker's history during a closure decides some without any new
    candle. Every pass scores (Qodo's review of PR #7): an older candle filled in later (the
    daily backfill) changes neither the newest candle nor the read, so no key of them can say
    that nothing changed. A pass with nothing pending reads one statement."""
    model = model or probability.MODEL
    async with db.transaction() as conn:
        return await score(conn, now, model)


@dataclass(frozen=True)
class Accuracy:
    """Predicted against happened, over every scored prediction and over the robot's setups.
    "Happened" is the take-profit's share of the decided outcomes (TP or SL); an outcome
    neither reached within the horizon (NONE) is counted apart, never as a loss (S126)."""

    scored: int
    predicted: Decimal | None
    happened: Decimal | None
    setups: int
    setups_predicted: Decimal | None
    setups_happened: Decimal | None
    undecided: int = 0  # NONE: neither level within the horizon


def _scored(model: Model, since: datetime | None = None) -> Any:
    """The scored predictions' counts and means (``accuracy``'s statement, ``setups_record``'s)."""
    o, p = gold_prediction_outcomes, gold_predictions
    said = case((o.c.side == BUY, p.c.p_buy), else_=p.c.p_sell)
    decided = o.c.outcome != NONE
    won = case((o.c.outcome == TP, 1.0), (o.c.outcome == SL, 0.0), else_=None)
    base = (
        select(
            func.count().filter(decided),
            func.avg(said).filter(decided),
            func.avg(won),
            func.count().filter(~decided),
        )
        .select_from(o.join(p, p.c.id == o.c.prediction_id))
        .where(p.c.model == model.version)
    )
    if since is not None:
        base = base.where(p.c.bar >= since)
    return base


def _setups(base: Any) -> Any:
    o, p = gold_prediction_outcomes, gold_predictions
    return base.where(p.c.setup == o.c.side)


def _pct(v: Any) -> Decimal | None:
    return None if v is None else Decimal(str(v)).quantize(Decimal("0.0001"))


async def accuracy(
    conn: AsyncConnection, model: Model | None = None, since: datetime | None = None
) -> Accuracy:
    """``since``: only predictions of candles from then on (the dashboard's last 30 days)."""
    base = _scored(model or probability.MODEL, since)
    every = (await conn.execute(base)).one()
    setups = (await conn.execute(_setups(base))).one()
    return Accuracy(
        int(every[0]),
        _pct(every[1]),
        _pct(every[2]),
        int(setups[0]),
        _pct(setups[1]),
        _pct(setups[2]),
        int(every[3]),
    )


async def setups_record(
    conn: AsyncConnection, model: Model | None = None
) -> tuple[int, Decimal | None]:
    """The robot's scored setups: how many were decided, and the take-profit's share of them;
    ``accuracy``'s ``setups`` and ``setups_happened``, from its one statement of the two (S141f:
    Robot B's edge reads only these; both statements took 141 ms on production, 2026-12-15)."""
    row = (await conn.execute(_setups(_scored(model or probability.MODEL)))).one()
    return int(row[0]), _pct(row[2])


# ---- the owner's approvals in advance ----------------------------------------------------------


async def waiting(
    conn: AsyncConnection, mandate_id: uuid.UUID, now: datetime, *, expire: bool = True
) -> Any | None:
    """The approval waiting for this robot's next trade, or None. One past its hour is ended
    EXPIRED here (``expire``: False on a page, which writes nothing)."""
    row = (
        await conn.execute(
            select(robot_tickets).where(
                robot_tickets.c.mandate_id == mandate_id, robot_tickets.c.ended.is_(None)
            )
        )
    ).first()
    if row is None or row.expires_at > now:
        return row
    if expire:
        await end(conn, row.id, EXPIRED, now)
    return None


async def end(
    conn: AsyncConnection,
    ticket_id: uuid.UUID,
    how: str,
    now: datetime,
    intent_id: uuid.UUID | None = None,
) -> None:
    await conn.execute(
        update(robot_tickets)
        .where(robot_tickets.c.id == ticket_id, robot_tickets.c.ended.is_(None))
        .values(ended=how, ended_at=now, intent_id=intent_id)
    )
    await audit(
        conn,
        action=f"robot.trade_approval_{how.lower()}",
        actor=ACTOR,
        occurred_at=now,
        entity_type="robot_ticket",
        entity_id=ticket_id,
        payload={"intent_id": str(intent_id) if intent_id else None},
    )


async def arm(
    conn: AsyncConnection, m: mandates.Mandate, *, actor: Actor, now: datetime
) -> uuid.UUID:
    """The owner approves this robot's next trade (their code is checked by the caller). What
    they were shown is kept with it: the latest probability, and whether that was below their
    30 % threshold (a PRACTICE trade)."""
    if not m.active(now):
        raise ConflictError("the robot is not running: start it first")
    if await waiting(conn, m.id, now) is not None:
        raise ConflictError("an approval is already waiting for the robot's next trade")
    row = await latest(conn)
    best = _prediction(row).best if row is not None else None
    shown = best[1] if best is not None else None
    practice = shown is None or shown < probability.ASK_AT
    ticket_id = uuid7()
    await conn.execute(
        robot_tickets.insert().values(
            id=ticket_id,
            mandate_id=m.id,
            armed_at=now,
            armed_by=f"{actor.type.value}:{actor.id}",
            expires_at=now + TICKET_LIFE,
            shown_probability=shown,
            practice=practice,
        )
    )
    await audit(
        conn,
        action="robot.trade_approved_in_advance",
        actor=actor,
        occurred_at=now,
        entity_type="robot_ticket",
        entity_id=ticket_id,
        payload={
            "mandate_id": str(m.id),
            "shown_probability": str(shown) if shown is not None else None,
            "practice": practice,
            "expires_at": (now + TICKET_LIFE).isoformat(),
        },
    )
    return ticket_id


async def cancel(conn: AsyncConnection, mandate_id: uuid.UUID, now: datetime) -> bool:
    """The owner takes the waiting approval back; True when there was one."""
    row = await waiting(conn, mandate_id, now)
    if row is None:
        return False
    await end(conn, row.id, CANCELLED, now)
    return True


__all__ = ["BUY", "SELL", "WAIT"]
