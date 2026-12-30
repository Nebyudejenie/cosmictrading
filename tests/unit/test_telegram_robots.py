"""S136: the robots' own messages in plain words (production, 2026-12-04, before: "AUTO TRADE …
on exness-demo-1 [SIMULATED · DEMO] … Rule HFM gold … on 1-hour bars", "confirmed by HFM",
"1.000000000000000000", "10004 Requote", five messages a trade). Every other account's messages
are unchanged."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from cosmic.gold import learning, loss_lock, robot_setup, trend_cd
from cosmic.gold.trend_test import BelowBest
from cosmic.notify.telegram import robots
from cosmic.notify.telegram.handlers import HELP
from cosmic.notify.telegram.robots import _edge_words, num, refused_reason
from cosmic.notify.telegram.runner import COMMANDS, notification_text
from cosmic.trading.adaptive_risk import EdgeStats, lcb_after_costs

pytestmark = pytest.mark.exness_market  # the robots on their own Exness demos, as shipped

B = {"account": "exness-demo-1", "account_ref": "exness-demo-1 [SIMULATED · DEMO]"}
A = {"account": "exness-demo-2", "account_ref": "exness-demo-2 [SIMULATED · DEMO]"}
TRADE = {
    "trade_code": "T-20261204-1VB6",
    "action": "SELL (open a short) 4 XAU at a limit of 3638.722 USD",
    "max_loss": "7.900000000000000000",
    "rule": "HFM gold, 1-minute entries in the 5- and 15-minute trend (probability model)",
    "bars": "1-hour bars",
    "side": "SELL",
    "effect": "OPEN",
    "quantity": "4.000000000000000000",
    "limit_price": "3638.722000000000000000",
    "stop_price": "3640.722",
    "take_profit": "3634.822",
}
FILL = {
    "client_order_id": "ct-T-20261204-1VB6-E",
    "status": "FILLED",
    "filled_qty": "4.000000000000000000",
    "avg_price": "3638.827000000000000000",
    "simulated": True,
    "purpose": "ENTRY",
    "side": "SELL",
}


def test_a_robots_trade_is_told_in_plain_words() -> None:
    sent = notification_text("auto_trade", {**B, **TRADE})
    assert sent == (
        "🤖 Robot B SELL · 4 oz gold · Exness demo\n"
        "Entry at least 3,638.722 · stop 3,640.722 · target 3,634.822\n"
        "Can lose at most 7.90 USD at its stop. Sent now: the fill follows."
    )
    filled = notification_text("order_fill", {**B, **FILL})
    assert filled == "✅ Robot B: filled 4 oz at 3,638.827 · Exness demo"
    closed = notification_text(
        "trade_closed",
        {**B, "trade_code": "T-20261204-1VB6", "realized_pnl": "-7.58", "auto": True},
    )
    assert closed == "❌ Robot B: LOSS -7.58 USD · trade T-20261204-1VB6 closed · Exness demo."
    for text in (sent, filled, closed):
        for word in ("HFM", "1-hour", "SIMULATED", "exness-demo-1", "ct-T-", "000000"):
            assert word not in text, (word, text)
    buy = notification_text("auto_trade", {**A, **TRADE, "side": "BUY", "quantity": "1"})
    assert buy.startswith("🤖 Robot A BUY · 1 oz gold · Exness demo\nEntry at most 3,638.722")


def test_a_stop_or_target_filling_is_said_by_the_close_message_not_on_its_own() -> None:
    for purpose in ("STOP_LOSS", "TAKE_PROFIT"):
        assert notification_text("order_fill", {**B, **FILL, "purpose": purpose}) == ""
    exit_ = notification_text("order_fill", {**B, **FILL, "purpose": "EXIT"})
    assert exit_ == "✅ Robot B: closed 4 oz at 3,638.827 · Exness demo"


def test_why_an_order_went_nowhere_is_said_in_plain_words() -> None:
    nothing = "Nothing opened, nothing lost."
    for reason, said in (
        ("10004 Requote", "the broker asked for a new price (a requote)"),
        (
            "not sent: its time to leave for the broker had passed (too late)",
            "it could not leave within 1 second of its decision (your speed rule)",
        ),
        (
            "not sent: DEMO execution is off for robot1 (Broker Connections)",
            "demo trading is switched off for its terminal (Broker Connections)",
        ),
    ):
        text = notification_text("order_rejected", {**B, "status": "REJECTED", "reason": reason})
        assert text == f"⛔ Robot B: its order was not placed: {said}. {nothing}"
    expired = notification_text(
        "order_not_filled",
        {
            **B,
            "side": "SELL",
            "quantity": "1.000000000000000000",
            "status": "EXPIRED",
            "reason": "bid below the limit (immediate or cancel)",
            "speed_total_ms": 587,
        },
    )
    assert expired == (
        "⏭️ Robot B: its SELL of 1 oz was not filled: the price moved past its entry allowance "
        f"in the moment it was sent. {nothing} It reached the market 587 ms after its decision."
    )
    assert (
        refused_reason(
            "LEARNING BUY 4 ounces at most 3728.58 …: refused: R10: venues differ by 59.8 bps "
            "(limit 50)"
        )
        == "the price check (R10: venues differ by 59.8 bps (limit 50))"
    )


def test_a_close_that_was_requoted_is_told_as_a_close() -> None:
    """The requote slice: a trade still open was told "Nothing opened, nothing lost", as if an
    entry had been refused; and a close done in part was told as a whole one."""
    refused = {**A, "status": "REJECTED", "purpose": "EXIT", "reason": "10004 Requote"}
    assert notification_text("order_rejected", refused) == (
        "⛔ Robot A: its close was not done: the broker asked for a new price (a requote). The "
        "trade is as it was, its stop-loss untouched."
    )
    part = {**A, **FILL, "purpose": "EXIT", "status": "EXPIRED", "filled_qty": "1.000000000"}
    assert notification_text("order_fill", part) == (
        "✅ Robot A: closed (part) 1 oz at 3,638.827 · Exness demo"
    )


def test_every_other_accounts_messages_are_unchanged() -> None:
    paper = {"account": "paper-main", "account_ref": "paper-main [SIMULATED · PAPER]"}
    fill = notification_text("order_fill", {**paper, **FILL})
    assert fill.startswith("Order ct-T-20261204-1VB6-E on paper-main [SIMULATED · PAPER]: FILLED")
    stop = notification_text("order_fill", {**paper, **FILL, "purpose": "STOP_LOSS"})
    assert stop.startswith("Order ct-T-20261204-1VB6-E")  # not skipped: no close message says it
    assert notification_text("auto_trade", {**paper, **TRADE}).startswith("AUTO TRADE")


def test_numbers_as_people_write_them() -> None:
    assert [num(v) for v in ("4.000000000000000000", "3638.827000", "100", "0.10", None)] == [
        "4",
        "3,638.827",
        "100",
        "0.1",
        "—",
    ]


def test_the_command_menu_and_the_help_lead_with_the_robots() -> None:
    assert [c for c, _ in COMMANDS][:2] == ["status", "robots"]
    assert all(c.islower() and c.isalpha() and 3 <= len(d) <= 256 for c, d in COMMANDS)
    assert HELP.startswith("Your robots and your money, on demand:\n/status")
    assert "/why" in HELP and "/stop <reason>" in HELP


def test_robot_b_s_card_calls_its_edge_proven_only_after_its_trades_costs() -> None:
    """Qodo's review of PR #4: Robot B's target-first rate is proven at its model's 2 to 1 but
    not after a trade's costs (about 1.76 to 1 on Exness): its card says it trades the probe,
    as its sizing does, until an entry of its own was sized as proven."""
    rate = EdgeStats(200, D("0.20"), D("0.05"), b=D(2))
    assert lcb_after_costs(rate, D("1.76")) < 0 < rate.lcb95
    said = _edge_words(rate)
    assert "not proven yet, so it trades its probe size" in said and ": proven" not in said
    assert "at its model's 2 to 1 before costs" in said
    assert ": proven, so it bets a quarter" in _edge_words(rate, sized={"kelly": "0.04"})
    assert ": not proven" not in _edge_words(EdgeStats(200, D("0.3"), D("0.1")))  # in R: as before


# ---- S151e: four robots in one message ---------------------------------------------------------

NOW = datetime(2026, 12, 29, 10, 15, 2, tzinfo=UTC)
LONG = "its demo's equity is far below its best and the reason goes on in many words " * 5


class _Conn:
    """A connection whose savepoints do nothing and whose counts are always 3."""

    @contextlib.asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def scalar(self, *_: object) -> int:
        return 3


def _standing(p: trend_cd.RobotProfile, **known: object) -> trend_cd.Standing:
    figures: dict[str, object] = {
        "equity": D("9876.54"),
        "balance": D("9876.54"),
        "day_start": D("10000"),
        "below": BelowBest(D("9876.54"), D("10250.50")),
        "streak": 0,
        "lock": 10,
    }
    return trend_cd.Standing(p=p, **{**figures, **known})  # type: ignore[arg-type]


def _four_robots(
    monkeypatch: pytest.MonkeyPatch, lock: loss_lock.Locked | None = None, **known: object
) -> None:
    """All four running with an open trade, each reason at its longest; ``lock``: Robots A's and
    B's accounts'; ``known``: what Robots C's and D's standing says instead."""
    specs = robot_setup.robots()
    assert [s.name for s in specs] == ["Robot A", "Robot B", "Robot C", "Robot D"]
    by_id = {uuid.uuid4(): s for s in specs}
    capital = D("10000")

    def answer(value: object) -> Callable[..., Awaitable[object]]:
        async def given(*_: object, **__: object) -> object:
            return value

        return given

    async def running(_c: object, _n: object, spec: robot_setup.Spec) -> list[object]:
        account_id = next(i for i, s in by_id.items() if s is spec)
        return [
            SimpleNamespace(
                id=uuid.uuid4(),
                account_id=account_id,
                strategy_key=spec.rule,
                capital=capital,
                # what START stores for C and D: never to be shown as a limit
                max_loss_per_trade=D("1000"),
                day_limit=D("3000"),
                total_limit=capital,
                risk_pct=D(2),
            )
        ]

    async def account(_c: object, *, account_id: uuid.UUID) -> object:
        return SimpleNamespace(
            id=account_id, kind="SANDBOX", broker_adapter=by_id[account_id].adapter
        )

    async def standing(_c: object, p: trend_cd.RobotProfile, *_: object) -> trend_cd.Standing:
        return _standing(p, **known)

    setup = SimpleNamespace(at=NOW, decision="SELL", action="REFUSED", reasons=[f"refused: {LONG}"])
    card = learning.Card(learning.TREND, 123, 45, 78, D("-12345.67"), r_net=D("-12.34"))
    results = SimpleNamespace(today=D("-123.46"), floating=D("-45.67"))
    controls_now = SimpleNamespace(status="PAUSED", status_reason=LONG)
    trade = [(uuid.uuid4(), D(68))]
    for owner, name, fake in (
        (robot_setup, "running", running),
        (robots, "get_account", account),
        (robots.md, "instrument_by_key", answer(SimpleNamespace(id=uuid.uuid4()))),
        (robots.sim, "price_now", answer(None)),
        (robots.trend_cd, "standing", standing),
        (robots.hfm_demo, "_held_entries", answer(trade)),
        (robots.hfm_demo, "balance_base", answer(capital)),
        (robots.controls, "get", answer(controls_now)),
        (robots.controls, "results", answer(results)),
        (robots.edge, "robot_a", answer(SimpleNamespace(stats=None))),
        (robots.edge, "robot_b", answer(None)),
        (robots.learning, "card", answer(card)),
        (robots.loss_lock, "of", answer(lock)),
        (robots, "_balance", answer((D("9900.12"), D("9876.54"), False))),
        (robots.venue_balance, "amounts", answer((D("5900.12"), D("4000")))),
        (robots, "_last_setup", answer(setup)),
        (robots, "_last_size", answer(None)),
        (robots.cent_book, "books", answer([])),
        (
            robots.cent_book,
            "summary",
            lambda _b: ["Robot A: " + "x" * 160, "Robot B: " + "x" * 160],
        ),
    ):
        monkeypatch.setattr(owner, name, fake)


async def test_four_robots_fit_one_message(monkeypatch: pytest.MonkeyPatch) -> None:
    _four_robots(monkeypatch)
    said = await robots.card(_Conn(), NOW)  # type: ignore[arg-type]
    assert len(said) <= 4096, len(said)
    assert [f"🤖 Robot {x} · Exness demo" in said for x in "ABCD"] == [True] * 4
    assert said.endswith("virtual money (demos).")
    assert "Robots A's and B's demo trades" in said
    d = said.split("🤖 Robot D")[1]
    assert "A trade risks 10 % of its balance: now at most 987.65 USD" in d
    assert "may still lose 2,876.54 today" in d
    assert "Stops for good at 2,050.10 USD (80 % below its best)" in d
    assert "4,000.00 USD of it was put in since START: it is not traded until OFF" in d
    assert "3,000.00" not in d and "1,000.00" not in d  # the amounts START stored


async def test_robots_a_and_b_locked_never_only_running_nor_may_still_lose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Robot B's demo was locked for six days while /robots said RUNNING (2026-12-23 to 29)."""
    _four_robots(monkeypatch, loss_lock.Locked(10, 10, NOW))
    said = await robots.card(_Conn(), NOW)  # type: ignore[arg-type]
    assert len(said) <= 4096 and said.endswith("virtual money (demos).")
    a, b = (said.split(f"🤖 Robot {x}")[1].split("🤖")[0] for x in "AB")
    for text in (a, b):
        assert ", locked after 10 losses in a row" in text.split("\n")[0]
        assert " USD · locked: opens nothing more on this demo\n" in text
        assert "may still lose" not in text


