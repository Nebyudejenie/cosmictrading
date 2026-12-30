"""Telegram bot process: outbound long polling (no webhook) + outbox delivery (ADR-016)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import ColumnElement, Row, and_, exists, or_, select, update

from cosmic.core.clock import SystemClock
from cosmic.core.config import Settings
from cosmic.core.errors import ConfigError
from cosmic.core.logs import get_logger
from cosmic.core.redaction import scrub_text
from cosmic.db.engine import Database
from cosmic.db.schema import notifications, users
from cosmic.db.schema_trading import broker_connections
from cosmic.notify import categories
from cosmic.notify.alerts import FIELDS, LABELS, alert_from_payload, alert_headline
from cosmic.notify.telegram import choices, codes, lessons, race_chart
from cosmic.notify.telegram.handlers import Reply, TelegramHandlers, Update
from cosmic.notify.telegram.mask import mask
from cosmic.notify.telegram.menu import fits
from cosmic.notify.telegram.robots import robot_text
from cosmic.notify.telegram.screens import learn
from cosmic.ops.heartbeat import beat
from cosmic.reporting import race
from cosmic.trading.services import TradingServices

log = get_logger(__name__)
OUTBOX_INTERVAL = 5
# S141e2 (the owner's decision of 2026-12-23): a message that cannot be sent is tried again after
# 30 s, then 1, 2, 4 and 5 minutes: six tries over about 12 minutes, so a short internet drop
# delays it instead of losing it. Only then is it FAILED (``ops.watchdog`` judges failures).
RETRY_GAPS = (
    timedelta(seconds=30),
    timedelta(minutes=1),
    timedelta(minutes=2),
    timedelta(minutes=4),
    timedelta(minutes=5),
)
TRIES = len(RETRY_GAPS) + 1
# A send that hangs (a drop where connections stall, not fail) waits at most SEND_TIMEOUT, and a
# batch stops after BATCH_SECONDS: the bot's heartbeat, written between batches, never falls
# silent for a slow Telegram (the review of S141e2; the "bot silent" alarm is 5 minutes).
SEND_TIMEOUT = 15
DELETE_TIMEOUT = 5  # T6: the message with a code; tried twice
BATCH_SECONDS = 60.0


def due(attempts: int, tried_at: datetime | None, now: datetime) -> bool:
    """Whether a waiting message is tried now: at once the first time, then after its gap."""
    if tried_at is None or attempts <= 0:
        return True
    return now - tried_at >= RETRY_GAPS[min(attempts, len(RETRY_GAPS)) - 1]


def _due_clause(now: datetime) -> ColumnElement[bool]:
    """``due`` in SQL, so waiting messages never crowd the due ones out of a batch."""
    clauses: list[ColumnElement[bool]] = [
        notifications.c.tried_at.is_(None),
        notifications.c.attempts <= 0,
    ]
    for i, gap in enumerate(RETRY_GAPS, start=1):
        last = i == len(RETRY_GAPS)
        count = notifications.c.attempts >= i if last else notifications.c.attempts == i
        clauses.append(and_(count, notifications.c.tried_at <= now - gap))
    return or_(*clauses)


def _markup(reply: Reply) -> InlineKeyboardMarkup | None:
    if not reply.buttons:
        return None
    if not fits(reply.buttons):  # T1: Telegram would refuse the whole message; the text still goes
        log.warning("telegram_button_too_long", buttons=sum(len(r) for r in reply.buttons))
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in reply.buttons
        ]
    )


# Telegram's command menu (S136): what the owner sees when they type "/" or open the menu.
COMMANDS = (
    ("status", "Everything on one screen"),
    ("robots", "Your robots now: balance, risk, today, open trade"),
    ("start", "The button menu"),
    ("robot", "One robot's card: add A, B, C or D"),
    ("trades", "The open trades: entry, stop, target, result now"),
    ("today", "What each robot made today"),
    ("week", "What each robot made this week"),
    ("race", "The robots side by side"),
    ("why", "Why a robot did or did not trade"),
    ("lasttrade", "How the last trade went"),
    ("health", "The system's parts, the red ones first"),
    ("gold", "Gold as the robots see it: price, range, trends"),
    ("news", "The next news windows, in your time"),
    ("lesson", "The lesson of the day, with a question"),
    ("explain", "A trading word in simple English: add the word"),
    ("pause", "Pause a robot, no new trades: add A, B, C or D"),
    ("resume", "End a pause you made, with your code: add A to D"),
    ("alerts", "Choose your messages and quiet hours"),
    ("approvals", "Trades waiting for your decision"),
    ("stop", "Emergency stop: no new trades (add a reason)"),
    ("help", "What this bot can do"),
)
KNOWN_EVERY = 300.0  # seconds between two readings of the stored logins (``Masker``)


class Masker:
    """The last step before Telegram (T1): every message masked (``mask.mask``), with the MT5
    logins the portal stores read again every few minutes. They are read only for this; a
    failed reading keeps the last ones, and the plain rule (long numbers) holds anyway."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.known: frozenset[str] = frozenset()
        self.read_at: float | None = None

    async def __call__(self, text: str) -> str:
        if self.read_at is None or time.monotonic() - self.read_at > KNOWN_EVERY:
            self.read_at = time.monotonic()
            try:
                async with self.db.connect() as conn:
                    rows = await conn.execute(select(broker_connections.c.login).distinct())
                    self.known = frozenset(str(r.login) for r in rows)
            except Exception as exc:
                log.warning("telegram_logins_unread", error=type(exc).__name__)
        return mask(text, self.known)


