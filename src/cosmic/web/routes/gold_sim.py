"""HFM gold only (S61-S63): the analysis of HFM's candles, and My Gold Auto-Trader, the one
panel where the owner chooses an amount, a mode, automation and permission (the system
calculates the rest), confirms START, answers the trades it asks about, and switches it off."""

from __future__ import annotations

import csv
import io
import uuid
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import record as audit
from cosmic.core import exness_only
from cosmic.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitedError,
    ValidationFailedError,
)
from cosmic.db.schema_execution import trading_mandates
from cosmic.db.schema_trading import accounts
from cosmic.gold import (
    analysis,
    board,
    cent_book,
    controls,
    daily,
    hfm_demo,
    hfm_selftest,
    predictions,
    probability,
    robot_setup,
    sim,
    timing,
    trend_cd_start,
    trend_sim,
    trend_test,
)
from cosmic.identity.capabilities import Capability
from cosmic.identity.service import Principal, load_principal, require, step_up
from cosmic.reporting import gold_training as training
from cosmic.trading import connections, mandates, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.policy import (
    MAX_MARGIN_LEVERAGE,
    active_policy,
    change_policy,
    hundred_limits,
)
from cosmic.web.deps import authorize, authorize_form, portal_principal, state, verify_csrf
from cosmic.web.views import render
from cosmic.worker import queue

router = APIRouter()
DEFAULT = sim.defaults(Decimal(50))
SIMULATION, HFM_DEMO = "SIMULATION", "HFM_DEMO"
HFM_ACCOUNT = "hfm-demo"
TOO_SMALL = "WAIT — Your selected trading amount is too small"
HFM_DAYS = mandates.UNTIL_STOPPED_DAYS  # until the owner switches it off (S67)


