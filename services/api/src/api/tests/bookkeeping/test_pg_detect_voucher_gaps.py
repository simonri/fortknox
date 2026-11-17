"""Port of tests/pg/detect-voucher-gaps.pg.test.ts (migration 20260927195505_detect_voucher_gaps_leading_gap): every
series starts at 1 in its fiscal period, so the numbers before the lowest surviving voucher are a gap like any hole
between two vouchers (#3150). The RPC is api.bookkeeping.journal_rpc.detect_voucher_gaps, called as the signed-in
owner (Accounted's withUserContext)."""

import pytest
from api.bookkeeping import journal_rpc
from api.tests.fixtures.pg import Seeded, as_user, insert_posted_journal_entry, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_series(session: AsyncSession, numbers: list[int], series: str = "A") -> Seeded:
  seeded = await seed_company(session)
  for voucher_number in numbers:
    await insert_posted_journal_entry(session, seeded, voucher_series=series, voucher_number=voucher_number)
  return seeded


async def detect(session: AsyncSession, seeded: Seeded, series: str = "A") -> list[dict[str, int]]:
  async with as_user(session, seeded.user_id):
    return await journal_rpc.detect_voucher_gaps(session, seeded.company_id, seeded.fiscal_period_id, series)


class TestDetectVoucherGaps:
  async def test_reports_the_numbers_before_the_first_voucher_as_a_gap(self, session: AsyncSession) -> None:
    seeded = await seed_series(session, [6, 7])
    assert await detect(session, seeded) == [{"gap_start": 1, "gap_end": 5}]

  async def test_reports_a_leading_gap_and_an_inner_gap_together_in_order(self, session: AsyncSession) -> None:
    seeded = await seed_series(session, [3, 5])
    assert await detect(session, seeded) == [{"gap_start": 1, "gap_end": 2}, {"gap_start": 4, "gap_end": 4}]

  async def test_keeps_reporting_inner_gaps_in_a_series_that_starts_at_1(self, session: AsyncSession) -> None:
    seeded = await seed_series(session, [1, 2, 5])
    assert await detect(session, seeded) == [{"gap_start": 3, "gap_end": 4}]

  async def test_reports_nothing_for_an_unbroken_series_or_an_empty_one(self, session: AsyncSession) -> None:
    seeded = await seed_series(session, [1, 2, 3])
    assert await detect(session, seeded) == []
    assert await detect(session, seeded, "B") == []
