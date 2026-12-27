"""Port of tests/pg/arsredovisning-narrative-overlapping-saves.pg.test.ts (#3768): two overlapping saves of an årsredovisning
narrative (two tabs, or an agent and a person) that answer different keys of the same keyed field both survive.

A save of a keyed field merges the keys it sends into the stored ones, so it reads the row first. Here both saves read the row
before either writes, each in a transaction of its own that commits, against the updated_at trigger, the unique key and the row
locks: written back as read, the later save's copy would lack the earlier save's keys. A key one save removes must not come back
with the other save's copy either."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
import structlog
from api.annual_report import narrative_service
from api.annual_report.narrative_service import NarrativeRow
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing import service as closing
from api.common.db.postgres import create_async_engine
from api.common.zod import parse
from api.companies.scoping import company_scope
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

NO = {"applies": False}


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "narrative_overlapping_saves") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_narrative_overlapping_saves", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


@pytest_asyncio.fixture
async def seed(engine: AsyncEngine) -> Seeded:
  async with AsyncSession(engine) as setup:
    seed = await seed_company(setup)
    await setup.commit()
  return seed


async def _overlapping_saves(engine: AsyncEngine, seed: Seeded, monkeypatch: pytest.MonkeyPatch, *bodies: dict[str, Any]) -> list[OperationOutcome]:
  """The saves side by side, each body validated as the doors validate it: every save has read the narrative before any writes."""
  every_save_has_read, first_reads = asyncio.Barrier(len(bodies)), set[AsyncSession]()
  get_narrative = narrative_service.get_narrative

  async def reading(session: AsyncSession, *args: Any) -> NarrativeRow | None:
    row = await get_narrative(session, *args)
    if session not in first_reads:
      first_reads.add(session)
      await every_save_has_read.wait()
    return row

  monkeypatch.setattr(narrative_service, "get_narrative", reading)

  async def save(body: dict[str, Any]) -> OperationOutcome:
    async with AsyncSession(engine, expire_on_commit=False) as session:
      # A lock never released fails the test instead of hanging it.
      await session.execute(text("SET LOCAL statement_timeout = '8s'"))
      async with company_scope(session, seed.user_id, seed.company_id):
        ctx = OperationContext(session, seed.company_id, seed.user_id, structlog.get_logger("test"))
        given = parse(closing.narrative_update_schema(), body)
        outcome = await closing.update_arsredovisning_narrative(ctx, str(seed.fiscal_period_id), given, dry_run=False)
        await session.commit()
      return outcome

  async with asyncio.timeout(20):
    outcomes = await asyncio.gather(*(save(body) for body in bodies))
  assert len(first_reads) == len(bodies)
  return outcomes


async def _stored_answers(engine: AsyncEngine, seed: Seeded) -> list[Any]:
  async with AsyncSession(engine) as reader:
    answers = text("SELECT disclosure_answers FROM arsredovisning_narratives WHERE company_id = :c AND fiscal_period_id = :p")
    return list(await reader.scalars(answers, {"c": seed.company_id, "p": seed.fiscal_period_id}))


async def test_keeps_both_saves_answers_and_the_answer_one_of_them_removed_stays_removed(
  engine: AsyncEngine, seed: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
  async with AsyncSession(engine) as setup:
    await setup.execute(
      text("""
        INSERT INTO arsredovisning_narratives (user_id, company_id, fiscal_period_id, disclosure_answers) VALUES (:u, :c, :p, CAST(:answers AS jsonb))
      """),
      {"u": seed.user_id, "c": seed.company_id, "p": seed.fiscal_period_id, "answers": json.dumps({"fb.agare": NO, "not.rattelse": NO})},
    )
    await setup.commit()

  outcomes = await _overlapping_saves(
    engine,
    seed,
    monkeypatch,
    {"disclosure_answers": {"not.rattelse": None, "not.handelser_efter_balansdagen": NO}},
    {"disclosure_answers": {"fb.fortlevnad": NO}},
  )

  assert [outcome.ok for outcome in outcomes] == [True, True]
  assert await _stored_answers(engine, seed) == [{"fb.agare": NO, "not.handelser_efter_balansdagen": NO, "fb.fortlevnad": NO}]


async def test_keeps_both_saves_answers_when_neither_found_a_narrative_to_merge_into(
  engine: AsyncEngine, seed: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
  outcomes = await _overlapping_saves(engine, seed, monkeypatch, {"disclosure_answers": {"fb.agare": NO}}, {"disclosure_answers": {"fb.fortlevnad": NO}})

  assert [outcome.ok for outcome in outcomes] == [True, True]
  assert await _stored_answers(engine, seed) == [{"fb.agare": NO, "fb.fortlevnad": NO}]
