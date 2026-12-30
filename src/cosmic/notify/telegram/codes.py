"""The owner's 6-digit code, typed to the bot (T6, the owner's answer of 2026-12-25: only /resume
asks for one, and "the bot deletes that message at once").

- The runner deletes every message that holds one (``held``: six digits by themselves, alone or
  among other words, asked for or not), so a code never stays in the chat.
- Only a message that is nothing but the code (``typed``) is ever used for anything. ``check`` uses
  up every other one too, so none that was seen in the chat is still good in the portal (one beside
  /stop is only taken out of its reason: an emergency waits for nothing).
- One try at a time, however many messages arrive together: they are counted and judged behind the
  lock of the owner's own row. Every try is audited, the wrong ones too; ten wrong ones within five
  minutes close this step for five minutes, and the owner is told. They are counted in the audit
  log, so a restart of the bot forgives none.

The code itself is never stored, logged or repeated."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta

from sqlalchemy import select

from cosmic.audit.service import record as audit
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, users
from cosmic.identity.service import Principal, verify_totp_for_user
from cosmic.notify.alerts import Alert, notify_alert

OK, FAILED = "telegram.code_ok", "telegram.code_failed"
REFUSED = "telegram.code_refused"  # tried while the step is closed: not counted, so it does open
TRIES, WINDOW = 10, timedelta(minutes=5)
WRONG = "That code was wrong or already used."
CLOSED = "Too many codes tried; none is taken here for five minutes (the portal still works)."
NOT_SET_UP = "Your authenticator is not set up yet: do that in the portal first (Settings)."
NOT_ASKED = "nothing: not asked for, or not sent alone"  # what such a code is recorded for
KIND = "telegram_codes"
# Six digits by themselves, as the app shows them or a thumb types them: "123456", "123 456",
# "123-456", "123.456"; never a part of a longer number, a price or an amount with commas.
_SIX = re.compile(r"(?<![\d.,])(\d{3})[\s.\-]{0,2}(\d{3})(?!\d|[.,]\d)")
_WORD = re.compile(r"\w")
A_NUMBER = "(a number)"


def typed(text: str) -> str:
    """The code a message is, digits only; "" when anything else stands beside it."""
    found = _SIX.search(text)
    if found is None or _WORD.search(_SIX.sub("", text, count=1)):
        return ""
    return "".join(found.groups())


def held(text: str) -> str:
    """The code a message holds, alone or among other words: it must not stay in the chat. The
    portal's own link code ("/link ...") is none."""
    found = None if text.lstrip().lower().startswith("/link") else _SIX.search(text)
    return "".join(found.groups()) if found is not None else ""


def without(text: str, instead: str = "") -> str:
    """What stands beside a code: "/resume A" of "/resume A 123456"."""
    return _SIX.sub(instead, text).strip()


def closed(failures: list[datetime], now: datetime) -> bool:
    """Ten wrong codes within five minutes close the step until five minutes after the tenth;
    ``failures``: the last ten, the newest first."""
    if len(failures) < TRIES:
        return False
    newest, tenth = failures[0], failures[TRIES - 1]
    return newest - tenth <= WINDOW and now - newest < WINDOW


def _alert() -> Alert:
    return Alert(
        title="Ten wrong codes were sent to your Telegram bot",
        severity="WARNING",
        what_happened="Ten wrong 6-digit codes were sent to the bot within five minutes.",
        verified="Each try is in the audit log. None of them resumed a robot.",
        uncertain="Whether it was you.",
        risk_now="None for your trades: no code is taken in Telegram for five minutes.",
        action_taken="The bot takes no code for five minutes; /pause and /stop work as always.",
        owner_action="If it was not you, lock your phone and Telegram, and unlink the bot in the "
        "portal (Settings, Telegram).",
    )


async def check(
    db: Database, settings: Settings, principal: Principal, code: str, now: datetime, what: str
) -> Principal | str:
    """The principal with their fresh code when it is right (it is used up then); otherwise why
    not, in the owner's words. Its own transaction, so a wrong try stays recorded whatever its
    caller does next. ``what``: what it was asked for, for the audit record."""
    if not principal.mfa_enabled:
        return NOT_SET_UP
    e, me = audit_events.c, str(principal.user_id)
    async with db.transaction() as conn:
        # The lock the check itself takes, the portal's too: taken first, so codes that arrive
        # together are counted one after another, not all before the first is recorded.
        await conn.execute(
            select(users.c.id)
            .where(users.c.id == principal.user_id)
            .with_for_update(key_share=True)
        )
        rows = await conn.execute(
            select(e.occurred_at)
            .where(
                e.occurred_at > now - 2 * WINDOW,
                e.action == FAILED,
                e.actor_type == principal.actor.type.value,
                e.actor_id == me,
            )
            .order_by(e.occurred_at.desc())
            .limit(TRIES)
        )
        failures = [r.occurred_at for r in rows]
        shut = closed(failures, now)
        right = await verify_totp_for_user(  # used up even when it is not taken
            conn, user_id=principal.user_id, code=code, settings=settings, now=now
        )
        if not shut and not right and closed([now, *failures][:TRIES], now):  # this one closed it
            await notify_alert(
                conn,
                kind=KIND,
                alert=_alert(),
                now=now,
                dedup_key=f"{KIND}:{me}:{now:%Y-%m-%dT%H:%M:%S}",
            )
        await audit(  # last: every robot's order waits for the audit log's lock
            conn,
            action=REFUSED if shut else OK if right else FAILED,
            actor=principal.actor,
            occurred_at=now,
            entity_type="user",
            entity_id=principal.user_id,
            payload={"for": what},
        )
    if shut:
        return CLOSED
    return replace(principal, mfa_verified_at=now) if right else WRONG
