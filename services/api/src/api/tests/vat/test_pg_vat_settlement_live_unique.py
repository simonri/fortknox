"""Port of tests/pg/vat-settlement-live-unique.pg.test.ts (accounted#58): journal_entries_vat_settlement_live_unique
(migration 20261101002920), one live (draft or posted) momsredovisning per (company, source_id). bookVatSettlement writes
source_id = vatSettlementSourceId(company, period), so two bookings of the same period that both passed the "already posted"
read cannot both post.

vat_settlement_source_id is reports' (reports.api.09): while it is a stub, a key of the same inputs stands in.
"""

from collections.abc import Mapping
from datetime import date
from typing import Any
from uuid import NAMESPACE_OID, UUID, uuid5

import pytest
from api.reports import vat_settlement_booking
from api.tests.fixtures.kontantmetod_carry import CashCompany, storno_entry
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, refused, seed_company
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.tests.vat.race import committed
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INDEX = "journal_entries_vat_settlement_live_unique"
LINES = (Line("2611", debit_amount=2500), Line("2650", credit_amount=2500))
Q1 = {"start": "2026-01-01", "end": "2026-03-31"}
Q2 = {"start": "2026-04-01", "end": "2026-06-30"}


@pytest.fixture(autouse=True)
def source_ids(monkeypatch: pytest.MonkeyPatch) -> None:
  def keyed(company_id: str, period: Mapping[str, Any]) -> str:
    return str(uuid5(NAMESPACE_OID, f"{company_id}:{period['start']}:{period['end']}"))

  fake_if_stubbed(monkeypatch, vat_settlement_booking, "vat_settlement_source_id", keyed)


def header(seeded: Seeded, period: Mapping[str, str] = Q1) -> dict[str, Any]:
  return {
    "entry_date": date.fromisoformat(period["end"]),
    "description": "Momsredovisning Kvartal 1 2026",
    "source_type": "vat_settlement",
    "source_id": UUID(vat_settlement_booking.vat_settlement_source_id(str(seeded.company_id), period)),
  }


async def book(session: AsyncSession, seeded: Seeded, number: int, **columns: Any) -> UUID:
  return await insert_posted_journal_entry(session, seeded, voucher_number=number, lines=LINES, **{**header(seeded), **columns})


class TestVatSettlementLiveUniqueness:
  async def test_lets_exactly_one_of_two_concurrent_settlements_of_a_period_post(self, scratch_url: str) -> None:
    (seeded,) = await committed(scratch_url, seed_company)
    results = await committed(scratch_url, lambda session: book(session, seeded, 31), lambda session: book(session, seeded, 32))
    assert len([result for result in results if isinstance(result, UUID)]) == 1, results
    (rejected,) = [result for result in results if not isinstance(result, UUID)]
    assert isinstance(rejected, IntegrityError)
    assert INDEX in str(rejected)

  async def test_refuses_the_draft_insert_while_the_period_has_a_live_draft_with_the_key(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_draft_journal_entry(session, seeded, **header(seeded))
    async with refused(session, INDEX):
      await book(session, seeded, 33)

  async def test_a_reversed_or_cancelled_settlement_leaves_the_period_bookable_again(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    company = CashCompany(seeded.user_id, seeded.company_id, seeded.fiscal_period_id, seeded.fiscal_period_id)
    await storno_entry(session, company, await book(session, seeded, 34), on=date(2026, 3, 31))
    cancelled = await insert_draft_journal_entry(session, seeded, **header(seeded))
    await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": cancelled})
    await book(session, seeded, 35)
    statuses = await session.execute(
      text("SELECT status FROM journal_entries WHERE company_id = :c AND source_type = 'vat_settlement' ORDER BY status"), {"c": seeded.company_id}
    )
    assert statuses.scalars().all() == ["cancelled", "posted", "reversed"]

  async def test_does_not_tie_other_periods_keyless_settlements_or_other_source_types(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await book(session, seeded, 41)
    # Another quarter.
    await book(session, seeded, 42, **header(seeded, Q2))
    # Booked from the journal entry form or imported: no source_id.
    await book(session, seeded, 43, source_id=None)
    await book(session, seeded, 44, source_id=None)
    # The same id under another source_type is outside the predicate.
    await book(session, seeded, 45, source_type="manual")
    # Another company's same period, and even the same key there.
    other = await seed_company(session)
    await book(session, other, 46)
    await book(session, other, 47, source_id=header(seeded)["source_id"])