def in_one_width(text: str, table: tuple[int, int]) -> str:
    """The message as Telegram's HTML, its lines ``table`` (first..last) in one width, so the
    columns stand under each other; every line escaped. Made after the masking, which keeps the
    number of lines."""
    lines = [escape(line, quote=False) for line in text.split("\n")]
    first, last = table
    head, rows, tail = lines[:first], lines[first : last + 1], lines[last + 1 :]
    return "\n".join([*head, "<pre>" + "\n".join(rows) + "</pre>", *tail])


def written(text: str, r: Reply) -> tuple[str, dict[str, Any]]:
    """The reply's masked text as Telegram gets it, a table's lines in one width."""
    return (text, {}) if r.table is None else (in_one_width(text, r.table), {"parse_mode": "HTML"})


async def send(bot: Bot, masker: Masker, r: Reply, **kw: Any) -> None:
    """One reply as a new message, masked."""
    text = await masker(r.text)
    if r.photo is not None:
        photo = BufferedInputFile(r.photo, "robot-race.png")
        await bot.send_photo(r.chat_id, photo, caption=text, reply_markup=_markup(r), **kw)
        return
    text, how = written(text, r)
    await bot.send_message(r.chat_id, text, reply_markup=_markup(r), **how, **kw)


async def drawn(kind: str, payload: dict[str, Any]) -> bytes | None:
    """The picture of the robots' race, drawn beside the bot's loop; None for every other
    message, and when it cannot be drawn (its words are then sent alone)."""
    if kind != race.CHART_KIND:
        return None
    try:
        return await asyncio.to_thread(race_chart.png, payload["chart"])
    except Exception as exc:
        log.warning("race_chart_not_drawn", error=type(exc).__name__)
        return None


def table_of(payload: dict[str, Any]) -> tuple[int, int] | None:
    """The lines of a stored message that are its table (``race.message``); None: it has none."""
    lines = payload.get("table")
    if not isinstance(lines, list) or len(lines) != 2 or not all(type(n) is int for n in lines):
        return None
    first, last = lines
    return (first, last) if 0 <= first <= last else None


CODE_LEFT = (
    "I could not delete your message with the code: please delete it yourself. A code works once, "
    "and for about a minute only."
)


async def _deleted(bot: Bot, chat_id: int, message_id: int) -> bool:
    try:
        await bot.delete_message(chat_id, message_id, request_timeout=DELETE_TIMEOUT)
    except Exception as exc:
        if "not found" in str(exc).lower():  # it is gone: a try that seemed to fail did it
            return True
        log.warning("telegram_code_not_deleted", error=type(exc).__name__)
        return False
    return True


