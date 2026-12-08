"""Port of tests/pg/extension-data-compare-and-set.pg.test.ts (crm#1581): the compare-and-set the underlag
continuation claims a run with (src/extensions/general/arcim-migration/lib/document-import-continuation.ts, owned by
import_export).

The worker writes the run's extension_data row only while its updated_at is the version it read, and relies on every
other write moving it: its own updates, and the tab's upsert through the settings accessor
(api.integrations.context_factory.ExtensionSettings.set). Both rest on the BEFORE UPDATE trigger
set_updated_at_extension_data, which also fires for ON CONFLICT DO UPDATE. The trigger stamps now(), which stands
still inside one transaction, so like the TS (every pool query its own transaction) each step runs in a transaction
that commits, on a scratch database of this module.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.js_json import js_stringify
from api.integrations.context_factory import ExtensionSettings
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

EXTENSION_ID = "arcim-migration"
KEY = "document_import_run"


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "extension_data_cas") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(scratch_url)
  yield eng
  await eng.dispose()


async def committed[T](engine: AsyncEngine, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
  async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
    return await fn(session)


async def compare_and_set(engine: AsyncEngine, row_id: UUID, version: str, value: Any) -> list[str]:
  """What PostgREST issued for .update({ value }).eq('id', id).eq('updated_at', version).select('updated_at')."""

  async def run(session: AsyncSession) -> list[str]:
    result = await session.execute(
      text(
        """UPDATE extension_data SET value = CAST(:v AS jsonb)
        WHERE id = :id AND updated_at = CAST(CAST(:version AS text) AS timestamptz)
        RETURNING updated_at::text"""
      ),
      {"id": row_id, "version": version, "v": js_stringify(value)},
    )
    return list(result.scalars().all())

  return await committed(engine, run)


async def upsert(engine: AsyncEngine, user_id: UUID, company_id: UUID, value: Any) -> None:
  """The tab's write through the settings accessor."""
  await committed(engine, lambda s: ExtensionSettings(s, str(user_id), str(company_id), EXTENSION_ID).set(KEY, value))


async def stored_value(engine: AsyncEngine, row_id: UUID) -> Any:
  return await committed(engine, lambda s: _scalar(s, "SELECT value FROM extension_data WHERE id = :id", id=row_id))


async def _scalar(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one()


class Run:
  def __init__(self, user_id: UUID, company_id: UUID, row_id: UUID, version: str) -> None:
    self.user_id = user_id
    self.company_id = company_id
    self.id = row_id
    self.version = version


async def seed_run(engine: AsyncEngine) -> Run:
  async def seed_company(session: AsyncSession) -> tuple[UUID, UUID]:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id, "owner")
    return user_id, company_id

  user_id, company_id = await committed(engine, seed_company)
  await upsert(engine, user_id, company_id, {"scanned": 2740})

  async def read(session: AsyncSession) -> tuple[UUID, str]:
    row = (
      await session.execute(
        text("SELECT id, updated_at::text FROM extension_data WHERE company_id = :c AND extension_id = :e AND key = :k"),
        {"c": company_id, "e": EXTENSION_ID, "k": KEY},
      )
    ).one()
    return row[0], row[1]

  row_id, version = await committed(engine, read)
  return Run(user_id, company_id, row_id, version)


class TestExtensionDataCompareAndSet:
  async def test_writes_once_for_a_version_and_a_second_write_on_the_same_version_matches_nothing(self, engine: AsyncEngine) -> None:
    run = await seed_run(engine)

    claim = await compare_and_set(engine, run.id, run.version, {"scanned": 2740, "lease": {"owner": "worker-1"}})
    assert len(claim) == 1
    assert claim[0] != run.version

    late = await compare_and_set(engine, run.id, run.version, {"scanned": 2740, "lease": {"owner": "worker-2"}})
    assert late == []

    assert await stored_value(engine, run.id) == {"scanned": 2740, "lease": {"owner": "worker-1"}}

  async def test_moves_the_version_on_the_tabs_upsert_so_a_workers_next_write_finds_nothing(self, engine: AsyncEngine) -> None:
    run = await seed_run(engine)
    claim = await compare_and_set(engine, run.id, run.version, {"scanned": 2740, "driver": "server"})
    held = claim[0]

    await upsert(engine, run.user_id, run.company_id, {"scanned": 2900, "driver": "browser"})

    after = await compare_and_set(engine, run.id, held, {"scanned": 7740, "driver": "server"})
    assert after == []
    assert await stored_value(engine, run.id) == {"scanned": 2900, "driver": "browser"}
