"""Each approved model's measured record, and the order in which the tasks use the models (S131;
the owner, 2026-12-03, after approving eight more OpenRouter free models: "set them up based on
their performance, assign them a task").

A model's record is what it did in the last ``WINDOW``: the requests it was sent (a task's or a
trial's, ``trials``) and how many it answered in the required form. A rate limit is the free
plan's quota, not the model's doing, and is not counted; nor is a refusal for a billing signal,
which disables the whole provider.

Within each tier the tasks ask the models in the order of their record: the lower end of the 95 %
Wilson interval of the share answered in the form (so 477 answers of 498 ranks above 3 of 3), then
the median time to answer, then the order approved. A model never asked has nothing measured and
comes after every measured one. The owner's tier still says which tasks a model may serve
(``gateway.TIERS``); the record only orders the models a task may use.

A model its provider says is not there (HTTP 404) rests a day, and only it: the provider's other
models are still asked (S107 rested the whole provider, so one withdrawn model on OpenRouter kept
every other OpenRouter model silent).

Statistics are floats (shares and times, never money)."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.db.schema_ai import ai_usage

WINDOW = timedelta(days=7)
MISSING_MODEL_REST = timedelta(hours=24)
COUNTED = ("OK", "INVALID_OUTPUT", "ERROR", "TIMEOUT")
Z95 = 1.96
# What each task is called on the AI page (the gateway's task types).
TASK_LABELS = {
    "market_opinion": "gold second opinion",
    "research_narrative": "research write-ups",
    "red_team": "red-team reviews",
    "classify": "classifying",
    "extract": "extracting",
}


def wilson_lower(answered: int, tried: int) -> float:
    """The lower end of the 95 % Wilson interval of ``answered / tried``; 0 when never tried."""
    if tried <= 0:
        return 0.0
    p = answered / tried
    z2 = Z95 * Z95
    centre = p + z2 / (2 * tried)
    margin = Z95 * math.sqrt(p * (1 - p) / tried + z2 / (4 * tried * tried))
    return max(0.0, (centre - margin) / (1 + z2 / tried))


@dataclass(frozen=True)
class Record:
    tried: int = 0
    answered: int = 0
    median_ms: int | None = None

    @property
    def lower(self) -> float:
        return wilson_lower(self.answered, self.tried)

    @property
    def share(self) -> float | None:
        return None if self.tried == 0 else self.answered / self.tried

    def sort_key(self) -> tuple[float, float]:
        """Best first: the higher lower bound, then the quicker median answer."""
        return (-self.lower, float(self.median_ms) if self.median_ms is not None else math.inf)

    def text(self) -> str:
        if self.tried == 0:
            return "not asked in the last 7 days"
        share = round(100 * self.answered / self.tried)
        speed = f", median {self.median_ms / 1000:.1f} s" if self.median_ms is not None else ""
        return f"{self.answered} of {self.tried} answered in the form ({share} %){speed}"


async def records(conn: AsyncConnection, now: datetime) -> dict[tuple[str, str], Record]:
    """Every model's record in the last ``WINDOW``, by (provider, model)."""
    tried: dict[tuple[str, str], int] = defaultdict(int)
    answered: dict[tuple[str, str], int] = defaultdict(int)
    times: dict[tuple[str, str], list[int]] = defaultdict(list)
    rows = await conn.execute(
        select(
            ai_usage.c.provider_key, ai_usage.c.model_id, ai_usage.c.status, ai_usage.c.latency_ms
        ).where(ai_usage.c.created_at > now - WINDOW, ai_usage.c.status.in_(COUNTED))
    )
    for r in rows:
        k = (r.provider_key, r.model_id)
        tried[k] += 1
        if r.status == "OK":
            answered[k] += 1
            if r.latency_ms is not None:
                times[k].append(int(r.latency_ms))
    return {
        k: Record(n, answered[k], int(statistics.median(times[k])) if times[k] else None)
        for k, n in tried.items()
    }


async def resting(conn: AsyncConnection, now: datetime) -> dict[tuple[str, str], datetime]:
    """The models their provider said, in the last day, are not there (HTTP 404) and that have
    not answered since: each rests until a day after that answer."""
    gone = func.max(ai_usage.c.created_at).filter(ai_usage.c.http_status == 404)
    ok = func.max(ai_usage.c.created_at).filter(ai_usage.c.status == "OK")
    rows = await conn.execute(
        select(ai_usage.c.provider_key, ai_usage.c.model_id, gone.label("gone"), ok.label("ok"))
        .where(ai_usage.c.created_at > now - MISSING_MODEL_REST)
        .group_by(ai_usage.c.provider_key, ai_usage.c.model_id)
    )
    return {
        (r.provider_key, r.model_id): r.gone + MISSING_MODEL_REST
        for r in rows
        if r.gone is not None and (r.ok is None or r.ok < r.gone)
    }
