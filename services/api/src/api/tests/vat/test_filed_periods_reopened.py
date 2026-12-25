"""src/lib/vat/__tests__/filed-periods-reopened.test.ts, over filings read from the company's deadlines."""

import pytest
import pytest_asyncio
from api.tests.vat.conftest import Filer
from api.vat.service import filed_vat_periods_reopened_by

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def filed(broken: Filer) -> Filer:
  """Q1 2026, and helårsmoms for the räkenskapsår 2025-07-01 - 2026-06-30."""
  await broken.deadline(tax_period="2026-Q1", is_completed=True, completed_at="2026-05-10T12:00:00+00:00", status="submitted")
  await broken.deadline(
    tax_deadline_type="moms_yearly", tax_period="2025/2026", is_completed=True, completed_at="2026-08-20T12:00:00+00:00", status="submitted"
  )
  return broken


class TestFiledVatPeriodsReopenedBy:
  async def test_judges_every_cadence_by_the_range_its_record_declares_a_broken_rakenskapsar_included(self, filed: Filer) -> None:
    # Lock moves back from 2026-06-30 to 2026-03-31: Q1 stays locked, the räkenskapsår ending in June reopens for its last
    # quarter.
    assert await filed_vat_periods_reopened_by(filed.session, filed.company_id, "2026-06-30", "2026-03-31") == [
      {"tax_period": "2025/2026", "period_start": "2025-07-01", "period_end": "2026-06-30", "filed_on": "2026-08-20"}
    ]

  async def test_reports_nothing_when_the_lock_moves_forward_or_nothing_is_locked(self, filed: Filer) -> None:
    assert await filed_vat_periods_reopened_by(filed.session, filed.company_id, None, "2026-01-01") == []
    assert await filed_vat_periods_reopened_by(filed.session, filed.company_id, "2026-03-31", "2026-06-30") == []
