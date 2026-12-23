"""Port of src/lib/transactions/__tests__/categorize-core.pre-fy.test.ts (5): pre-FY booking (#1825), a bank
transaction dated before the company's first räkenskapsår (the aktiekapital deposit paid in before registration).

ensure_fiscal_period never mints a calendar-year period for a pre-FY date, and categorize_matched_transaction books
it through the real create_transaction_journal_entry clamp: the entry lands in the first open period on its first day,
the real bank date in the verifikationstext. Only the engine's find_fiscal_period (no covering period) and
create_journal_entry (a posted verifikat built from the input lines) are faked, as the TS did.

The two "still creates" cases insert the year through insertFiscalYearAfter at the pin (banking.delta.17, on
bookkeeping's missingFiscalYears and insertFiscalYearAfter). Until then the port keeps the previous pin's upsert, whose
conflict target no constraint matches (42P10): it answers false and writes no period.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.transaction_entries import create_transaction_journal_entry
from api.tests.banking.categorize_core_world import Core, behind_categorize_core, core, mute_propagation, set_settings, tx
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row
from api.tests.ledger.conftest import insert_period
from api.transactions import categorize_core as core_module
from api.transactions.categorize_core import categorize_matched_transaction, ensure_fiscal_period
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["core"]


@pytest_asyncio.fixture
async def world(core: Core) -> Core:
  # The real first räkenskapsår starts at registration, 2026-05-12, and is shortened to the calendar year end.
  first = await insert_period(core.session, core.company, core.user.id, start=date(2026, 5, 12), end=date(2026, 12, 31))
  core.first_period = first  # type: ignore[attr-defined]
  return core


async def periods(c: Core) -> list[tuple[str, str]]:
  rows = await c.session.execute(
    text("SELECT period_start::text, period_end::text FROM fiscal_periods WHERE company_id = :c ORDER BY period_start"), {"c": c.company}
  )
  return [(r[0], r[1]) for r in rows]


async def test_performs_no_insert_when_the_date_predates_the_first_period_overlap_case(world: Core) -> None:
  # The calendar period 2026-01-01..2026-12-31 would OVERLAP the real first period: the guard returns before any upsert.
  ok = await ensure_fiscal_period(world.session, world.user.id, world.company, "2026-03-10", 1)
  assert ok is True
  assert await periods(world) == [("2026-05-12", "2026-12-31")]


async def test_performs_no_insert_when_the_date_predates_the_first_period_non_overlap_case(world: Core) -> None:
  # A deposit the calendar year BEFORE registration: 2025-01-01..2025-12-31 overlaps nothing, and the old code
  # silently created a bogus pre-registration räkenskapsår.
  ok = await ensure_fiscal_period(world.session, world.user.id, world.company, "2025-12-15", 1)
  assert ok is True
  assert await periods(world) == [("2026-05-12", "2026-12-31")]


@behind_categorize_core("ensureFiscalPeriod inserts the next year with insertFiscalYearAfter")
async def test_still_creates_the_next_period_for_a_date_after_the_latest_period(world: Core) -> None:
  ok = await ensure_fiscal_period(world.session, world.user.id, world.company, "2027-03-10", 1)
  assert ok is True
  assert await periods(world) == [("2026-05-12", "2026-12-31"), ("2027-01-01", "2027-12-31")]


@behind_categorize_core("ensureFiscalPeriod inserts the first year with insertFiscalYearAfter")
async def test_still_creates_the_first_period_when_the_company_has_none_at_all(core: Core) -> None:
  ok = await ensure_fiscal_period(core.session, core.user.id, core.company, "2026-03-10", 1)
  assert ok is True
  assert await periods(core) == [("2026-01-01", "2026-12-31")]


async def test_books_via_the_clamp_journal_entry_id_set_entry_on_the_first_day_of_the_first_period(world: Core, monkeypatch: pytest.MonkeyPatch) -> None:
  mute_propagation(monkeypatch, world)
  await set_settings(world.session, world.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  monkeypatch.setattr(core_module, "create_transaction_journal_entry", create_transaction_journal_entry)
  inputs: list[dict[str, Any]] = []

  async def find_fiscal_period(*_args: Any) -> None:
    return None

  async def create_journal_entry(_session: Any, _company: Any, _user: Any, input_: dict[str, Any]) -> dict[str, Any]:
    inputs.append(input_)
    lines = [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in input_["lines"]]
    return {**input_, "id": str(await posted_entry(world.session, world.company, world.user, lines))}

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  # A pre-FY date has no covering period, which is not a lock.
  world.period_lock = {"locked": False, "reason": "no_fiscal_period"}
  tx_id = await tx(
    world.session, world.company, world.user, amount=25000, amount_sek=25000, exchange_rate=1, tx_date=date(2026, 3, 10), description="Insättning aktiekapital"
  )

  result = await categorize_matched_transaction(world.session, world.user.id, world.company, tx_id, {"category": "private"})

  assert "error" not in result
  je = result["data"]["journal_entry_id"]
  # The clamp booked into the first period on its first day, keeping the real bank date in the verifikationstext.
  (input_,) = inputs
  assert str(input_["fiscal_period_id"]) == str(world.first_period)  # type: ignore[attr-defined]
  assert input_["entry_date"] == "2026-05-12"
  assert "Affärshändelse 2026-03-10" in input_["description"]
  # No bogus pre-registration räkenskapsår was minted along the way (2020 holds the faked engine's verifikat).
  assert [p for p in await periods(world) if p[0] != "2020-01-01"] == [("2026-05-12", "2026-12-31")]
  # The transaction row carries the new verifikat.
  stored = await fetch_row(world.session, "transactions", UUID(tx_id))
  assert str(stored["journal_entry_id"]) == je