async def answer(
    bot: Bot, masker: Masker, handlers: TelegramHandlers, u: Update, message_id: int
) -> None:
    """One message from the owner. One that holds a code is deleted from the chat at once, asked for
    or not (T6, their answer of 2026-12-25: "the bot deletes that message at once"), and handled
    meanwhile, so a slow Telegram holds nothing up. A deletion that failed is tried once more after
    the answer; when it fails again the owner is told, whatever became of the answer."""
    deleting: asyncio.Task[bool] | None = None
    if codes.held(u.text or ""):
        deleting = asyncio.create_task(_deleted(bot, u.chat_id, message_id))
        await asyncio.sleep(0)  # it leaves before anything else is done
    try:
        for r in await handlers.handle(u):
            await send(bot, masker, r)
    finally:
        gone = deleting is None or await deleting or await _deleted(bot, u.chat_id, message_id)
        if not gone:
            await send(bot, masker, Reply(u.chat_id, CODE_LEFT))


async def show(bot: Bot, masker: Masker, r: Reply) -> str | None:
    """One answer to a button: in place of the pressed message when the reply says so (``edit``),
    else as a new message. Gives back what the button's spinner says: "Up to date" when the
    screen has not changed (nothing is sent: Refresh pressed twice never floods the chat)."""
    if r.edit is not None:
        try:
            text, how = written(await masker(r.text), r)
            await bot.edit_message_text(
                text, chat_id=r.chat_id, message_id=r.edit, reply_markup=_markup(r), **how
            )
            return None
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return "Up to date"
            log.info("telegram_edit_failed", error=type(exc).__name__)
        except Exception as exc:  # a message too old to edit, deleted: a new one says it
            log.info("telegram_edit_failed", error=type(exc).__name__)
    await send(bot, masker, r)
    return None


