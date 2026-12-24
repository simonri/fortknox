"""Port of src/app/api/transactions/previous-system/__tests__/route.test.ts (9): GET and POST
/transactions/previous-system (crm#1954). The selection is tested in test_previous_system_rows_lib.py; here the door:
auth, the role gate, the body, the stale cut-off and the answer."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import set_role
from api.tests.banking.ingest_world import statements
from api.tests.banking.previous_system_world import MigratedWorld
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PATH = "/transactions/previous-system"
CUTOFF = "2026-09-30"
CUTOFF_DAY = date(2026, 9, 30)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> MigratedWorld:
  return MigratedWorld(session, company, user)


async def migrated(world: MigratedWorld) -> None:
  await world.sie_import()
  await world.entry(CUTOFF_DAY)


class TestGet:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", PATH)).status_code == 401

  async def test_answers_no_cutoff_and_no_rows_for_a_company_without_a_completed_sie_import(
    self, client: httpx.AsyncClient, session: AsyncSession, world: MigratedWorld
  ) -> None:
    await world.entry(CUTOFF_DAY)
    await world.tx(date(2026, 6, 1))
    async with statements(session) as seen:
      res = await client.get(PATH)
    assert res.status_code == 200
    assert res.json() == {"data": {"cutoff": None, "count": 0, "first_date": None, "last_date": None}}
    assert not any("open_bank_rows" in s for s in seen)

  async def test_counts_the_open_rows_on_or_before_the_cutoff_not_the_later_ones_or_the_linked_ones(
    self, client: httpx.AsyncClient, world: MigratedWorld
  ) -> None:
    await migrated(world)
    await world.tx(date(2026, 5, 4))
    await world.tx(CUTOFF_DAY)
    await world.tx(date(2026, 10, 1))
    await world.tx(date(2026, 6, 6), invoice_id=uuid4())
    res = await client.get(PATH)
    assert res.status_code == 200
    assert res.json() == {"data": {"cutoff": CUTOFF, "count": 2, "first_date": "2026-05-04", "last_date": CUTOFF}}


class TestPost:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", PATH, json={"cutoff": CUTOFF})).status_code == 401

  async def test_returns_403_for_a_viewer_and_reads_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, world: MigratedWorld
  ) -> None:
    await migrated(world)
    a1 = await world.tx(date(2026, 5, 4))
    await set_role(session, company, user.id, "viewer")
    async with statements(session) as seen:
      res = await client.post(PATH, json={"cutoff": CUTOFF})
    assert res.status_code == 403
    assert not any("open_bank_rows" in s for s in seen)
    assert await world.ignored(a1) == [False]

  @pytest.mark.parametrize(
    "request_body",
    [
      pytest.param({}, id="no-body"),
      pytest.param({"json": {}}, id="no-cutoff"),
      pytest.param({"json": {"cutoff": "30 september"}}, id="not-a-date"),
    ],
  )
  async def test_returns_400_for_a_bad_body_and_writes_nothing(self, client: httpx.AsyncClient, world: MigratedWorld, request_body: dict[str, Any]) -> None:
    await migrated(world)
    a1 = await world.tx(date(2026, 5, 4))
    assert (await client.post(PATH, **request_body)).status_code == 400
    assert await world.ignored(a1) == [False]

  async def test_returns_409_and_writes_nothing_when_the_imported_books_now_end_another_day(self, client: httpx.AsyncClient, world: MigratedWorld) -> None:
    await migrated(world)
    a1 = await world.tx(date(2026, 5, 4))
    res = await client.post(PATH, json={"cutoff": "2026-08-31"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("CONFLICT", {"reason": "cutoff_changed", "cutoff": CUTOFF})
    assert error["message"] == "Importen har ändrats sedan sidan laddades. Ladda om sidan och försök igen."
    assert error["message_en"] == "The import has changed since the page loaded. Reload the page and try again."
    assert await world.ignored(a1) == [False]

  async def test_returns_409_when_the_sie_import_is_gone(self, client: httpx.AsyncClient, world: MigratedWorld) -> None:
    await world.entry(CUTOFF_DAY)
    await world.tx(date(2026, 5, 4))
    res = await client.post(PATH, json={"cutoff": CUTOFF})
    assert res.status_code == 409
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("CONFLICT", {"reason": "no_import", "cutoff": None})
    assert error["message"] == "Det finns ingen slutförd SIE-import längre. Ladda om sidan."
    assert error["message_en"] == "There is no completed SIE import any more. Reload the page."

  async def test_marks_the_rows_on_or_before_the_cutoff_with_the_ignore_flag_and_answers_their_ids(
    self, client: httpx.AsyncClient, world: MigratedWorld
  ) -> None:
    await migrated(world)
    a1, a2, after = [await world.tx(day) for day in (date(2026, 5, 4), CUTOFF_DAY, date(2026, 10, 1))]
    res = await client.post(PATH, json={"cutoff": CUTOFF})
    assert res.status_code == 200
    assert res.json() == {"data": {"cutoff": CUTOFF, "transaction_ids": [a1, a2]}}
    assert await world.ignored(a1, a2, after) == [True, True, False]
