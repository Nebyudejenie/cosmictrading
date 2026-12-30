"""Telegram update handling (V6 §1823). Pure logic over domain services; no aiogram here.

* Private chats only; the sender's immutable user ID must be linked to an active user, and
  only the OWNER is served (T1, the owner's rule of 2026-12-25: "owner-only").
* /start opens a button menu (``menu``); its screens come from one registry (``screens``), each
  read-only and within Telegram's limits; a press opens its screen in the same message.
* Buttons carry opaque references (intent IDs, challenge IDs, a robot's letter) — never
  credentials.
* Control (T6, the owner's answer of 2026-12-25): /pause and /stop act on their CONFIRM button; only
  /resume takes an authenticator code, in a message the runner deletes at once (``codes``).
* Approval happens in the portal (the owner, 2026-11-04: never an authenticator code typed into
  Telegram for a trade): the button says where. Only with ``telegram_approvals`` on: APPROVE EXACT
  TRADE → confirmation screen → CONFIRM → (TOTP code, default on). Free text such as "ok" or "looks
  good" is never treated as approval. Rejecting and the emergency stop work here either way.
* Whatever fails is said (``FAILED``): a press never ends in silence.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from sqlalchemy import select

from cosmic.audit.service import Actor
from cosmic.core.clock import Clock
from cosmic.core.config import Settings
from cosmic.core.errors import CosmicError
from cosmic.core.logs import get_logger
from cosmic.db.engine import Database
from cosmic.db.schema_execution import approval_challenges, trade_intents
from cosmic.identity.capabilities import Capability, Role
from cosmic.identity.ratelimit import RateLimiter
from cosmic.identity.service import Principal
from cosmic.notify.telegram import choices, codes, control, menu, screens
from cosmic.notify.telegram import format as fmt
from cosmic.notify.telegram.linking import link, principal_for_telegram
from cosmic.notify.telegram.screens import alerts
from cosmic.notify.telegram.screens import control as questions
from cosmic.notify.telegram.screens.common import Shown
from cosmic.notify.telegram.screens.facts import letter_of
from cosmic.reporting import decision
from cosmic.trading import approvals, queries
from cosmic.trading.proposals import get_intent, latest_packet
from cosmic.trading.services import TradingServices

Button = tuple[str, str]
log = get_logger(__name__)
PENDING_TTL = timedelta(minutes=3)
# S136: under /robots, to look again or ask why (T1: they open in the same message); T3: each
# robot's own card
ROBOT_BUTTONS: list[list[Button]] = [
    [(f"Card {label}", ref) for label, ref in menu.letters("robot")],
    [("🔄 Refresh", menu.data("robots")), ("❓ Why no trade?", menu.data("why"))],
    [("☰ Menu", menu.MENU)],
]
HELP = (
    "Your robots and your money, on demand:\n"
    "/status — everything on one screen: your robots, the system, the price, the next news\n"
    "/robots — your robots now: balance, what a trade risks, today, open trade, record\n"
    "/robot A (or B, C, D) — one robot's card: its rule, risk, limits and results\n"
    "/trades — the open trades: entry, stop, target and result now\n"
    "/today and /week — what each robot made, and together\n"
    "/race — the robots side by side: change, trades, wins, worst fall\n"
    "/why A (or B, C, D) — why it did or did not trade; /why alone: all of them\n"
    "/lasttrade — how the last trade went, and why it ended\n"
    "/gold — gold as the robots see it: price, today's range, trends (facts, no advice)\n"
    "/health — the system's parts, those that need a look first\n"
    "/news — the next news windows, in your time\n"
    "/explain spread (or another word) — a trading word in simple English\n"
    "/lesson — the lesson of the day, with a question\n"
    "/pause A (or B, C, D) — that robot opens no new trade; one button, no code\n"
    "/resume A — end a pause you made; with your 6-digit code, deleted at once\n"
    "/alerts — which messages you get, and your quiet hours; safety alarms always come\n"
    "/approvals — trades waiting for your decision\n"
    "/stop <reason> — emergency stop: no new trades (open trades keep their stops)\n"
    "/start — the button menu, so you need not type.\n"
    "Each robot trade is told as it happens: sent, filled or not (and why), and its result. "
)
OWNER_ONLY = "This bot serves the owner only."
FAILED = (
    "Something went wrong here, so nothing is confirmed. Look at the portal: it shows what is true "
    "now. If this was the emergency stop, press its button again, or press it there."
)
NO_CODE_ASKED = "No code was asked for, so nothing was done. To end a pause: /resume."
USED_UP = "The code beside it did nothing, and it is used up: wait for the app's next one."
ALONE = "Nothing was done. Send the 6 digits alone, as a message of their own. " + (
    "Those are used up: wait for the app's next code."
)
EDITED = "I act on new messages only, never on a changed one. Nothing was done."
TOO_MANY = "Too many presses; wait a minute and press again."
# T1 (the owner's choice of 2026-12-25): the old boards left Telegram; the portal keeps them.
MOVED = {
    "/trader": "the Trader page",
    "/rehearsal": "the Rehearsal page",
    "/golive": "the Go live page",
}
# Screens a minute, at most: a stuck button never floods the database. /pause and /resume are
# counted apart (T6), so no other press uses them up; the emergency stop is never counted.
PRESSES = 30
MENU_STOP_REASON = "from the Telegram menu"


@dataclass(frozen=True)
class Update:
    user_id: int
    chat_id: int
    chat_type: str  # private | group | supergroup | channel
    text: str | None = None
    callback_data: str | None = None
    message_id: int | None = None  # T1: the message a pressed button is on
    edited: bool = False  # T6: an earlier message, changed now: never acted on


@dataclass(frozen=True)
class Reply:
    chat_id: int
    text: str
    buttons: list[list[Button]] = field(default_factory=list)
    edit: int | None = None  # T1: shown in place of this message (a menu press), else a new one
    table: tuple[int, int] | None = None  # S151f: its lines first..last are a table (one width)
    photo: bytes | None = None  # S151f: a picture (PNG); the text is then its caption


@dataclass
class _Pending:
    kind: str  # "approve" | "stop" | "resume"
    ref: str  # the challenge, the stop's reason, or the robot's letter
    packet_hash: str
    expires_at: datetime
    subject: str = ""  # the trade, its account and environment, for the final reply


def command(text: str) -> tuple[str, str]:
    """A command and what follows it: "/robot@CosmicBot  A" gives ("/robot", "A")."""
    head, _, rest = text.strip().partition(" ")
    return head.split("@", 1)[0].lower(), rest.strip()


def _uuid_or_none(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


class TelegramHandlers:
    def __init__(
        self, db: Database, clock: Clock, settings: Settings, trading: TradingServices
    ) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.trading = trading
        self._pending: dict[int, _Pending] = {}  # what the owner's next code is for
        self._stops: dict[int, _Pending] = {}  # apart: nothing asked meanwhile undoes a stop
        self._presses = RateLimiter(PRESSES, 60)
        self._acts = RateLimiter(PRESSES, 60)  # /pause and /resume
        self._cache = screens.Cache()

    async def handle(self, u: Update) -> list[Reply]:
        if u.chat_type != "private":
            return []  # never act on group/channel messages
        try:
            return await self._handle(u, (u.text or "").strip())
        except Exception as exc:  # never silent: a press that failed must not look done
            log.error("telegram_update_failed", error=type(exc).__name__)
            return [Reply(u.chat_id, FAILED)]

    async def _handle(self, u: Update, text: str) -> list[Reply]:
        if text.startswith("/link"):
            return [await self._link(u, text)]
        async with self.db.connect() as conn:
            principal = await principal_for_telegram(conn, u.user_id)
        if principal is None:
            return [
                Reply(
                    u.chat_id,
                    "This bot only serves its linked operator. Link your account from the portal.",
                )
            ]
        if Role.OWNER not in principal.roles:  # T1: whatever else the user may do in the portal
            return [Reply(u.chat_id, OWNER_ONLY)]
        try:
            if u.callback_data:
                return await self._callback(u, principal, u.callback_data)
            if u.edited:  # only one that holds a code comes here (``runner``)
                await self._use_up(principal, codes.held(text))
                return [Reply(u.chat_id, EDITED)]
            return await self._text(u, principal, text)
        except CosmicError as exc:
            return [Reply(u.chat_id, f"Not done: {exc.message}")]

    # ---- text ---------------------------------------------------------------------------

    async def _link(self, u: Update, text: str) -> Reply:
        parts = text.split()
        if len(parts) != 2:
            return Reply(u.chat_id, "Usage: /link CODE (create the code in the portal)")
        try:
            async with self.db.transaction() as conn:
                await link(conn, code=parts[1], telegram_user_id=u.user_id, now=self.clock.now())
        except CosmicError as exc:
            return Reply(u.chat_id, f"Not linked: {exc.message}")
        return Reply(u.chat_id, "Linked. You will receive proposals and alerts here.")

    async def _use_up(self, p: Principal, code: str) -> None:
        """A code nobody asked for, or not sent alone: it does nothing here, and is no longer good
        in the portal either. Whether it was right is never said, and a failure here stops
        nothing."""
        try:
            await codes.check(self.db, self.settings, p, code, self.clock.now(), codes.NOT_ASKED)
        except Exception as exc:
            log.warning("telegram_code_not_used_up", error=type(exc).__name__)

    async def _text(self, u: Update, p: Principal, text: str) -> list[Reply]:
        code = codes.typed(text)
        if code:
            return [await self._code(u, p, code)]
        beside = codes.held(text)  # six digits among other words: used for nothing, never repeated
        cmd, args = command(codes.without(text, codes.A_NUMBER))
        if cmd == "/stop":  # before anything else is done: an emergency waits for nothing
            if len(args) < 3:
                return [Reply(u.chat_id, "Usage: /stop <reason> (or the menu's Emergency stop)")]
            return [self._stop(u, p, args)]
        if beside:
            await self._use_up(p, beside)
            cmd, args = command(codes.without(text))
        if cmd == "/start":
            return [Reply(u.chat_id, menu.menu_text(), menu.menu_buttons())]
        if cmd == "/help":
            return [
                Reply(
                    u.chat_id,
                    HELP
                    + (
                        "Approvals need the APPROVE EXACT TRADE button, a confirmation and your "
                        "authenticator code."
                        if self.settings.telegram_approvals
                        else "Trades are approved in the portal (Approvals), never here; you "
                        "can reject one here."
                    ),
                    menu.menu_buttons(),
                )
            ]
        if cmd in MOVED:
            return [
                Reply(
                    u.chat_id,
                    f"That board is in the portal now ({MOVED[cmd]}). Here: your robots, /start.",
                )
            ]
        screen = screens.SCREENS.get(cmd[1:]) if cmd.startswith("/") else None
        if screen is not None:
            shown = await self._screen(u, p, screen, args, edit=False)
            return [replace(shown, text=f"{shown.text}\n\n{USED_UP}") if beside else shown]
        if cmd == "/approvals":
            return await self._approvals(u.chat_id)
        if beside:
            return [Reply(u.chat_id, ALONE)]
        return [
            Reply(u.chat_id, "I only act on buttons and commands. Free text is never an approval.")
        ]

    async def _code(self, u: Update, p: Principal, code: str) -> Reply:
        """Six digits alone: for the question that waits for them, else for none."""
        pending = self._pending.get(u.user_id)
        if pending is not None and pending.kind == "approve":
            return await self._finish_approval(u, p, pending, code)
        self._pending.pop(u.user_id, None)  # taken before the check: one code, one question
        if pending is None:
            await self._use_up(p, code)
            return Reply(u.chat_id, NO_CODE_ASKED)
        return await self._finish_resume(u, p, pending, code)

    # ---- callbacks ----------------------------------------------------------------------

    async def _screen(
        self, u: Update, p: Principal, screen: screens.Screen, args: str, *, edit: bool
    ) -> Reply:
        """A registered screen, in place of the pressed message (``edit``) or as a new one."""
        asks = screen.group == "Control"
        if not (self._acts if asks else self._presses).allow(f"screen:{p.user_id}"):
            return Reply(u.chat_id, TOO_MANY)
        if asks:  # the newest question is what a code is for: the one before it ends now, not
            self._pending.pop(u.user_id, None)  # once the new one has been read
        return await self._show(u, p, screen, args, edit=edit)

    async def _show(
        self, u: Update, p: Principal, screen: screens.Screen, args: str, *, edit: bool
    ) -> Reply:
        """The screen as it is now."""
        shown = await screens.show(
            screen,
            db=self.db,
            clock=self.clock,
            settings=self.settings,
            args=args,
            cache=self._cache,
            user_id=p.user_id,
        )
        letter = letter_of(args) if screen.by_robot else ""
        if shown.asks_code:  # /resume A can be done: the owner's next code does it
            kind, _, ref = shown.asks_code.partition(":")
            self._pending[u.user_id] = _Pending(kind, ref, "", self.clock.now() + PENDING_TTL)
        below = ROBOT_BUTTONS if screen.key == "robots" else menu.under(screen.key, letter)
        return Reply(
            u.chat_id,
            shown.text,
            shown.buttons + below,
            edit=u.message_id if edit else None,
            table=shown.table,
        )

    async def _approvals(self, chat_id: int) -> list[Reply]:
        async with self.db.connect() as conn:
            waiting = await queries.intent_list(conn, statuses=("PROPOSED",), limit=5)
        if not waiting:
            return [Reply(chat_id, "No proposals are waiting.")]
        return [await self._proposal_message(chat_id, i["id"]) for i in waiting]

    def _stop(self, u: Update, p: Principal, reason: str) -> Reply:
        """The emergency stop's confirmation: its CONFIRM button (``k``) acts, within 3 minutes
        (the owner's choice of 2026-12-25: a button, no code, so an emergency is fast)."""
        if not p.has(Capability.ACTIVATE_EMERGENCY_STOP):
            return Reply(u.chat_id, "You are not allowed to activate the emergency stop.")
        self._stops[u.user_id] = _Pending("stop", reason[:200], "", self.clock.now() + PENDING_TTL)
        return Reply(
            u.chat_id,
            f"Emergency stop: block all new exposure. Existing positions are NOT closed.\n"
            f"Reason: {reason[:200]}",
            [[("CONFIRM EMERGENCY STOP", "k")]],
        )

    async def _menu_press(self, u: Update, p: Principal, ref: str) -> list[Reply]:
        """A menu button: ``m:<key>``, ``m:<key>:A`` for one robot, or a word or an answer where
        the screen takes one (``m:explain:spread``, ``m:lesson:12:2``)."""
        if ref == "menu":
            return [Reply(u.chat_id, menu.menu_text(), menu.menu_buttons(), edit=u.message_id)]
        if ref == "approvals":  # cards with their own buttons: new messages
            return await self._approvals(u.chat_id)
        if ref == "stop":  # a new message, so the menu stays
            return [self._stop(u, p, MENU_STOP_REASON)]
        key, _, args = ref.partition(":")
        screen = screens.SCREENS.get(key)
        if screen is None or (args and not (screen.by_robot or screen.takes_words)):
            return [Reply(u.chat_id, "Unknown action.")]
        return [await self._screen(u, p, screen, args, edit=True)]

    async def _callback(self, u: Update, p: Principal, data: str) -> list[Reply]:
        kind, _, ref = data.partition(":")
        if kind == menu.PREFIX:  # T1: the menu and its screens
            return await self._menu_press(u, p, ref)
        if kind == "rb":  # S136: the robots' buttons on messages sent before the menu
            old = {"r": "robots", "w": "why"}.get(ref)
            if old is None:
                return [Reply(u.chat_id, "Unknown action.")]
            return [await self._screen(u, p, screens.SCREENS[old], "", edit=True)]
        if kind == questions.PREFIX:  # T6: a pause confirmed, a resume called off
            return [await self._control_press(u, p, ref)]
        if kind == alerts.PREFIX:  # T8: a message switched on or off, or the quiet hours
            return [await self._alerts_press(u, p, ref)]
        if kind == "v":  # view section: v:<intent>:<section>
            intent_ref, _, name = ref.partition(":")
            intent_id = _uuid_or_none(intent_ref)
            if intent_id is None:
                return [Reply(u.chat_id, "Unknown action.")]
            async with self.db.connect() as conn:
                packet = await latest_packet(conn, intent_id)
            return [Reply(u.chat_id, fmt.section(packet.packet, name))]
        if kind in ("a", "r", "rc", "p"):
            intent_id = _uuid_or_none(ref)
            if intent_id is None:  # buttons carry our own IDs: anything else was not ours
                return [Reply(u.chat_id, "Unknown action.")]
            if kind == "p" or (kind == "a" and not self.settings.telegram_approvals):
                return [await self._in_the_portal(u, intent_id)]  # "p" only ever points there
            return [await self._start_decision(u, p, intent_id, kind)]
        if kind == "c" and not self.settings.telegram_approvals:
            self._pending.pop(u.user_id, None)
            return [
                Reply(u.chat_id, "Trades are approved in the portal now. Nothing was approved.")
            ]
        if kind == "c":
            pending = self._pending.get(u.user_id)
            if (
                pending is None
                or pending.kind != "approve"
                or pending.ref != ref
                or pending.expires_at <= self.clock.now()
            ):
                return [
                    Reply(
                        u.chat_id, "This confirmation is no longer valid. Review the trade again."
                    )
                ]
            decided = await self._decided(pending)
            if decided is not None:  # rejected or changed meanwhile: never ask for a code
                self._pending.pop(u.user_id, None)
                return [Reply(u.chat_id, f"This trade is {decided}; nothing to approve.")]
            if self.settings.telegram_approval_requires_totp:
                return [
                    Reply(
                        u.chat_id,
                        "Send your 6-digit authenticator code to approve this exact trade.",
                    )
                ]
            return [await self._finish_approval(u, p, pending, None)]
        if kind == "k":
            pending = self._stops.get(u.user_id)
            if pending is None or pending.expires_at <= self.clock.now():
                return [Reply(u.chat_id, "No pending emergency stop. Send /stop <reason> again.")]
            act = await self.trading.emergency_stop(
                actor=p.actor, reason=f"telegram: {pending.ref}", principal=p
            )
            if self._stops.get(u.user_id) is pending:  # only once it is done: until then, and
                self._stops.pop(u.user_id)  # when it failed, the same button does it
            self._cache.clear()
            return [
                Reply(
                    u.chat_id,
                    f"EMERGENCY STOP active. {act.approvals_revoked} approval(s) revoked, "
                    f"{len(act.entry_orders_to_cancel)} unfilled entry order(s) cancelling. "
                    "Positions were not closed. Recovery requires the portal checklist.",
                )
            ]
        return [Reply(u.chat_id, "Unknown action.")]

    # ---- control (T6) ---------------------------------------------------------------------

    async def _control_press(self, u: Update, p: Principal, ref: str) -> Reply:
        """``ct:pause:A:<asked at>``: the CONFIRM under /pause A. ``ct:no:A``: /resume A called
        off."""
        what, _, rest = ref.partition(":")
        letter, _, stamp = rest.partition(":")
        if what not in ("pause", "no") or letter_of(letter) != letter or not letter:
            return Reply(u.chat_id, "Unknown action.")
        if what == "no":
            waits = self._pending.get(u.user_id)
            if waits is not None and (waits.kind, waits.ref) == ("resume", letter):
                self._pending.pop(u.user_id)
                return self._answer(u, Shown("Nothing was changed.", [[menu.BACK]]))
            return self._answer(u, await control.over(self.db, self.clock, letter))
        if not questions.asked_at(stamp, self.clock.now()):  # an old button: ask again, now
            return await self._screen(u, p, screens.SCREENS["pause"], letter, edit=True)
        if not self._acts.allow(f"screen:{p.user_id}"):
            return Reply(u.chat_id, TOO_MANY)
        try:
            return self._answer(u, await control.pause(self.db, self.clock, p, letter))
        finally:
            self._cache.clear()  # no card shows it as it was

    def _answer(self, u: Update, shown: Shown) -> Reply:
        """In place of the pressed message; as a new one after a typed code."""
        return Reply(u.chat_id, shown.text, shown.buttons, edit=u.message_id)

    async def _finish_resume(self, u: Update, p: Principal, pending: _Pending, code: str) -> Reply:
        """The code of a /resume, its question already taken out of the wait (``_code``)."""
        now, again = self.clock.now(), f"/resume {pending.ref}"
        if pending.expires_at <= now:
            await self._use_up(p, code)
            return Reply(u.chat_id, f"That was over 3 minutes ago: ask again, {again}.")
        fresh: Principal | str = ""
        try:
            fresh = await codes.check(self.db, self.settings, p, code, now, f"resume {pending.ref}")
        finally:
            if isinstance(fresh, str):  # the question stands, the next code may be right; but
                self._pending.setdefault(u.user_id, pending)  # never in place of a newer one
        if isinstance(fresh, str):
            return Reply(u.chat_id, f"{fresh} Nothing was changed.")
        try:
            shown = await control.resume(self.db, self.clock, self.settings, fresh, pending.ref)
        except CosmicError as exc:
            return Reply(
                u.chat_id,
                f"Not resumed: {exc.message}. Your code is used up: ask again with {again}.",
            )
        finally:
            self._cache.clear()
        return Reply(u.chat_id, shown.text, shown.buttons)

    async def _alerts_press(self, u: Update, p: Principal, ref: str) -> Reply:
        """The owner's choice stored, and the screen shown again as it is now. No code: what it can
        hold back is news, never an alarm (``categories``)."""
        to = choices.asked(ref)
        if to is None:
            return Reply(u.chat_id, "Unknown action.")
        if not self._presses.allow(f"screen:{p.user_id}"):  # before the change: all or nothing
            return Reply(u.chat_id, TOO_MANY)
        async with self.db.transaction() as conn:
            await choices.change(conn, p, to, self.clock.now())
        return await self._show(u, p, screens.SCREENS["alerts"], "", edit=True)

    async def _in_the_portal(self, u: Update, intent_id: uuid.UUID) -> Reply:
        async with self.db.connect() as conn:
            intent = await get_intent(conn, intent_id)
        return Reply(
            u.chat_id,
            f"To approve {intent.trade_code}, open the portal: Approvals → {intent.trade_code} "
            f"(/approvals/{intent_id}), and approve it there with your authenticator code. "
            "Nothing was approved here, and no code for a trade is ever asked in Telegram.",
        )

    async def _proposal_message(self, chat_id: int, intent_id: uuid.UUID) -> Reply:
        async with self.db.connect() as conn:
            intent = await get_intent(conn, intent_id)
            packet = await latest_packet(conn, intent_id)
            guide = (
                await decision.guide(
                    conn, packet.packet, self.clock.now(), decision.timeframe_of(intent)
                )
                if intent.status == "PROPOSED"
                else decision.Guide()
            )
        i = str(intent_id)
        return Reply(
            chat_id,
            "\n".join(
                [
                    fmt.proposal_summary(intent.trade_code, packet.packet, intent.status),
                    *decision.telegram_lines(guide),
                ]
            ),
            [
                [("REVIEW DETAILS", f"v:{i}:details"), ("EVIDENCE", f"v:{i}:evidence")],
                [("COUNTERARGUMENTS", f"v:{i}:counter"), ("RISK", f"v:{i}:risk")],
                [("PORTFOLIO IMPACT", f"v:{i}:impact")],
                [
                    ("APPROVE EXACT TRADE", f"a:{i}")
                    if self.settings.telegram_approvals
                    else ("APPROVE IN THE PORTAL", f"p:{i}")
                ],
                [("REJECT", f"r:{i}"), ("REQUEST CHANGES", f"rc:{i}")],
            ],
        )

    async def _start_decision(
        self, u: Update, p: Principal, intent_id: uuid.UUID, kind: str
    ) -> Reply:
        now = self.clock.now()
        async with self.db.transaction() as conn:
            ch = await approvals.issue_challenge(
                conn, principal=p, intent_id=intent_id, channel="TELEGRAM", now=now
            )
        subject = f"{ch.trade_code} on {fmt.terms_account(ch.terms)}"
        if kind == "a":
            self._pending[u.user_id] = _Pending(
                "approve",
                str(ch.challenge_id),
                ch.packet_hash,
                min(ch.expires_at, now + PENDING_TTL),
                subject,
            )
            return Reply(
                u.chat_id,
                fmt.confirmation(ch.terms),
                [[("CONFIRM APPROVAL", f"c:{ch.challenge_id}")]],
            )
        decision: approvals.Decision = "REJECT" if kind == "r" else "REQUEST_CHANGES"
        async with self.db.transaction() as conn:
            await approvals.decide(
                conn,
                principal=p,
                token="",  # empty challenge token (ID-bound)  # nosec B106
                packet_hash=ch.packet_hash,
                decision=decision,
                now=now,
                settings=self.settings,
                channel="TELEGRAM",
                challenge_id=ch.challenge_id,
            )
        return Reply(u.chat_id, f"{subject}: {'REJECTED' if kind == 'r' else 'CHANGES REQUESTED'}.")

    async def _decided(self, pending: _Pending) -> str | None:
        """The trade's status once it can no longer be approved (decided meanwhile, from here
        or the portal); None while it still waits for a decision."""
        async with self.db.connect() as conn:
            status = await conn.scalar(
                select(trade_intents.c.status)
                .join(approval_challenges, approval_challenges.c.intent_id == trade_intents.c.id)
                .where(approval_challenges.c.id == uuid.UUID(pending.ref))
            )
        if status == "PROPOSED":
            return None
        return str(status) if status else "no longer available"

    async def _finish_approval(
        self, u: Update, p: Principal, pending: _Pending, code: str | None
    ) -> Reply:
        now = self.clock.now()
        if pending.expires_at <= now:
            self._pending.pop(u.user_id, None)
            return Reply(u.chat_id, "The confirmation expired. Review the trade again.")
        decided = await self._decided(pending)
        if decided is not None:  # checked before the code, so the code is not used up
            self._pending.pop(u.user_id, None)
            return Reply(
                u.chat_id, f"This trade is {decided}; nothing to approve. Your code was not used."
            )
        if code is not None:
            fresh = await codes.check(self.db, self.settings, p, code, now, "approve a trade")
            if isinstance(fresh, str):
                return Reply(u.chat_id, f"{fresh} Nothing was approved.")
        self._pending.pop(u.user_id, None)
        async with self.db.transaction() as conn:
            rec = await approvals.decide(
                conn,
                principal=p,
                token="",  # empty challenge token (ID-bound)  # nosec B106
                packet_hash=pending.packet_hash,
                decision="APPROVE",
                now=now,
                settings=self.settings,
                channel="TELEGRAM",
                second_factor_ok=code is not None,
                challenge_id=uuid.UUID(pending.ref),
            )
        subject = f"{pending.subject}: " if pending.subject else ""
        return Reply(
            u.chat_id,
            f"{subject}APPROVED (single use, expires {rec.expires_at:%H:%M UTC}). Risk is "
            "re-checked before submission; you will be told the venue's actual response.",
        )


def actor_for(principal: Principal) -> Actor:
    return principal.actor