def notification_text(kind: str, payload: dict[str, Any]) -> str:
    """The message for one notification; "" when another message says it (recorded SKIPPED)."""
    robot = robot_text(kind, payload)  # S136: a robot's own demo, in plain words
    if robot is not None:
        return robot
    alert = alert_from_payload(payload)
    if alert is not None:  # every alert answers the same six questions (TRD-33)
        head = f"{alert['severity']}: {alert_headline(alert)}"
        return "\n".join([head] + [f"{LABELS[f]}: {alert[f]}" for f in FIELDS])
    if kind in ("daily_report", "weekly_report", "monthly_report", race.KIND, race.CHART_KIND):
        return str(payload.get("text") or "")
    if kind == lessons.KIND:  # T8: as /lesson shows it; its answers are its buttons
        return learn.daily(payload)
    if kind == choices.SUMMARY:
        return str(payload.get("text") or "")
    # Newer payloads name the account with its environment (DIR-02); older ones only say whether
    # they were simulated.
    ref = payload.get("account_ref")
    on = f" on {ref}" if ref else ""
    sim = "" if ref else (" [SIMULATED]" if payload.get("simulated") else "")
    if kind == "order_fill":
        env = str(ref or "")
        where = (
            "confirmed by the broker: demo, virtual money"
            if env.endswith("· DEMO]")
            else "SIMULATED, not sent to a broker"
            if env.endswith("· PAPER]")
            else "broker-confirmed"
        )
        return (
            f"Order {payload.get('client_order_id')}{on}: {payload.get('status')} "
            f"{payload.get('filled_qty')} @ {payload.get('avg_price')}{sim} ({where})"
        )
    if kind in ("order_acknowledged", "order_rejected"):
        order, status = payload.get("client_order_id"), payload.get("status")
        why = f" {payload['reason']}" if payload.get("reason") else ""
        return f"Order {order}{on}: {status}{sim}.{why}"
    if kind == "trade_closed":
        pnl = payload.get("realized_pnl")
        if payload.get("instrument"):  # newer payloads: say plainly whether it won
            try:
                value = Decimal(str(pnl))
            except (InvalidOperation, ValueError):
                value = Decimal(0)
            outcome = "WIN" if value > 0 else ("LOSS" if value < 0 else "EVEN")
            mark = {"WIN": "✅", "LOSS": "❌", "EVEN": "➖"}[outcome]
            auto = "auto-trade " if payload.get("auto") else "trade "
            over = payload.get("over_plan")
            past = (
                f" It lost {Decimal(str(over)):,.2f} more than the "
                f"{Decimal(str(payload['planned_max_loss'])):,.2f} planned at its stop: the plan "
                "leaves out the overnight swap and a price that jumps past the stop."
                if over is not None and payload.get("planned_max_loss") is not None
                else ""
            )
            if payload.get("by_owner"):  # S141c: closed by the owner by hand in MT5
                part = (
                    " in part (the rest by its own exit)" if payload.get("by_owner_in_part") else ""
                )
                return (
                    f"✋ Closed by the owner in MT5{part}, result {value:+,.2f} "
                    f"{payload.get('currency', '')}: {payload['instrument']} {auto}"
                    f"{payload.get('trade_code')}{on} (after fees)."
                )
            return (
                f"{mark} {outcome} {value:+,.2f} {payload.get('currency', '')}: "
                f"{payload['instrument']} {auto}{payload.get('trade_code')}{on} closed "
                f"(after fees).{past}"
            )
        return f"{payload.get('trade_code')}{on} closed. Realised P&L after fees: {pnl}{sim}"
    if kind in ("auto_trade_soon", "gold_sim", "manual_setup"):
        return str(payload.get("text") or "")
    if kind == "mandate_changed":
        return str(payload.get("text") or "")
    if kind == "auto_trade":
        # An exit has no loss at a stop to state (audit 2026-11-03: it read "at most None").
        loss = (
            f" Loss at the stop at most {payload['max_loss']}."
            if payload.get("max_loss") is not None
            else ""
        )
        return (
            f"AUTO TRADE {payload.get('trade_code')}{on}: {payload.get('action')}.{loss} Rule "
            f"{payload.get('rule')} on {payload.get('bars') or '1-hour bars'}, "
            "approved under your demo mandate (a forward test, not a proven edge). Sent now: "
            "whether it is filled follows in its own message."
        )
    if kind == "order_not_filled":
        side = "sell" if payload.get("side") == "SELL" else "buy"
        at = f" at the limit {payload['limit_price']}" if payload.get("limit_price") else ""
        why = f": {payload['reason']}" if payload.get("reason") else ""
        fast = (
            f" The order reached the market {payload['speed_total_ms']} ms after its decision."
            if payload.get("speed_total_ms")
            else ""
        )
        moved = (
            " The price had moved past the limit that keeps your loss within its maximum."
            if "limit" in str(payload.get("reason") or "")
            else ""
        )
        return (
            f"NOT FILLED — {payload.get('trade_code') or payload.get('client_order_id')}{on}: "
            f"the {side} of {payload.get('quantity')}{at} was not filled "
            f"({payload.get('status')}){why}. Nothing opened, nothing lost.{moved}{fast}"
        )
    if kind == "auto_trade_skipped":
        code = f" {payload['trade_code']}" if payload.get("trade_code") else ""
        return (
            f"Auto-trader skipped{code}{on}: {payload.get('action')}. Why: {payload.get('reason')}"
        )
    if kind == "proposal_expired":
        return f"Proposal {payload.get('trade_code', '')}{on} expired without a decision."
    return f"{kind}: {payload.get('trade_code', '')}{on}"


class Quiet:
    """Whether quiet hours may have held back a message nobody has counted for the owner yet; after
    a start of the bot, perhaps (T8)."""

    def __init__(self) -> None:
        self.waiting = True


async def _choices(db: Database) -> dict[uuid.UUID, choices.Choices]:
    """What each user chose. When it cannot be read, nothing: every message is sent."""
    try:
        async with db.connect() as conn:
            return await choices.read(conn)
    except Exception as exc:
        log.warning("telegram_choices_unread", error=type(exc).__name__)
        return {}


