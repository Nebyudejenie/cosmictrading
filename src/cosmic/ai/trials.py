"""Each approved model answers now and then, so that its record is measured (S131;
``performance``).

A task asks its best model first and the others only when that one fails: a newly approved model,
or one ranked after a good one, would otherwise never be asked and never measured. Every
``EVERY`` (the job runs more often), each model that may be asked and that nothing has asked for
``EVERY`` answers the gold second opinion's fixed sample once (``connection_test.SAMPLE``), through
the gateway, as a ``model_trial``: within the free plans' quotas (4 a day a model, against
OpenRouter's 50 and Groq's 500 requests a day), never cached, never acted on. A model a task uses
all day (Groq's, for the second opinion) is never asked by a trial."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from cosmic.ai.connection_test import SAMPLE
from cosmic.ai.gateway import AIGateway, AITask
from cosmic.ai.gold_opinion import INSTRUCTIONS, MAX_TOKENS, GoldOpinion
from cosmic.ai.policy import eligible_routes
from cosmic.ai.safety import DataClass
from cosmic.core.logs import get_logger
from cosmic.db.engine import Database
from cosmic.db.schema_ai import ai_usage

log = get_logger(__name__)
EVERY = timedelta(hours=6)
ROLE = "model_trial"


def sample_task() -> AITask:
    return AITask(
        task_type="market_opinion",
        role_key=ROLE,
        instructions=INSTRUCTIONS,
        data=list(SAMPLE),
        output_model=GoldOpinion,
        classification=DataClass.PUBLIC,  # a fixed sample of public market data
        max_tokens=MAX_TOKENS,
        cache_ttl_seconds=0,
    )


async def run(db: Database, gateway: AIGateway, now: datetime) -> dict[str, str]:
    """One trial for each model due one; what each answered, by provider/model."""
    async with db.connect() as conn:
        routes, _ = await eligible_routes(
            conn, gateway.providers, gateway.settings, now, ("LARGE", "SMALL")
        )
        asked = {
            (r.provider_key, r.model_id)
            for r in await conn.execute(
                select(ai_usage.c.provider_key, ai_usage.c.model_id)
                .where(ai_usage.c.created_at > now - EVERY)
                .group_by(ai_usage.c.provider_key, ai_usage.c.model_id)
                .having(func.count() > 0)
            )
        }
    out: dict[str, str] = {}
    quiet: set[str] = set()  # a provider that failed or ran out of quota: no more trials there now
    for route in routes:
        if (route.provider.key, route.model_id) in asked or route.provider.key in quiet:
            continue
        got = await gateway.trial(route, sample_task())
        out[f"{route.provider.key}/{route.model_id}"] = got
        if got in ("FAILED", "NO_QUOTA", "BLOCKED"):
            quiet.add(route.provider.key)
    if out:
        log.info("ai_model_trials", results=out)
    return out
