"""The owner's 6-digit code, typed to the bot (T6, the owner's answer of 2026-12-25: only /resume
asks for one, and "the bot deletes that message at once").

- The runner deletes the message before anything else is done with it (``typed``: what looks like a
  code, asked for or not), so a code never stays in the chat.
- ``check`` verifies it every time, once: a code used before is refused, here or in the portal.
- Every try is audited, the wrong ones too, and ten wrong ones within five minutes close this step
  for five minutes. They are counted in the audit log, so a restart of the bot forgives none.

The code itself is never stored, logged or repeated."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import select

from cosmic.audit.service import record as audit
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events
from cosmic.identity.service import Principal, verify_totp_for_user

OK, FAILED = "telegram.code_ok", "telegram.code_failed"
TRIES, WINDOW = 10, timedelta(minutes=5)
WRONG = "That code was wrong or already used."
CLOSED = "Too many codes tried; none is taken here for five minutes (the portal still works)."
# As the authenticator app shows it: "123456" or "123 456".
_CODE = re.compile(r"^\s*(\d{3})\s?(\d{3})\s*$")
_WITHIN = re.compile(r"(?<!\d)\d{3} ?\d{3}(?!\d)")


def typed(text: str) -> str:
    """The code a message is, without its space; "" when it is anything else."""
    found = _CODE.match(text)
    return "".join(found.groups()) if found else ""


def to_delete(text: str) -> bool:
    """Whether this message must not stay in the chat: a code alone, or one typed behind /resume."""
    return bool(typed(text)) or (
        text.strip().lower().startswith("/resume") and _WITHIN.search(text) is not None
    )


def without(text: str) -> str:
    """What stands beside a code: "A" of "A 123456"."""
    return _WITHIN.sub("", text).strip()


def closed(failures: list[datetime], now: datetime) -> bool:
    """Ten wrong codes within five minutes close the step until five minutes after the tenth;
    ``failures``: the last ten, the newest first."""
    if len(failures) < TRIES:
        return False
    newest, tenth = failures[0], failures[TRIES - 1]
    return newest - tenth <= WINDOW and now - newest < WINDOW


async def check(
    db: Database, settings: Settings, principal: Principal, code: str, now: datetime, what: str
) -> str | None:
    """None when the code is right (it is used up then); otherwise why not, in the owner's words.
    Its own transaction, so a wrong try stays recorded whatever its caller does next. ``what``:
    what it was asked for, for the audit record."""
    e = audit_events.c
    async with db.transaction() as conn:
        rows = await conn.execute(
            select(e.occurred_at)
            .where(
                e.occurred_at > now - 2 * WINDOW,
                e.action == FAILED,
                e.actor_type == principal.actor.type.value,
                e.actor_id == str(principal.user_id),
            )
            .order_by(e.occurred_at.desc())
            .limit(TRIES)
        )
        if closed([r.occurred_at for r in rows], now):
            return CLOSED
        right = await verify_totp_for_user(
            conn, user_id=principal.user_id, code=code, settings=settings, now=now
        )
        await audit(
            conn,
            action=OK if right else FAILED,
            actor=principal.actor,
            occurred_at=now,
            entity_type="user",
            entity_id=principal.user_id,
            payload={"for": what},
        )
    return None if right else WRONG