async def test_a_locked_robot_and_one_stopped_for_today_never_may_still_lose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for known, words in (
        ({"streak": 10}, "locked: opens nothing more on this demo"),
        ({"equity": D("7000")}, "stopped for today"),
        ({"below": BelowBest(D("2050"), D("10250"))}, "opens nothing more until a new START"),
    ):
        _four_robots(monkeypatch, **known)
        said = await robots.card(_Conn(), NOW)  # type: ignore[arg-type]
        d = said.split("🤖 Robot D")[1]
        assert f" USD · {words}\n" in d and "may still lose" not in d, words


async def test_a_figure_not_known_is_unknown_and_one_robots_fault_hides_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _four_robots(monkeypatch, equity=None, balance=None, day_start=None, below=None)
    said = await robots.card(_Conn(), NOW)  # type: ignore[arg-type]
    d = said.split("🤖 Robot D")[1]
    assert "now at most UNKNOWN USD" in d and "may still lose UNKNOWN today" in d
    assert "Stops for good at UNKNOWN USD" in d
    for x in "ABCD":  # no price now: never a result worked out from a price of 0
        assert "\nFloating now UNKNOWN USD\n" in said.split(f"🤖 Robot {x}")[1].split("🤖")[0], x

    async def broken(*_: object, **__: object) -> None:
        raise RuntimeError("not for the owner")

    monkeypatch.setattr(robots.trend_cd, "standing", broken)
    said = await robots.card(_Conn(), NOW)  # type: ignore[arg-type]
    assert "🤖 Robot A · Exness demo" in said and "🤖 Robot B · Exness demo" in said
    assert "🤖 Robot C: could not be read now" in said and "not for the owner" not in said


