"""Port of src/lib/bookkeeping/__tests__/commit-contract-revenue.test.ts (5 cases): commit_contract_revenue, the engine
door to the commit_contract_revenue function, which posts the pågående-arbeten verifikat (K3 kapitel 23) and records
what it was computed from in one transaction. A refusal (not a K3 year, a register that changed since the adjustment
was computed, a later year's booking standing) leaves the draft cancelled and posts nothing; a posted verifikat is
announced with journal_entry.committed like every other.

The TS asserted the RPC payload and the cancel update on a mocked client; here the cases run on real Postgres with the
scenarios of tests/integrity/test_pg_contract_revenue.py and read the draft's status and the events. The door,
ContractRevenueRefusedError and the function itself (api.bookkeeping.contract_revenue, a bookkeeping PortStub) come
with engine.ts and errors.ts at f55bc8614 (bookkeeping.delta.20), so every case is needs_stub on that stub, as the
integrity file's booking cases are.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.engine_api05 import record_events
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, scalar
from api.tests.integrity.test_pg_contract_revenue import COMMIT, booking, configured_company, insert_draft, run
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub(COMMIT)]

ADJUSTMENT = [("1620", 200_000, 0), ("3095", 0, 200_000)]


async def door(session: AsyncSession, company: Seeded, entry_id: UUID, payload: dict[str, Any]) -> dict[str, Any]:
  draft = {"id": str(entry_id), "fiscal_period_id": str(company.fiscal_period_id)}
  return await engine.commit_contract_revenue(session, company.company_id, company.user_id, draft, payload)  # type: ignore[attr-defined]


async def status_of(session: AsyncSession, entry_id: UUID) -> str:
  return await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id)


async def not_k3(session: AsyncSession) -> tuple[Seeded, UUID]:
  company = await configured_company(session)
  await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k2' WHERE fiscal_period_id = :p", p=company.fiscal_period_id)
  return company, await insert_draft(session, company, ADJUSTMENT)


async def stale(session: AsyncSession) -> tuple[Seeded, UUID]:
  company = await configured_company(session)
  first = await insert_draft(session, company, ADJUSTMENT)
  await door(session, company, first, booking(200_000))
  return company, await insert_draft(session, company, ADJUSTMENT)


async def later_year(session: AsyncSession) -> tuple[Seeded, UUID]:
  company = await configured_company(session)
  y2027 = await insert_fiscal_period(session, company.user_id, company.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
  await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p", p=y2027)
  later = Seeded(company.user_id, company.company_id, y2027)
  later_entry = await insert_draft(session, later, [("1620", 300_000, 0), ("3095", 0, 300_000)], entry_date=date(2027, 12, 31))
  await door(session, later, later_entry, booking(300_000))
  return company, await insert_draft(session, company, ADJUSTMENT)


class TestCommitContractRevenue:
  async def test_commits_the_draft_with_the_booking_in_one_call_and_announces_the_verifikat(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await configured_company(session)
    entry_id = await insert_draft(session, company, ADJUSTMENT)
    emitted = record_events(monkeypatch)

    result = await door(session, company, entry_id, booking(200_000))

    assert result["entry"]["id"] == str(entry_id)
    assert result["entry"]["voucher_number"] > 0
    assert await status_of(session, entry_id) == "posted"
    assert len(emitted.of("journal_entry.committed")) == 1

  @pytest.mark.parametrize(
    ("prepare", "reason"),
    [
      pytest.param(not_k3, "not_k3", id="CONTRACT_REVENUE_NOT_K3"),
      pytest.param(stale, "stale", id="CONTRACT_REVENUE_STALE"),
      pytest.param(later_year, "later_year", id="CONTRACT_REVENUE_LATER_YEAR_BOOKED"),
    ],
  )
  async def test_answers_a_refusal_cancels_the_draft_and_announces_nothing(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, prepare: Any, reason: str
  ) -> None:
    from api.bookkeeping.service import ContractRevenueRefusedError  # type: ignore[attr-defined]

    company, entry_id = await prepare(session)
    emitted = record_events(monkeypatch)

    with pytest.raises(ContractRevenueRefusedError) as raised:
      await door(session, company, entry_id, booking(200_000))

    assert raised.value.reason == reason
    assert await status_of(session, entry_id) == "cancelled"
    assert emitted.of("journal_entry.committed") == []

  async def test_answers_any_other_failure_as_a_database_error_with_the_draft_cancelled(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The TS refused with a locked year (23514) on a mock; a draft off balansdagen is the function's own 22023 refusal
    that leaves the year open, so the cancel can run."""
    company = await configured_company(session)
    entry_id = await insert_draft(session, company, ADJUSTMENT, entry_date=date(2026, 6, 30))
    emitted = record_events(monkeypatch)

    with pytest.raises(BookkeepingDatabaseError):
      await door(session, company, entry_id, booking(200_000))

    assert await status_of(session, entry_id) == "cancelled"
    assert emitted.of("journal_entry.committed") == []