async def _count_the_quiet(db: Database, quiet: Quiet, now: datetime) -> None:
    """The one line after quiet hours, never in the way of the messages themselves."""
    try:
        async with db.transaction() as conn:
            quiet.waiting = await choices.while_quiet(conn, now)
    except Exception as exc:
        log.warning("telegram_quiet_not_counted", error=type(exc).__name__)


async def _deliver(
    bot: Bot, masker: Masker, handlers: TelegramHandlers, n: Row[Any], held: str | None
) -> dict[str, Any]:
    """One due message sent, or not: what its row then says (its status, and why)."""
    last = n.attempts + 1 >= TRIES
    try:
        said = "" if n.kind == "approval_requested" else notification_text(n.kind, n.payload)
        if n.kind != "approval_requested" and not said:
            # S136: said by the message that follows (a trade's close)
            return {"status": "SKIPPED", "last_error": "said by the close message"}
        if held is not None:  # T8: the owner's own choice
            return {"status": "SKIPPED", "last_error": held}
        if n.telegram_user_id is None:
            raise RuntimeError("user is no longer linked")
        if n.kind == "approval_requested":
            reply = await handlers._proposal_message(
                n.telegram_user_id, uuid.UUID(n.payload["intent_id"])
            )
        else:
            reply = Reply(
                n.telegram_user_id,
                said,
                learn.buttons_of(n.payload) if n.kind == lessons.KIND else [],
                table=table_of(n.payload),
                # the last try sends the words alone: a picture Telegram does not take (a slow
                # line, a refusal) never costs the owner its words too
                photo=None if last else await drawn(n.kind, n.payload),
            )
        await send(bot, masker, reply, request_timeout=SEND_TIMEOUT)
        return {"status": "SENT"}
    except Exception as exc:  # delivery failures are recorded, never hidden
        return {
            "status": "FAILED" if last else "PENDING",
            "last_error": scrub_text(str(exc))[:500],
        }


def _first_untried() -> ColumnElement[bool]:
    """A later message of a report (``part``, S151d) while an earlier one of the same report has
    not been tried yet: they go out in order. Once the first was tried, both are retried in
    step, so neither outlives the watchdog's limit (``watchdog.STUCK``) waiting for the other."""
    earlier = notifications.alias("earlier")
    held = exists().where(
        earlier.c.user_id == notifications.c.user_id,
        earlier.c.channel == notifications.c.channel,
        earlier.c.kind == notifications.c.kind,
        earlier.c.created_at == notifications.c.created_at,
        earlier.c.status == "PENDING",
        earlier.c.attempts == 0,
        earlier.c.payload.has_key("part"),
        earlier.c.id < notifications.c.id,
    )
    return and_(notifications.c.payload.has_key("part"), held)


async def deliver_outbox(
    bot: Bot,
    db: Database,
    handlers: TelegramHandlers,
    now: datetime | None = None,
    masker: Masker | None = None,
    quiet: Quiet | None = None,
) -> int:
    """Send the Telegram messages that are due (``due``), oldest first, 20 at most; a report's
    second message is not tried before its first has been (``_first_untried``). One the owner
    switched off, or that comes in their quiet hours, is recorded SKIPPED instead (T8,
    ``choices``). ``now`` is for tests: each try is stamped with it; otherwise with the clock at
    the try."""
    sent = 0
    clock = SystemClock()
    masker = masker or Masker(db)

    def stamp() -> datetime:
        return clock.now() if now is None else now

    async with db.connect() as conn:
        rows = list(
            await conn.execute(
                select(notifications, users.c.telegram_user_id)
                .join(users, users.c.id == notifications.c.user_id)
                .where(
                    notifications.c.channel == "TELEGRAM",
                    notifications.c.status == "PENDING",
                    _due_clause(stamp()),
                    ~_first_untried(),
                )
                .order_by(notifications.c.created_at, notifications.c.id)
                .limit(20)
            )
        )
    chosen = await _choices(db) if any(categories.of(n.kind, n.payload) for n in rows) else {}
    began = time.monotonic()
    for n in rows:
        if time.monotonic() - began > BATCH_SECONDS:
            break  # the rest wait for the next batch, untried
        held = chosen.get(n.user_id, choices.EVERYTHING).silent(n.kind, n.payload, stamp())
        values = await _deliver(bot, masker, handlers, n, held)
        if values["status"] == "SENT":
            values["sent_at"] = stamp()
            sent += 1
        if quiet is not None and values.get("last_error") == categories.QUIET:
            quiet.waiting = True
        async with db.transaction() as conn:
            await conn.execute(
                update(notifications)
                .where(notifications.c.id == n.id, notifications.c.status == "PENDING")
                .values(
                    attempts=notifications.c.attempts + 1,
                    tried_at=stamp(),
                    **values,
                )
            )
    if quiet is not None and quiet.waiting:
        await _count_the_quiet(db, quiet, stamp())
    return sent