def _dec(form: Any, name: str, default: Decimal | None, *, label: str) -> Decimal | None:
    raw = str(form.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ValidationFailedError(f"{label}: write a number, for example 50 or 2.5") from None
    if not value.is_finite():
        raise ValidationFailedError(f"{label}: write a number")
    return value


def _settings(form: Any) -> sim.Settings:
    """The owner's amount and permission; every other setting is calculated from the amount
    (``sim.defaults``) unless they changed it under Advanced."""
    amount = _dec(form, "amount", None, label="Trading amount")
    if amount is None:
        raise ValidationFailedError("Trading amount: it is needed")
    if not amount > 0:
        raise ValidationFailedError("Trading amount: it must be more than 0")
    base = sim.defaults(amount)
    tp = str(form.get("take_profit_r") or "").strip().lower()
    take_profit = (
        base.take_profit_r
        if tp == ""
        else None
        if tp == "none"
        else _dec(form, "take_profit_r", None, label="Take-profit")
    )
    try:
        positions = int(str(form.get("max_positions") or base.max_positions))
    except ValueError:
        raise ValidationFailedError("Trades open at once: write a whole number") from None
    risk = _dec(form, "risk_pct", base.risk_pct, label="Risk per trade")
    assert risk is not None
    # Calculated: three trades' worth at the chosen risk (6 % of the amount at 2 %).
    three = max((amount * risk * 3 / 100).quantize(Decimal("0.01"), ROUND_DOWN), Decimal("0.01"))
    daily = _dec(form, "daily_loss", three, label="Most a day may lose")
    open_risk = _dec(form, "max_open_risk_pct", base.max_open_risk_pct, label="At risk at once")
    drop = _dec(form, "max_drawdown_pct", base.max_drawdown_pct, label="Largest drop")
    assert risk is not None and daily is not None and open_risk is not None and drop is not None
    permission = str(form.get("permission") or "AUTO")
    if permission not in ("AUTO", "ASK"):
        raise ValidationFailedError("Trading permission: choose Automatic or Ask me first")
    return sim.Settings(
        amount=amount,
        risk_pct=risk,
        daily_loss=daily,
        max_open_risk_pct=open_risk,
        max_drawdown_pct=drop,
        max_positions=positions,
        take_profit_r=take_profit,
        allow_sell=str(form.get("allow_sell") or "on") != "off",
        permission=permission,
    )


def _mode(form: Any) -> str:
    mode = str(form.get("mode") or SIMULATION)
    if mode not in (SIMULATION, HFM_DEMO):
        raise ValidationFailedError("Trading mode: choose Simulation or Demo")
    if mode == HFM_DEMO and not exness_only.hfm():  # S139: Exness only; the HFM demo is dormant
        raise ValidationFailedError(
            "Trading mode: CosmicTrading uses Exness only: choose Simulation"
        )
    return mode


def _hfm_terms(chosen: sim.Settings, alias: str = HFM_ACCOUNT) -> mandates.MandateTerms:
    """The owner's choice as a mandate on the HFM demo: their amount, risk and limits, the gold
    reading on HFM's gold, Automatic or Ask me first. Their numbers are never changed: what the
    mandate cannot hold is refused with the reason."""
    if chosen.risk_pct > 5:
        raise ValidationFailedError(
            "Risk per trade: on the demo it can be at most 5 % (the auto-trader's limit)"
        )
    try:
        return mandates.terms_from_money(
            account_alias=alias,
            money=chosen.amount,
            care="NORMAL",
            mode="ASK" if chosen.permission == "ASK" else "AUTO",
            instruments=(hfm_demo.GOLD,),
            strategy_key=mandates.GOLD_M1,  # the 1-minute rule (S85); its mandate's label
            timeframe=mandates.HOURLY,  # stays "1h" (mandates.GOLD_M1)
            days=HFM_DAYS,
            risk_pct=chosen.risk_pct,
            open_positions=min(chosen.max_positions, 5),
            daily_loss=chosen.daily_loss,
        )
    except ConflictError as exc:
        raise ValidationFailedError(str(exc)) from None


@router.get("/gold/training", include_in_schema=False)
async def gold_training(request: Request) -> Response:
    """DEMO TRAINING MODE (S80): the robots' closed demo trades with their execution and market
    data, and the report: win rate, profit factor, expectancy, drawdown, by regime and session,
    and the signals not taken."""
    principal = await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    async with st.db.connect() as conn:
        rep = await training.build(conn, st.clock.now())
        calibration = await predictions.accuracy(conn)  # every scored prediction (S85)
    return await render(
        request,
        "gold_training.html",
        principal,
        rep=rep,
        calibration=calibration,
        model=probability.MODEL,
    )


@router.get("/gold/training.csv", include_in_schema=False)
async def gold_training_csv(request: Request) -> Response:
    """The same trades as CSV, for analysis elsewhere (no secrets, no account numbers)."""
    await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    async with st.db.connect() as conn:
        rows = await training.trades(conn, limit=5000)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(
        [
            "opened_utc",
            "closed_utc",
            "rule_version",
            "timeframe",
            "side",
            "ounces",
            "entry",
            "exit",
            "spread",
            "stop_distance",
            "take_profit_distance",
            "planned_risk",
            "net",
            "r_multiple",
            "entry_slippage_bps",
            "mae",
            "mfe",
            "held_minutes",
            "outcome",
            "regime",
            "session",
            "ai_version",
            "signal",
        ]
    )
    for t in rows:
        w.writerow(
            [
                t.opened_at.isoformat(),
                t.closed_at.isoformat(),
                t.rule_version,
                t.timeframe,
                t.side,
                t.ounces,
                t.entry,
                t.exit,
                t.spread,
                t.stop_distance,
                t.take_profit_distance,
                t.planned_risk,
                t.net,
                t.r_multiple,
                t.slippage_bps,
                t.mae,
                t.mfe,
                int(t.held.total_seconds() // 60),
                t.outcome,
                t.regime,
                t.session,
                t.ai_version,
                t.signal,
            ]
        )
    return Response(
        out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="gold-demo-training.csv"'},
    )


@router.get("/gold/analysis", include_in_schema=False)
async def gold_analysis(request: Request) -> Response:
    """HFM gold on M1, M5, M15, H1 and D1 now: trend, momentum, volatility, support and
    resistance, and BUY, SELL or WAIT with the reasons."""
    principal = await authorize(request, Capability.READ_MARKET_DATA)
    st = state(request)
    now = st.clock.now()
    async with st.db.connect() as conn:
        reading = await sim.reading_now(conn, now)
        price, feed = await sim.feed(conn, now)
    when = timing.timing(now, reading, price.spread if price else None, feed == sim.FEED_OK)
    return await render(
        request,
        "gold_analysis.html",
        principal,
        reading=reading,
        price=price,
        feed=sim.FEED_WORDS.get(feed),
        when=when,
        now=now,
        names=analysis.NAMES,
        enough=analysis.ENOUGH,
    )


@router.get("/gold/sim", include_in_schema=False)
async def gold_sim(request: Request) -> Response:
    """My Gold Auto-Trader: the internal simulation (Mode A), SIMULATED, never sent to HFM."""
    principal = await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    async with st.db.connect() as conn:
        b = await board.build(conn, st.clock.now())
        robot = await connections.robot_account(conn, "DEMO_ROBOT", st.clock.now())
        cent = await cent_book.books(conn, st.clock.now())
    return await render(
        request,
        "gold_sim.html",
        principal,
        b=b,
        default=b.settings or DEFAULT,
        message=None,
        demo_robot=robot,
        cent=cent,
    )


async def _owner(request: Request) -> tuple[Any, Any]:
    st = state(request)
    principal, form = await authorize_form(request, Capability.APPROVE_TRADE)
    require(principal, Capability.APPROVE_TRADE, now=st.clock.now(), settings=st.settings)
    return principal, form


@router.post("/gold/sim/review", include_in_schema=False)
async def gold_sim_review(request: Request) -> Response:
    """Before START: what the owner chose and everything the system calculated from it, on one
    page, with the START button (and their code). Nothing starts here."""
    principal, form = await authorize_form(request, Capability.READ_ACCOUNT)
    st = state(request)
    mode = _mode(form)
    chosen = _settings(form)
    wrong = sim.problems(chosen, chosen.amount)
    if wrong:
        raise ValidationFailedError(" ".join(wrong))
    on = str(form.get("automation") or "ON") != "OFF"
    if mode == HFM_DEMO:
        _hfm_terms(chosen)  # refused here, with the reason, rather than at START
        if not on:
            raise ValidationFailedError(
                "Demo starts with automation ON: with it OFF nothing would run"
            )
    async with st.db.connect() as conn:
        b = await board.build(conn, st.clock.now(), amount=chosen.amount)
        hfm = (
            await board.hfm_preview(conn, chosen, *await board.start_view(conn, b.reading, b.price))
            if mode == HFM_DEMO
            else None
        )
        robot = await connections.robot_account(conn, "DEMO_ROBOT", st.clock.now())
    b.calc = board.calculate(chosen, sim.fresh_state(chosen.amount), b.reading, b.price)
    return await render(
        request,
        "gold_sim_confirm.html",
        principal,
        b=b,
        chosen=chosen,
        automation_on=on,
        mode=mode,
        hfm=hfm,
        demo_robot=robot,
    )


@router.post("/gold/sim/start", include_in_schema=False)
async def gold_sim_start(request: Request) -> Response:
    """START, confirmed with the owner's code: a new simulation whose starting balance is their
    amount (or the balance they gave), with their settings. The one before stops, its records
    kept. Automation OFF starts it paused."""
    st = state(request)
    principal, form = await _owner(request)
    if _mode(form) == HFM_DEMO:
        return await _start_hfm(request, principal, _settings(form))
    chosen = _settings(form)
    balance = _dec(form, "starting_balance", chosen.amount, label="Starting balance")
    assert balance is not None
    now = st.clock.now()
    async with st.db.transaction() as conn:
        account = await sim.create(
            conn,
            name=str(form.get("name") or f"Gold simulation {now:%d %b %H:%M:%S}"),
            starting_balance=balance,
            settings=chosen,
            owner=principal.user_id,
            now=now,
        )
        if str(form.get("automation") or "ON") == "OFF":
            await sim.automation(conn, account, False, now)
    return RedirectResponse("/gold/sim?started=1", status_code=303)


async def _start_hfm(request: Request, principal: Any, chosen: sim.Settings) -> Response:
    """HFM Demo START (S65). First the size at HFM's rules with HFM's actual commission: when
    the owner's amount cannot carry HFM's smallest gold trade, nothing starts and the simulation
    is offered with the same amount. Otherwise, in one transaction: HFM's measured commission
    becomes the risk policy's fee for HFM (with this same authenticated press, the evidence in
    the reason), any earlier auto-trader on the HFM demo is replaced, and the gold reading's
    mandate starts."""
    st = state(request)
    now = st.clock.now()
    terms = _hfm_terms(chosen)  # the owner's numbers checked first, with the reason
    async with st.db.transaction() as conn:
        reading, price = await board.start_view(
            conn, await sim.reading_now(conn, now), await sim.price_now(conn, now)
        )
        preview = await board.hfm_preview(conn, chosen, reading, price)
        if preview.why and preview.why.startswith(TOO_SMALL):
            return await render(
                request,
                "gold_sim_offer.html",
                principal,
                chosen=chosen,
                why=preview.why,
                status_code=200,
            )
        # The account the owner assigned to the Demo Robot (S83), verified again now.
        robot = await connections.robot_account(conn, "DEMO_ROBOT", now)
        if robot is None:
            raise ConflictError(
                "Assign the Demo Robot to an DEMO account first: Admin → Broker Connections"
            )
        if robot.problem is not None or robot.account_alias is None:
            raise ConflictError(f"The Demo Robot cannot start: {robot.problem}")
        terms = _hfm_terms(chosen, robot.account_alias)
        costs = preview.costs
        _, policy = await active_policy(conn)
        params, why = policy.model_dump(), []
        if (
            costs is not None
            and costs.measured
            and policy.fee_bps_for("HFM") != costs.bps
            and not any(f.venue == "HFM" for f in policy.venue_fees)
        ):
            params["venue_fees"] = (
                *params.get("venue_fees", ()),
                {"venue": "HFM", "bps": costs.bps},
            )
            why.append(
                f"The broker's own records: {costs.charged:,.2f} commission and fees on "
                f"{costs.deals} "
                f"gold deals ({costs.bps:f} bps a side), instead of the general "
                f"{policy.fee_bps_assumption:f} bps assumption"
            )
        if chosen.allow_sell != ("HFM" in policy.short_venues):  # the owner's direction (S66)
            params["short_venues"] = tuple(v for v in policy.short_venues if v != "HFM") + (
                ("HFM",) if chosen.allow_sell else ()
            )
            why.append(
                "short selling of gold (a CFD, demo) allowed: the owner chose buy and sell"
                if chosen.allow_sell
                else "no short selling on the broker: the owner chose buy only"
            )
        if why:
            await change_policy(
                conn,
                principal=principal,
                new_params=params,
                reason=("; ".join(why) + "; applied with the owner's START on My Gold Auto-Trader")[
                    :500
                ],
                now=now,
                settings=st.settings,
            )
        account = await get_account(conn, alias=robot.account_alias)
        running = await conn.scalar(
            select(trading_mandates.c.id).where(
                trading_mandates.c.account_id == account.id,
                trading_mandates.c.status == "ACTIVE",
            )
        )
        granted = await mandates.grant(
            conn,
            principal=principal,
            terms=terms,
            now=now,
            settings=st.settings,
            replace=running is not None,  # never refused by an earlier one; never off and on
        )
        m = await mandates.get_mandate(conn, granted)
        await controls.create(  # the owner's rules and goals beside the mandate (S79)
            conn,
            controls.Controls(
                granted,
                pause_after_losses=sim.PAUSE_AFTER_LOSSES,
                take_profit_r=Decimal(2),  # the 1-minute rule's one shape: 2 at risk for 4
            ),
            now=now,
            actor=principal.actor,
        )
        # No self-test at START any more (the owner, 2026-11-11: "no artificial trades"): the
        # 1-minute rule opens only by the owner's rules, or under their approval in advance.
        if m.mode == "AUTO" and m.strategy_key == mandates.GOLD_READING:
            await hfm_selftest.start(conn, m, principal.user_id, now)
    return RedirectResponse("/gold/sim?started=hfm", status_code=303)


@router.post("/gold/hfm/selftest", include_in_schema=False)
async def gold_hfm_selftest(request: Request) -> Response:
    """The HFM demo self-test again: one buy and one short of 1 ounce under the running mandate,
    each closed by itself, then reconciled. It places trades, so it needs the owner's code."""
    st = state(request)
    principal, _ = await _owner(request)
    if not exness_only.hfm():  # S139: HFM's, dormant
        raise NotFoundError("not found")
    now = st.clock.now()
    async with st.db.transaction() as conn:
        found = await hfm_demo.gold_mandates(conn, now)
        if not found:
            raise ConflictError("start Demo first: the self-test runs under it")
        await hfm_selftest.start(conn, found[0], principal.user_id, now)
    return RedirectResponse("/gold/sim", status_code=303)


def _account(form: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(form.get("account") or ""))
    except ValueError:
        raise ValidationFailedError("which simulation?") from None


@router.post("/gold/sim/settings", include_in_schema=False)
async def gold_sim_settings(request: Request) -> Response:
    """New settings for the running simulation: the next trade is sized by them."""
    st = state(request)
    principal, form = await _owner(request)
    async with st.db.transaction() as conn:
        await sim.save_settings(
            conn, _account(form), _settings(form), principal.user_id, st.clock.now()
        )
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/sim/automation", include_in_schema=False)
async def gold_sim_automation(request: Request) -> Response:
    """The Automation switch. OFF needs no code (it only stops new trades; the open ones keep
    their stop-loss and take-profit); ON needs the owner's code, as START does."""
    st = state(request)
    on = str((await request.form()).get("automation") or "") == "ON"
    if on:
        _, form = await _owner(request)
    else:
        _, form = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    async with st.db.transaction() as conn:
        await sim.automation(conn, _account(form), on, st.clock.now())
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/hfm/off", include_in_schema=False)
async def gold_hfm_off(request: Request) -> Response:
    """HFM Demo automation OFF: its mandate ends, so no new trade is proposed. Open positions at
    HFM keep their stop-loss and take-profit. No code: it only takes risk away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        # every run, a dormant HFM one too (S139b): taking risk away reaches them all
        for m in await hfm_demo.gold_mandates(conn, now, dormant_too=True):
            adapter = (await get_account(conn, account_id=m.account_id)).broker_adapter
            await mandates.end(
                conn,
                mandate_id=m.id,
                status="REVOKED",
                by=principal.actor,
                reason="automation switched off by the owner",
                now=now,
                # a dormant broker's run ends unseen (Qodo's review of PR #4): audited, but no
                # message names the broker kept out of sight
                quiet=not hfm_demo.served(adapter),
            )
    return RedirectResponse("/gold/sim", status_code=303)


def _daily_terms(alias: str, form: Any) -> mandates.MandateTerms:
    """The owner's amount and risk for the daily robot (S75): Automatic, one trade at a time, a
    day may lose one trade's worth, and it stops for good at ten trades' worth or the whole
    amount, whichever is less. Their numbers are never changed: what cannot hold is refused."""
    amount = _dec(form, "amount", None, label="Amount")
    risk = _dec(form, "risk_pct", None, label="Risk per trade")
    if amount is None or risk is None or amount <= 0:
        raise ValidationFailedError("Amount and risk per trade: give a positive number each")
    per_trade = (amount * risk / 100).quantize(Decimal("0.01"), ROUND_DOWN)
    try:
        terms = mandates.terms_from_money(
            account_alias=alias,
            money=amount,
            care="NORMAL",
            mode="AUTO",
            instruments=(hfm_demo.GOLD,),
            strategy_key=mandates.GOLD_DAILY,
            timeframe=mandates.DAILY,
            days=mandates.UNTIL_STOPPED_DAYS,
            risk_pct=risk,
            open_positions=1,
            daily_loss=per_trade,
        )
    except ConflictError as exc:
        raise ValidationFailedError(str(exc)) from None
    return terms.model_copy(
        update={"max_trades_per_day": 1, "total_loss_limit": min(terms.total_limit, amount)}
    )


HUNDRED = Decimal(100)  # the owner's real start (2026-11-10: "fix all thing to 100")


async def _robot(conn: Any, form: Any, now: Any) -> mandates.Mandate:
    """The HFM robot the form names: an active gold-reading mandate with controls."""
    try:
        wanted = uuid.UUID(str(form.get("mandate_id") or ""))
    except ValueError:
        raise ValidationFailedError("which robot: missing") from None
    for m in await hfm_demo.gold_mandates(conn, now):
        if m.id == wanted and await controls.get(conn, m.id) is not None:
            return m
    raise ConflictError("that robot is not running")


def _goal(form: Any, name: str, label: str) -> Decimal | None:
    value = _dec(form, name, None, label=label)
    return None if value is None or value == 0 else value


@router.post("/gold/robot/rules", include_in_schema=False)
async def gold_robot_rules(request: Request) -> Response:
    """The owner's rules and profit goals for a running HFM robot (S79), with their code."""
    st = state(request)
    principal, form = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        m = await _robot(conn, form, now)
        current = await controls.get(conn, m.id)
        assert current is not None
        try:
            pause = int(str(form.get("pause_after_losses") or current.pause_after_losses))
        except ValueError:
            raise ValidationFailedError("Pause after losses in a row: a whole number") from None
        wanted = controls.Controls(
            m.id,
            pause_after_losses=pause,
            take_profit_r=_dec(form, "take_profit_r", current.take_profit_r, label="Take-profit")
            or current.take_profit_r,
            daily_target=_goal(form, "daily_target", "Daily target"),
            session_target=_goal(form, "session_target", "Session target"),
            long_target=_goal(form, "long_target", "Long-term target"),
            measure=str(form.get("measure") or current.measure),
        )
        wrong = controls.check(wanted)
        if wrong:
            raise ValidationFailedError(" ".join(wrong))
        await controls.change(conn, wanted, now=now, actor=principal.actor)
    return RedirectResponse("/gold/sim?rules=saved", status_code=303)


async def _back(conn: AsyncConnection, m: mandates.Mandate, done: str) -> str:
    """Back to the robot's own card (S141a): Robot B's own, where its PAUSE and RESUME are, when
    this is its run on its own account (Qodo's review of PR #9: by its account, not by whether
    HFM's section is shown); HFM's section otherwise."""
    account = await get_account(conn, account_id=m.account_id)
    card = robot_setup.card_of(account.alias)
    return f"/gold/sim?robot={done}#{card}" if card == "robot-b-h" else "/gold/sim"


@router.post("/gold/robot/pause", include_in_schema=False)
async def gold_robot_pause(request: Request) -> Response:
    """PAUSE: no new entry; open trades are left as they are. No code: it only takes risk away.
    Only a RUNNING robot is paused (S141a, PAUSE is on two pages): one already paused keeps its
    reason (a trade whose stop its broker does not hold is never renamed the owner's pause), and
    one that reached a goal or its loss limit goes on closing its trades. Neither opens any."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        m = await _robot(conn, form, now)
        await controls.set_status(
            conn,
            m.id,
            controls.PAUSED,
            controls.BY_THE_OWNER,
            now=now,
            actor=principal.actor,
            only_from=controls.RUNNING,
        )
        back = await _back(conn, m, "paused")
    return RedirectResponse(back, status_code=303)


@router.post("/gold/robot/approve-next", include_in_schema=False)
async def gold_robot_approve_next(request: Request) -> Response:
    """The owner approves the robot's next trade, once, with their code (S85): a 1-minute trade
    is over in about two minutes, so the approval is given before the setup, not after. It is
    used by one trade, or lapses after an hour."""
    st = state(request)
    principal, form = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        m = await _robot(conn, form, now)
        ctl = await controls.get(conn, m.id)
        if ctl is None or ctl.status != controls.RUNNING:
            raise ConflictError("the robot is not running: resume it first")
        await predictions.arm(conn, m, actor=principal.actor, now=now)
    return RedirectResponse("/?approved=next", status_code=303)


@router.post("/gold/robot/withdraw-approval", include_in_schema=False)
async def gold_robot_withdraw_approval(request: Request) -> Response:
    """Take the waiting approval back. No code: it only takes risk away."""
    st = state(request)
    _, form = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        m = await _robot(conn, form, now)
        await predictions.cancel(conn, m.id, now)
    return RedirectResponse("/", status_code=303)


@router.post("/gold/robot/resume", include_in_schema=False)
async def gold_robot_resume(request: Request) -> Response:
    """RESUME, with the owner's code: a new session from now (its goal and losing streak count
    afresh). The only way a paused or shut robot trades again."""
    st = state(request)
    principal, form = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        m = await _robot(conn, form, now)
        await controls.set_status(
            conn,
            m.id,
            controls.RUNNING,
            "resumed by the owner",
            now=now,
            actor=principal.actor,
            new_session=True,
        )
        back = await _back(conn, m, "resumed")
    return RedirectResponse(back, status_code=303)


@router.post("/gold/hundred", include_in_schema=False)
async def gold_hundred(request: Request) -> Response:
    """The 100 USD robot, with the owner's code (S76, S78): its own simulated account with 100
    USD on HFM's live prices, from 0.01 ounce, under the owner's rules (2 USD a trade with its
    costs, a 4 USD target, 6 USD a day, a pause after 3 losses in a row). Isolated: it has its
    own account, state and limits, and it never touches the robots at HFM or their trades.
    Nothing is sent to HFM."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    rules = sim.defaults(HUNDRED)
    async with st.db.transaction() as conn:
        account_id = await sim.create(
            conn,
            name=f"100 USD from {now:%d %b %H:%M}",
            starting_balance=HUNDRED,
            settings=rules,
            owner=principal.user_id,
            now=now,
        )
        await audit(
            conn,
            action="gold_sim.started_100_usd",
            actor=principal.actor,
            occurred_at=now,
            entity_type="gold_sim_account",
            entity_id=account_id,
            payload={
                "starting_balance": str(HUNDRED),
                "risk_pct": str(rules.risk_pct),
                "daily_loss": str(rules.daily_loss),
                "take_profit_r": str(rules.take_profit_r),
                "pause_after_losses": sim.PAUSE_AFTER_LOSSES,
                "max_positions": rules.max_positions,
            },
        )
    return RedirectResponse("/gold/sim?started=hundred", status_code=303)


@router.post("/gold/daily/start", include_in_schema=False)
async def gold_daily_start(request: Request) -> Response:
    """START the daily robot on the second HFM demo account, with the owner's code (S75). An
    earlier daily robot there is replaced; the hourly robot is never touched."""
    st = state(request)
    principal, form = await _owner(request)
    if not exness_only.hfm():  # S139: the second HFM demo's robot, dormant
        raise NotFoundError("not found")
    now = st.clock.now()
    async with st.db.transaction() as conn:
        alias = await conn.scalar(
            select(accounts.c.alias).where(
                accounts.c.broker_adapter == mandates.GOLD_DAILY_ADAPTER,
                accounts.c.kind == "SANDBOX",
                accounts.c.status == "ACTIVE",
            )
        )
        if alias is None:
            raise ConflictError("the second demo account is not open yet")
        terms = _daily_terms(alias, form)
        account = await get_account(conn, alias=alias)
        running = await conn.scalar(
            select(trading_mandates.c.id).where(
                trading_mandates.c.account_id == account.id,
                trading_mandates.c.status == "ACTIVE",
            )
        )
        await mandates.grant(
            conn,
            principal=principal,
            terms=terms,
            now=now,
            settings=st.settings,
            replace=running is not None,
        )
    return RedirectResponse("/gold/sim?started=daily", status_code=303)


@router.post("/gold/daily/off", include_in_schema=False)
async def gold_daily_off(request: Request) -> Response:
    """The daily robot OFF: its mandate ends, so no new trade is proposed. An open position at
    HFM keeps its stop-loss. No code: it only takes risk away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        for m in await daily.daily_mandates(conn, now):
            await mandates.end(
                conn,
                mandate_id=m.id,
                status="REVOKED",
                by=principal.actor,
                reason="the daily robot switched off by the owner",
                now=now,
            )
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/hfm/accept-balance", include_in_schema=False)
async def gold_hfm_accept_balance(request: Request) -> Response:
    """The owner accepts their HFM demo's balance, changed outside the system (S99): the books
    follow HFM's balance, and HFM's gold may be held on margin on demo accounts, at most
    50 × the account, so that 1 ounce can trade on an account of 100 USD. With their code."""
    st = state(request)
    principal, form = await _owner(request)
    now = st.clock.now()
    alias = str(form.get("account_alias") or "")
    async with st.db.transaction() as conn:
        account = await get_account(conn, alias=alias)
        accepted = await venue_balance.accept(conn, account, actor=principal.actor, now=now)
        _, policy = await active_policy(conn)
        if policy.margin_for("HFM", "CFD", account.kind) is None:
            params = policy.model_dump()
            params["margin_venues"] = (
                *params.get("margin_venues", ()),
                {"venue": "HFM", "max_leverage": MAX_MARGIN_LEVERAGE},
            )
            await change_policy(
                conn,
                principal=principal,
                new_params=params,
                reason=(
                    f"the owner kept their demo at {accepted.hfm} {accepted.currency}: The "
                    "broker's "
                    f"gold may be held on margin on demo accounts, at most "
                    f"{MAX_MARGIN_LEVERAGE.normalize():f} × the account (real money stays fully "
                    "paid); applied with the owner's code on the home page"
                )[:500],
                now=now,
                settings=st.settings,
            )
        # The worker checks the account against HFM again at once (it holds the bridges).
        await queue.enqueue(
            conn,
            kind="trading.reconcile",
            now=now,
            payload={
                "account_id": str(account.id),
                "trigger": "owner accepted the broker's balance",
            },
            priority=queue.PRIORITY_SAFETY,
        )
    return RedirectResponse("/?balance=accepted", status_code=303)


@router.post("/gold/hfm/hundred-limits", include_in_schema=False)
async def gold_hfm_hundred_limits(request: Request) -> Response:
    """The owner's choice for their 100 USD demo (S100; 2026-11-18, "20 % and 10 in a row"):
    R08's account-wide limits raised to 20 % below the account's best and 10 losses in a row, so
    their own rules decide first. With their code; it only ever raises a limit."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        version, policy = await active_policy(conn)
        changes = hundred_limits(policy)
        if not changes:
            raise ConflictError("the risk policy already lets your 100 USD rules decide first")
        params = policy.model_dump()
        params.update(changes)
        await change_policy(
            conn,
            principal=principal,
            new_params=params,
            reason=(
                "the owner's 100 USD demo (their choice, 2026-11-18): new trades stop at "
                f"{params['max_drawdown_pct']} % below the account's best and after "
                f"{params['max_loss_streak']} losses in a row, so their own rules (2 USD a "
                "trade, 6 USD a day, a pause after 3 losses) decide first; for every account; "
                "applied with the owner's code on the home page"
            )[:500],
            now=now,
            settings=st.settings,
            expected_version=version,
        )
    return RedirectResponse("/?limits=set", status_code=303)


@router.post("/gold/test/start", include_in_schema=False)
async def gold_test_start(request: Request) -> Response:
    """START Robot A on its own HFM demo (S98; S110, the owner's choice of 2026-11-20, "real demo
    orders at 1 oz"), with the owner's code: real orders on the second HFM demo account, BUY and
    SELL, HFM's smallest gold trade (1 ounce), at most 30 USD of its 100 a trade, its
    rule's own day (100 USD; the owner, 2026-12-14), its stop after 60 USD lost, and the
    account's own stop 60 % below its best (set in the risk policy for that demo account alone).
    It opens by itself where its record made money: the owner's approval, given once here.
    Robot A's simulation stops; the robots of terminal 1 are never touched."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        spec = robot_setup.robot_a()  # S125: its own Exness demo on terminal 2
        found = await robot_setup.own_account(conn, spec)
        if found is None:
            raise ConflictError(f"Robot A's own {spec.broker} demo account is not open yet")
        account = await get_account(conn, account_id=found)
        alias = account.alias
        # S138: its demo at 10,000 USD for learning (the owner's decision of 2026-12-06). This
        # START, with their code, also accepts the broker's balance and gives Robot A all of it.
        money = trend_test.AMOUNT
        broker = await venue_balance.broker_balance(conn, account)
        if broker is not None and broker >= trend_test.LEARNING_FROM:
            # S139b: accepted just before, or by a press that commits while this waits: no-op
            await venue_balance.accept_if_needed(conn, account, actor=principal.actor, now=now)
            money = await venue_balance.manage_all(
                conn,
                account,
                actor=principal.actor,
                now=now,
                clock=st.clock,  # its report judged when read, after any wait for the lock
                why="Robot A's learning run, the owner's decision of 2026-12-06",
            )
            # the worker checks the account against its broker again at once
            await queue.enqueue(
                conn,
                kind="trading.reconcile",
                now=now,
                payload={"account_id": str(account.id), "trigger": "Robot A's learning run"},
                priority=queue.PRIORITY_SAFETY,
            )
        learning = money >= trend_test.LEARNING_FROM
        await trend_test.own_limits(
            conn,
            principal=principal,
            alias=alias,
            now=now,
            settings=st.settings,
            learning=learning,
        )
        await trend_test.start(
            conn,
            account=account,
            now=now,
            settings=st.settings,
            principal=principal,
            money=money,
        )
        await robot_setup.cancel(conn, actor=principal.actor, now=now, why="started now")
        await robot_setup.retire(conn, now, spec)  # S128: its earlier run opens nothing more
    return RedirectResponse("/gold/sim?started=test", status_code=303)


@router.post("/gold/test/account-stop", include_in_schema=False)
async def gold_test_account_stop(request: Request) -> Response:
    """The second lock of Robot A's learning run (S139a, the owner's approval of 2026-12-06):
    with the owner's code, its demo account's own stop in the risk policy at 30 % below its best,
    its best counted from the run's START, as the run's own stop (a run started before S139a kept
    60 %, counted from its money's last restart). Only those change, the stop only down; Robot
    B's limits never."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        spec = robot_setup.robot_a()
        found = await robot_setup.own_account(conn, spec)
        running = await robot_setup.running(conn, now, spec)
        if found is None or not running or not trend_test.is_learning(running[0]):
            raise ConflictError("Robot A has no learning run going: its START sets this stop")
        account = await get_account(conn, account_id=found)
        await trend_test.stop_at_learning_pct(
            conn,
            principal=principal,
            account=account,
            since=running[0].granted_at,
            now=now,
            settings=st.settings,
        )
    return RedirectResponse("/gold/sim?stop=robot-a#test-h", status_code=303)


@router.post("/gold/test/arm", include_in_schema=False)
async def gold_test_arm(request: Request) -> Response:
    """START when ready (S111): the owner approves, with their code, that Robot A starts the
    moment its own HFM demo is ready (its terminal's check passed and its account opened by
    itself), with the terms shown; that account's own limits go into the risk policy now. Used
    once; the owner may cancel it; it lapses after three days."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        await trend_test.own_limits(
            conn, principal=principal, alias=robot_setup.ALIAS, now=now, settings=st.settings
        )
        await robot_setup.arm(conn, principal=principal, now=now)
    return RedirectResponse("/gold/sim?armed=test", status_code=303)


@router.post("/gold/test/disarm", include_in_schema=False)
async def gold_test_disarm(request: Request) -> Response:
    """The owner takes their START when ready back. No code: it only takes authority away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        await robot_setup.cancel(conn, actor=principal.actor, now=now, why="cancelled by you")
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/robot-b/arm", include_in_schema=False)
async def gold_robot_b_arm(request: Request) -> Response:
    """START when ready for Robot B (S125, ADR-046): the owner approves, with their code, that
    Robot B starts the moment its own Exness demo on terminal 1 is ready (its safety check
    passed and its account opened by itself), with the terms shown: since S134 10 % of its
    balance a trade (of at most 100 USD), its rule's own day (30 USD), a stop after 60 % lost;
    learning mode on the demo. Its demo's own limits go into the risk policy now. Used once; the
    owner may cancel it; it lapses after three days. Robot A's account is never touched."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    spec = _one_minute_rule()
    async with st.db.transaction() as conn:
        await hfm_demo.own_limits(
            conn, principal=principal, alias=spec.alias, now=now, settings=st.settings
        )
        await robot_setup.arm(conn, principal=principal, now=now, spec=spec)
    return RedirectResponse("/gold/sim?armed=robot-b#robot-b-h", status_code=303)


@router.post("/gold/robot-b/start", include_in_schema=False)
async def gold_robot_b_start(request: Request) -> Response:
    """START Robot B now at 10 % of its balance a trade (S134, the owner's choice of 2026-12-04,
    "take 10 % of the balance for each trade"), with the owner's code: its demo's own limits into
    the risk policy, then its mandate of at most 100 USD of the balance; a run already going is
    replaced (a trade it has open keeps the stop-loss and target Exness holds). Robot A's
    account is never touched."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    spec = _one_minute_rule()
    async with st.db.transaction() as conn:
        found = await robot_setup.own_account(conn, spec)
        if found is None:
            raise ConflictError(f"Robot B's own {spec.broker} demo account is not open yet")
        account = await get_account(conn, account_id=found)
        await hfm_demo.start_robot_b(
            conn, account=account, now=now, settings=st.settings, principal=principal
        )
        await robot_setup.cancel(conn, actor=principal.actor, now=now, why="started now", spec=spec)
        await robot_setup.retire(conn, now, spec)  # S128: its earlier run opens nothing more
    return RedirectResponse("/gold/sim?started=robot-b#robot-b-h", status_code=303)


@router.post("/gold/robot-b/disarm", include_in_schema=False)
async def gold_robot_b_disarm(request: Request) -> Response:
    """The owner takes Robot B's START when ready back. No code: it only takes authority away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        await robot_setup.cancel(
            conn,
            actor=principal.actor,
            now=now,
            why="cancelled by you",
            spec=robot_setup.spec_of(robot_setup.ROBOT_B.key),
        )
    return RedirectResponse("/gold/sim#robot-b-h", status_code=303)


@router.post("/gold/test/off", include_in_schema=False)
async def gold_test_off(request: Request) -> Response:
    """Robot A OFF on its HFM demo: its mandate ends, so no new trade is proposed. An open trade
    keeps the stop-loss and target HFM holds. No code: it only takes risk away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        for m in await trend_test.test_mandates(conn, now):
            await mandates.end(
                conn,
                mandate_id=m.id,
                status="REVOKED",
                by=principal.actor,
                reason="the TEST robot switched off by the owner",
                now=now,
            )
    return RedirectResponse("/gold/sim", status_code=303)


def _cd(key: str) -> robot_setup.Spec:
    """The share robot of this letter: C, D, and since GC-3 B with Gold's Clock."""
    for spec in robot_setup.robots():
        if spec.profile is not None and spec.name[-1].lower() == key:
            return spec
    raise NotFoundError("not found")


def _one_minute_rule() -> robot_setup.Spec:
    """Robot B's 1-minute rule, while its START is offered. Since GC-3 the owner has closed it, so
    a page opened before the release, or an old link, starts and prepares nothing."""
    if mandates.GOLD_M1 in mandates.ENDED_RULES:
        raise ConflictError(
            "you closed Robot B's 1-minute rule: its record is kept, and it does not start again. "
            "Its new rule starts with the button on Robot B's card"
        )
    return robot_setup.spec_of(robot_setup.ROBOT_B.key)


def _cd_card(key: str) -> Response:
    return RedirectResponse(f"/gold/sim#robot-{key}-h", status_code=303)


async def _typed_code(request: Request, principal: Principal, form: Any) -> Principal:
    """The owner's 6-digit code, checked every time: START and RESUME of the share robots never go
    by an earlier verification (``authorize_form`` asks for none within ten minutes of one, and
    then does not look at the one typed). One use, and limited, as every step-up."""
    st = state(request)
    now = st.clock.now()
    code = str(form.get("code") or "").strip()
    if not code:
        raise PermissionDeniedError("type the 6-digit code of your authenticator app on the card")
    if not st.mfa_limiter.allow(f"step-up:{principal.user_id}"):
        raise RateLimitedError("too many authenticator codes tried; wait a few minutes")
    async with st.db.transaction() as conn:
        ok = await step_up(conn, principal=principal, code=code, settings=st.settings, now=now)
    if not ok:  # committed above, so the failed attempt stays audited
        raise PermissionDeniedError(
            "the authenticator code was wrong or already used: wait for the next one, then press "
            "again"
        )
    async with st.db.connect() as conn:
        token = request.cookies.get(st.settings.cookie_name, "")
        refreshed = await load_principal(conn, token=token, now=now, settings=st.settings)
    if refreshed is None:
        raise PermissionDeniedError("your session has ended; sign in again")
    require(refreshed, Capability.APPROVE_TRADE, now=now, settings=st.settings)
    return refreshed


async def _cd_owner(request: Request) -> tuple[Principal, Any]:
    """The owner's form, before its code is looked at: what is refused first spends no code."""
    principal = await portal_principal(request)
    form = await request.form()
    await verify_csrf(request, principal, form)
    if not principal.has(Capability.APPROVE_TRADE):
        raise PermissionDeniedError(f"missing capability {Capability.APPROVE_TRADE.value}")
    return principal, form


@router.post("/gold/robot/{key}/start", include_in_schema=False)
async def gold_robot_cd_start(request: Request, key: str) -> Response:
    """START Robot C or Robot D on its own Exness demo (S151e, ADR-061), or Robot B with Gold's
    Clock (ADR-065), with the owner's code typed now: its demo's whole balance, its own limits,
    one transaction (``trend_cd_start.start``). No other robot is touched."""
    st = state(request)
    principal, form = await _cd_owner(request)
    spec = _cd(key)
    if trend_cd_start.near_a_close(st.clock.now()):
        raise ConflictError(trend_cd_start.AT_A_CLOSE)
    principal = await _typed_code(request, principal, form)
    async with st.db.transaction() as conn:
        await trend_cd_start.start(
            conn,
            spec=spec,
            principal=principal,
            now=st.clock.now(),
            settings=st.settings,
            clock=st.clock,
        )
    return _cd_card(key)


@router.post("/gold/robot/{key}/off", include_in_schema=False)
async def gold_robot_cd_off(request: Request, key: str) -> Response:
    """A share robot OFF: its run ends, an entry not sent yet is withdrawn. An open trade
    keeps the stop-loss and target Exness holds. No code: it only takes risk away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    spec = _cd(key)
    async with st.db.transaction() as conn:
        await trend_cd_start.off(conn, spec=spec, principal=principal, now=st.clock.now())
    return _cd_card(key)


@router.post("/gold/robot/{key}/pause", include_in_schema=False)
async def gold_robot_cd_pause(request: Request, key: str) -> Response:
    """PAUSE a share robot: no new entry; an open trade is left as it is, its rule's own way out
    (``way_out``) too. No code: it only takes risk away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    spec = _cd(key)
    async with st.db.transaction() as conn:
        await trend_cd_start.pause(conn, spec=spec, principal=principal, now=st.clock.now())
    return _cd_card(key)


@router.post("/gold/robot/{key}/resume", include_in_schema=False)
async def gold_robot_cd_resume(request: Request, key: str) -> Response:
    """RESUME a share robot after a PAUSE, with the owner's code typed now. After a stop for good
    only a new START trades again."""
    st = state(request)
    principal, form = await _cd_owner(request)
    spec = _cd(key)
    principal = await _typed_code(request, principal, form)
    async with st.db.transaction() as conn:
        await trend_cd_start.resume(conn, spec=spec, principal=principal, now=st.clock.now())
    return _cd_card(key)


@router.post("/gold/testsim/start", include_in_schema=False)
async def gold_testsim_start(request: Request) -> Response:
    """START Robot A, the TEST robot, in the simulation (S102), with the owner's code: 100 USD of
    simulated money, 1 USD a trade (never more than 2), 4 USD a day, a pause after three losses
    in a row; each trade asks the owner (the rule wins 36.6 % of the time). Nothing is sent to
    HFM; the gold reading's simulation and the robots on the demo are not touched."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    rules = trend_sim.settings()
    async with st.db.transaction() as conn:
        account_id = await trend_sim.start(conn, owner=principal.user_id, now=now)
        await audit(
            conn,
            action="gold_sim.test_robot_started",
            actor=principal.actor,
            occurred_at=now,
            entity_type="gold_sim_account",
            entity_id=account_id,
            payload={
                "rule": trend_sim.RULE,
                "starting_balance": str(trend_sim.AMOUNT),
                "risk_pct": str(rules.risk_pct),
                "max_risk_usd": str(trend_sim.MAX_RISK),
                "daily_loss": str(rules.daily_loss),
                "permission": rules.permission,
                "pause_after_losses": sim.PAUSE_AFTER_LOSSES,
            },
        )
    return RedirectResponse("/gold/sim?started=testsim", status_code=303)


@router.post("/gold/testsim/off", include_in_schema=False)
async def gold_testsim_off(request: Request) -> Response:
    """Robot A's simulation OFF: an open simulated trade closes at HFM's price, nothing more
    opens. No code: it only takes risk away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        for account_id in await sim.active_accounts(conn, trend_sim.RULE):
            await trend_sim.off(conn, account_id, now)
            await audit(
                conn,
                action="gold_sim.test_robot_off",
                actor=principal.actor,
                occurred_at=now,
                entity_type="gold_sim_account",
                entity_id=account_id,
                payload={"rule": trend_sim.RULE},
            )
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/testsim/auto", include_in_schema=False)
async def gold_testsim_auto(request: Request) -> Response:
    """The owner approves Robot A's trades once, in advance (2026-11-18: "if one time I approve
    ... automatically start trade"), with their code: its trades then open by itself where its
    record in markets like that one has a positive expected value; elsewhere it still asks.
    The money and every limit stay as they are."""
    st = state(request)
    principal, _ = await _owner(request)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        for account_id in await sim.active_accounts(conn, trend_sim.RULE):
            await trend_sim.set_permission(conn, account_id, True, principal.user_id, now)
            await audit(
                conn,
                action="gold_sim.test_robot_auto_on",
                actor=principal.actor,
                occurred_at=now,
                entity_type="gold_sim_account",
                entity_id=account_id,
                payload={"permission": "AUTO", "only_with_positive_expected_value": True},
            )
    return RedirectResponse("/gold/sim?auto=on", status_code=303)


@router.post("/gold/testsim/ask", include_in_schema=False)
async def gold_testsim_ask(request: Request) -> Response:
    """Back to asking before each of Robot A's trades. No code: it only takes the automatic
    opening away."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        for account_id in await sim.active_accounts(conn, trend_sim.RULE):
            await trend_sim.set_permission(conn, account_id, False, principal.user_id, now)
            await audit(
                conn,
                action="gold_sim.test_robot_auto_off",
                actor=principal.actor,
                occurred_at=now,
                entity_type="gold_sim_account",
                entity_id=account_id,
                payload={"permission": "ASK"},
            )
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/sim/answer", include_in_schema=False)
async def gold_sim_answer(request: Request) -> Response:
    """The owner's answer to a trade the simulation asked about, in the portal. Approving opens
    a simulated trade and needs their code (once; it stays fresh for a while); rejecting needs
    none. Never through Telegram."""
    st = state(request)
    approve = str((await request.form()).get("answer") or "") == "APPROVE"
    if approve:
        principal, form = await _owner(request)
    else:
        principal, form = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    try:
        decision = uuid.UUID(str(form.get("decision") or ""))
    except ValueError:
        raise ValidationFailedError("which trade?") from None
    async with st.db.transaction() as conn:
        await sim.answer(conn, decision, approve, principal.user_id, st.clock.now())
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/sim/stop", include_in_schema=False)
async def gold_sim_stop(request: Request) -> Response:
    """Stop it: every open simulated trade closes at HFM's price now (or the next one), and no
    new one opens. Stopping needs no code: it only takes risk away."""
    st = state(request)
    _, form = await authorize_form(request, Capability.MANAGE_APPROVED_POSITION)
    now = st.clock.now()
    async with st.db.transaction() as conn:
        account = _account(form)
        await sim.close_all(conn, account, now, "stopped by the owner")
        await sim.set_running(conn, account, False, "stopped by the owner", now)
    return RedirectResponse("/gold/sim", status_code=303)


@router.post("/gold/sim/resume", include_in_schema=False)
async def gold_sim_resume(request: Request) -> Response:
    st = state(request)
    _, form = await _owner(request)
    async with st.db.transaction() as conn:
        await sim.resume(conn, _account(form), st.clock.now())
    return RedirectResponse("/gold/sim", status_code=303)