def test_robots_c_and_d_say_all_that_stops_them_while_running() -> None:
    ctl = SimpleNamespace(status="RUNNING")
    said = {
        "RUNNING": _standing(trend_cd.ROBOT_C),
        "RUNNING, locked after 10 losses in a row": _standing(trend_cd.ROBOT_C, streak=10),
        "RUNNING, its day's result unknown now": _standing(trend_cd.ROBOT_C, day_start=None),
    }
    for words, st in said.items():
        assert robots.share_state(st, ctl) == words  # type: ignore[arg-type]
    lost = _standing(trend_cd.ROBOT_C, equity=D("9388"))
    whole = (
        "stopped for today: lost 612.00 of at most 600.00; it starts again by itself at 00:00 UTC"
    )
    assert robots.share_state(lost, ctl) == f"RUNNING, {whole}"  # type: ignore[arg-type]
    locked = replace(lost, streak=10)  # the longest: still whole on one line
    assert robots.short(robots.share_state(locked, ctl), robots.LINE_WIDTH).endswith(  # type: ignore[arg-type]
        "it starts again by itself at 00:00 UTC"
    )
    # one more full loss no longer fits in the day: said, unless a trade is still open
    full = _standing(trend_cd.ROBOT_C, equity=D("9460"), balance=D("9460"))
    said = robots.share_state(full, ctl)  # type: ignore[arg-type]
    assert said.startswith("RUNNING, 60.00 of today's limit is left") and len(said) <= 160
    assert robots.share_state(full, ctl, held=True) == "RUNNING"  # type: ignore[arg-type]
    assert "its controls are missing" in robots.share_state(lost, None)


def test_only_an_answer_too_long_for_one_message_is_cut() -> None:
    fits = "x" * 4096
    assert robots.fitted(fits) == fits
    long = robots.fitted("\n".join(["y" * 1000] * 5 + ["the end"]))
    assert len(long) <= 4096 and long.endswith("\nthe end")