async def run_bot(settings: Settings) -> int:
    if settings.telegram_bot_token is None:
        raise ConfigError(
            "COSMIC_TELEGRAM_BOT_TOKEN is not configured; Telegram stays disabled (B-05)"
        )
    db = Database.from_settings(settings)
    clock = SystemClock()
    handlers = TelegramHandlers(db, clock, settings, TradingServices.build(db, clock, settings))
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    dp = Dispatcher()
    masker = Masker(db)
    quiet = Quiet()

    @dp.message()
    async def on_message(message: Message) -> None:
        if message.chat.type != "private":  # approvals happen only in private chats
            with contextlib.suppress(Exception):
                await bot.leave_chat(message.chat.id)  # never stay in groups or channels
            return
        if message.from_user is None:
            return
        upd = Update(
            message.from_user.id, message.chat.id, message.chat.type, text=message.text or ""
        )
        await answer(bot, masker, handlers, upd, message.message_id)

    @dp.edited_message()
    async def on_edit(message: Message) -> None:
        """An earlier message, changed. Only a code put into one matters (T6): it is deleted and
        used up like any other, and never acted on."""
        if message.from_user is None or message.chat.type != "private":
            return
        text = message.text or ""
        if codes.held(text):
            upd = Update(message.from_user.id, message.chat.id, "private", text, edited=True)
            await answer(bot, masker, handlers, upd, message.message_id)

    @dp.callback_query()
    async def on_callback(query: CallbackQuery) -> None:
        said: str | None = None
        try:
            if query.message is None:
                return
            upd = Update(
                query.from_user.id,
                query.message.chat.id,
                query.message.chat.type,
                callback_data=query.data or "",
                message_id=query.message.message_id,
            )
            for r in await handlers.handle(upd):
                said = await show(bot, masker, r) or said
        finally:  # the button's spinner always stops
            with contextlib.suppress(Exception):
                await query.answer(said)

    bot_id = f"{socket.gethostname()}-{os.getpid()}-bot"
    started = clock.now()
    try:  # S136: the command menu; never in the way of the bot starting
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS])
    except Exception as exc:
        log.warning("telegram_commands_not_set", error=type(exc).__name__)

    async def outbox_loop() -> None:
        while True:
            try:
                await deliver_outbox(bot, db, handlers, masker=masker, quiet=quiet)
                async with db.transaction() as conn:  # liveness + "Telegram is configured"
                    await beat(
                        conn,
                        worker_id=bot_id,
                        process="bot",
                        started_at=started,
                        now=clock.now(),
                        info={"integrations": {"telegram": "CONFIGURED"}},
                    )
                if settings.heartbeat_file is not None:  # container healthcheck
                    try:
                        settings.heartbeat_file.touch()
                    except OSError:
                        log.warning("heartbeat_file_unwritable")
            except Exception as exc:
                log.warning("outbox_error", error=type(exc).__name__)
            await asyncio.sleep(OUTBOX_INTERVAL)

    task = asyncio.create_task(outbox_loop())
    try:
        await dp.start_polling(bot, allowed_updates=["message", "edited_message", "callback_query"])
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await db.dispose()
    return 0
