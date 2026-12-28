"""Port of src/app/api/transactions/migration-coverage/__tests__/route.test.ts (5): GET
/transactions/migration-coverage, which open rows carry the "från perioden före din migrering" marker (crm#1239).

The detector is not mocked: the regression is that rows inside the old system's period were marked "most likely
already imported" on their date alone, so the real explaining-set detector runs over a ledger where one row is booked
(as two vouchers) and the others are not."""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import duplicate_payment_detection
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.ingest_world import statements
from api.tests.banking.previous_system_world import MigratedWorld
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PATH = "/transactions/migration-coverage"
COVERAGE_END = "2026-10-16"


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> MigratedWorld:
  return MigratedWorld(session, company, user)


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
  """The account of each ledger scan of the detector (the TS's get_unexplained_bank_legs calls)."""
  seen: list[str | None] = []
  fetch = duplicate_payment_detection.get_unexplained_bank_legs

  async def record(session: AsyncSession, company_id: str, bank_account_number: str | None, *args: Any) -> Any:
    seen.append(bank_account_number)
    return await fetch(session, company_id, bank_account_number, *args)

  monkeypatch.setattr(duplicate_payment_detection, "get_unexplained_bank_legs", record)
  return seen


async def migrated(world: MigratedWorld) -> UUID:
  """The ledger around the open rows: E19 + E20 pay one bank row together, A95 is a fee already linked."""
  await world.sie_import()
  account = await insert_cash_account(world.session, world.company, ledger_account="1930")
  await world.entry(date(2026, 9, 30), [("2440", 999, 0), ("1930", 0, 999)])
  await world.entry(date(2026, 9, 30), [("2440", 6875, 0), ("1930", 0, 6875)])
  fee = await world.entry(date(2026, 9, 18), [("6570", 1.85, 0), ("1930", 0, 1.85)])
  await world.tx(date(2026, 9, 18), "-1.85", cash_account_id=account, journal_entry_id=fee)
  await world.entry(date.fromisoformat(COVERAGE_END), [("1510", 50000, 0), ("3001", 0, 50000)])
  return account


class TestMigrationCoverage:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", PATH)).status_code == 401

  async def test_marks_nothing_and_reads_no_bank_rows_for_a_company_that_never_migrated(
    self, client: httpx.AsyncClient, session: AsyncSession, world: MigratedWorld
  ) -> None:
    await world.tx(date(2026, 9, 30))
    async with statements(session) as seen:
      res = await client.get(PATH)
    assert res.status_code == 200
    assert res.json() == {"data": {"coverage_end": None, "explained_ids": []}}
    assert not any("open_bank_rows" in s for s in seen)

  async def test_marks_only_the_row_the_ledger_explains_never_a_row_the_old_system_did_not_book(
    self, client: httpx.AsyncClient, world: MigratedWorld, scans: list[str | None]
  ) -> None:
    account = await migrated(world)
    # Paid two supplier invoices in one bank row: E19 + E20 on the same day.
    batch = await world.tx(date(2026, 9, 30), "-7874", cash_account_id=account)
    # Inside the old system's period, but nothing in the ledger books it.
    await world.tx(date(2026, 9, 18), "-27500", cash_account_id=account)
    # Same amount as A95, but A95 is 18 days away and already linked.
    await world.tx(date(2026, 10, 6), "-1.85", cash_account_id=account)
    res = await client.get(PATH)
    assert res.status_code == 200
    assert res.json() == {"data": {"coverage_end": COVERAGE_END, "explained_ids": [batch]}}
    # A 1930 row is searched across the whole bank range, not on 1930 alone.
    assert scans == [None]

  async def test_marks_nothing_when_the_ledger_scan_fails_the_marker_is_advisory_and_fails_open(
    self, client: httpx.AsyncClient, world: MigratedWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    account = await migrated(world)
    await world.tx(date(2026, 9, 30), "-7874", cash_account_id=account)

    async def refused(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("statement timeout")

    monkeypatch.setattr(duplicate_payment_detection, "get_unexplained_bank_legs", refused)
    res = await client.get(PATH)
    assert res.status_code == 200
    assert res.json()["data"]["explained_ids"] == []

  async def test_returns_no_ids_without_open_rows_in_the_period(self, client: httpx.AsyncClient, world: MigratedWorld, scans: list[str | None]) -> None:
    account = await migrated(world)
    await world.tx(date(2026, 10, 17), "-7874", cash_account_id=account)
    res = await client.get(PATH)
    assert res.status_code == 200
    assert res.json() == {"data": {"coverage_end": COVERAGE_END, "explained_ids": []}}
    assert scans == []
