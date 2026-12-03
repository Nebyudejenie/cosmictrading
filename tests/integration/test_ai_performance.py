"""S131 (the owner, 2026-12-03, after approving eight more OpenRouter free models: "set them up
based on their performance, assign them a task"): the tasks ask the models in the order of their
measured record; a model nothing asked lately answers a fixed sample, so it has a record; a new
OpenRouter model's free price is checked at once; a model the provider does not list as a chat
model says it can do no task; and the AI page shows who does which task."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from cosmic.ai import admin, performance, state, trials
from cosmic.ai.gateway import AIGateway
from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import jobs
from cosmic.db.schema_ai import ai_usage
from cosmic.web.app import create_app
from tests.ai_fake import FakeAI
from tests.helpers import client_for, full_login, make_user, principal_for
from tests.integration.test_ai_connections import ANSWER
from tests.integration.test_ai_gateway import GROQ_KEY, OR_KEY, price_check, setup_routes, task

SMALL, OTHER = "vendor/small-model:free", "vendor/other-model:free"


@pytest.fixture
def ai_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"groq_api_key": SecretStr(GROQ_KEY), "openrouter_api_key": SecretStr(OR_KEY)}
    )


async def _second_model(db: Database, s: Settings, clock: FrozenClock, fake: FakeAI) -> None:
    fake.pricing[OTHER] = {"prompt": "0", "completion": "0"}
    owner = principal_for(await make_user(db, clock, username="second"), clock)
    async with db.transaction() as conn:
        await admin.approve_model(
            conn,
            principal=owner,
            settings=s,
            provider_key="openrouter",
            model_id=OTHER,
            tier="SMALL",
            evidence_url="https://openrouter.ai/models",
            context_limit=None,
            review_days=30,
            now=clock.now(),
        )


async def _asked(
    db: Database, clock: FrozenClock, model: str, ok: int, failed: int, ms: int = 900
) -> None:
    async with db.transaction() as conn:
        for k in range(ok + failed):
            await state.log_usage(
                conn,
                provider_key="openrouter",
                model_id=model,
                task_type="classify",
                role_key="test",
                request_hash=f"{model}-{k}",
                status="OK" if k < ok else "ERROR",
                now=clock.now() - timedelta(hours=2, minutes=k),
                latency_ms=ms if k < ok else None,
            )


def test_the_record_ranks_by_the_lower_end_of_its_interval_then_by_speed() -> None:
    proven = performance.Record(498, 477, 1176)
    lucky = performance.Record(3, 3, 400)
    never = performance.Record()
    assert performance.wilson_lower(477, 498) > performance.wilson_lower(3, 3) > 0
    assert sorted([never, lucky, proven], key=performance.Record.sort_key) == [
        proven,
        lucky,
        never,
    ]
    quick, slow = performance.Record(20, 20, 800), performance.Record(20, 20, 3000)
    assert sorted([slow, quick], key=performance.Record.sort_key) == [quick, slow]
    assert proven.text() == "477 of 498 answered in the form (96 %), median 1.2 s"
    assert never.text() == "not asked in the last 7 days"


async def test_a_task_asks_the_model_with_the_better_record_first(
    db: Database, ai_settings: Settings, clock: FrozenClock
) -> None:
    fake = FakeAI()
    await setup_routes(db, ai_settings, clock, groq=False, openrouter=True)
    await _second_model(db, ai_settings, clock, fake)
    await price_check(db, ai_settings, clock, fake)
    gw = AIGateway(db, clock, ai_settings, transport=fake.transport(), retry_base_seconds=0)
    # Never asked, both: the order approved.
    assert (await gw.run(task(task_type="classify", content="a"))).model_id == SMALL
    # The later one has the better record now: it is asked first.
    await _asked(db, clock, SMALL, ok=5, failed=5)
    await _asked(db, clock, OTHER, ok=20, failed=0)
    r = await gw.run(task(task_type="classify", content="b"))
    assert r.status == "OK" and r.model_id == OTHER
    assert fake.calls[-1]["body"]["model"] == OTHER
    await gw.close()


async def test_each_model_not_asked_lately_answers_a_fixed_sample_within_its_quota(
    db: Database, ai_settings: Settings, clock: FrozenClock
) -> None:
    fake = FakeAI()
    await setup_routes(db, ai_settings, clock, openrouter=True)
    await _second_model(db, ai_settings, clock, fake)
    await price_check(db, ai_settings, clock, fake)
    async with db.transaction() as conn:  # Groq's model answered a task an hour ago
        await state.log_usage(
            conn,
            provider_key="groq",
            model_id="llama-big",
            task_type="market_opinion",
            role_key="gold_second_opinion",
            request_hash="h",
            status="OK",
            now=clock.now() - timedelta(hours=1),
        )
    gw = AIGateway(db, clock, ai_settings, transport=fake.transport(), retry_base_seconds=0)
    fake.behaviours["openrouter"].extend([ANSWER, ("raw", "not json")])
    assert await trials.run(db, gw, clock.now()) == {
        f"openrouter/{SMALL}": "OK",
        f"openrouter/{OTHER}": "INVALID",
    }  # Groq's model, asked an hour ago, is not
    sent = [c["body"] for c in fake.calls]
    assert [b["model"] for b in sent] == [SMALL, OTHER]
    assert "4101.2" in sent[0]["messages"][-1]["content"]  # the fixed sample, never the market
    async with db.connect() as conn:
        rows = list(
            await conn.execute(
                select(ai_usage.c.model_id, ai_usage.c.role_key, ai_usage.c.status).where(
                    ai_usage.c.role_key == trials.ROLE
                )
            )
        )
    assert sorted(rows) == [(OTHER, "model_trial", "INVALID_OUTPUT"), (SMALL, "model_trial", "OK")]
    assert await trials.run(db, gw, clock.now()) == {}  # asked: not again for six hours
    clock.advance(hours=6, minutes=1)
    fake.behaviours["groq"].append(ANSWER)
    fake.behaviours["openrouter"].append(("status", (429, {"retry-after": "60"})))
    # Groq's model is due now too. OpenRouter's better record (1 of 1) is tried first and is rate
    # limited: no more trials there now.
    assert await trials.run(db, gw, clock.now()) == {
        "groq/llama-big": "OK",
        f"openrouter/{SMALL}": "FAILED",
    }
    await gw.close()


async def test_a_new_openrouter_model_is_price_checked_at_once_and_an_unlisted_one_does_nothing(
    db: Database, ai_settings: Settings, clock: FrozenClock
) -> None:
    fake = FakeAI()
    await setup_routes(db, ai_settings, clock, openrouter=True)
    async with db.connect() as conn:
        queued = list(await conn.execute(select(jobs.c.kind, jobs.c.idempotency_key)))
    assert [k for k, _ in queued] == ["ai.price_check"]  # OpenRouter's only; Groq has no price
    del fake.pricing[SMALL]  # an embedding model, or withdrawn: not in the chat models' list
    assert await price_check(db, ai_settings, clock, fake) == {f"openrouter/{SMALL}": "NOT_LISTED"}
    async with db.connect() as conn:
        order = await admin.task_order(conn, ai_settings, clock.now())
        overview = await admin.provider_overview(conn, ai_settings, clock.now(), order=order)
    (small,) = next(p for p in overview if p["provider"].key == "openrouter")["models"]
    assert not small["eligibility"].ok
    assert "it can do no task here" in "; ".join(small["eligibility"].reasons)
    assert small["serves"] == []


async def test_the_ai_page_shows_who_does_which_task_and_each_models_record(
    db: Database, ai_settings: Settings, clock: FrozenClock
) -> None:
    fake = FakeAI()
    await setup_routes(db, ai_settings, clock, openrouter=True)
    await price_check(db, ai_settings, clock, fake)
    await _asked(db, clock, SMALL, ok=9, failed=1, ms=1500)
    boss = await make_user(db, clock, username="boss")
    async with client_for(create_app(ai_settings, db=db, clock=clock)) as c:
        await full_login(c, boss, clock)
        page = (await c.get("/ai")).text
    assert "Who does which task" in page
    assert "gold second opinion" in page and "classifying" in page
    assert "9 of 10 answered in the form (90 %), median 1.5 s" in page
    # Groq's LARGE model first for the second opinion, OpenRouter's SMALL one after it.
    assert "gold second opinion (asked 1st of 2)" in page
    assert "gold second opinion (asked 2nd of 2)" in page
    assert "classifying (asked 1st of 1)" in page
