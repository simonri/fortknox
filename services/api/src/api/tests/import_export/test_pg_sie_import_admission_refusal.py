"""Port of tests/pg/sie-import-admission-refusal.pg.test.ts (8 cases; migration 20261016221500, crm#1272): one rule,
sie_import_admission_refusal, decides whether start_sie_import_job admits an import, and the preflight reads the same rule.

The case behind it: a company imported its first year, booked the next year's ingående balans by hand, then imported that
year's vouchers without the file's IB. That was refused as an existing SIE import, although the import would never book an
IB of its own. test_sie_admission.py covers the preflight over the rule.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.companies.scoping import company_scope
from api.sie.job_admission import sie_import_admission_refusal, start_sie_import_job
from api.tests.bookkeeping.sie_jobs import FISCAL_YEAR
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_lines, insert_posted_journal_entry, post, scalar, seed_company
from api.tests.import_export.arcim import insert_row, insert_sie_import
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EXISTING = "Existing SIE import requires reviewed replacement or reconciliation"
IB_LINES = (Line("1930", debit_amount=5000), Line("2081", credit_amount=5000))
YEAR = (date(2026, 1, 1), date(2026, 12, 31))


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest_asyncio.fixture
async def year_2025(session: AsyncSession, s: Seeded) -> UUID:
  return await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))


async def book_manual_ib(session: AsyncSession, s: Seeded) -> UUID:
  """The IB booked by hand for 2026, linked to the year as the opening-balance tool links it."""
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 1, 1), source_type="opening_balance", lines=IB_LINES)
  await session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": entry_id, "p": s.fiscal_period_id}
  )
  return entry_id


async def post_imported(session: AsyncSession, s: Seeded, batch: str, source_type: str, day: date, lines: tuple[Line, ...]) -> None:
  """A posted verifikat of the import `batch`."""
  entry_id = await insert_row(
    session,
    "journal_entries",
    company_id=s.company_id,
    user_id=s.user_id,
    fiscal_period_id=s.fiscal_period_id,
    voucher_number=1,
    voucher_series="A",
    entry_date=day,
    description="Synthetic",
    source_type=source_type,
    status="draft",
    import_batch_id=UUID(batch),
    source_ordinal=0,
    source_content_hash="a" * 64,
  )
  await insert_lines(session, entry_id, lines)
  await post(session, entry_id)


async def start(session: AsyncSession, s: Seeded, *, ib: bool) -> dict[str, Any]:
  options = {"importOpeningBalances": ib, "importTransactions": True}
  manifest = {
    "input": {"filename": "synthetic.se", "options": options, "mappings": [], "fiscalYear": FISCAL_YEAR},
    "file_storage_path": "synthetic.se",
  }
  return await start_sie_import_job(session, s.company_id, s.user_id, s.fiscal_period_id, "synthetic.se", "b" * 64, manifest)


async def start_refusal(session: AsyncSession, s: Seeded, *, ib: bool) -> str:
  with pytest.raises(RpcError) as refused:
    await start(session, s, ib=ib)
  assert refused.value.code == "55000"
  return str(refused.value)


async def rule(session: AsyncSession, s: Seeded, *, ib: bool) -> dict[str, Any] | None:
  return await sie_import_admission_refusal(session, s.company_id, s.fiscal_period_id, *YEAR, None, ib)


async def rule_for_a_new_year(session: AsyncSession, s: Seeded, year: int) -> dict[str, Any] | None:
  return await sie_import_admission_refusal(session, s.company_id, None, date(year, 1, 1), date(year, 12, 31), None, False)


class TestAYearWithAnIbBookedByHand:
  async def test_admits_the_years_vouchers_on_top_of_it_when_the_import_brings_no_ib(self, session: AsyncSession, s: Seeded) -> None:
    ib = await book_manual_ib(session, s)
    assert await rule(session, s, ib=False) is None
    job = await start(session, s, ib=False)
    assert (job["job_state"], job["manifest"]["prior_activity"]) == ("queued", False)
    # Nothing posted was touched.
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :e", e=ib) == "posted"

  async def test_refuses_an_import_that_would_book_the_files_ib_on_top_of_it(self, session: AsyncSession, s: Seeded) -> None:
    ib = await book_manual_ib(session, s)
    refusal = await start_refusal(session, s, ib=True)
    assert refusal.startswith(
      "SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE: Räkenskapsåret 2026-01-01 till 2026-12-31 har redan en bokförd ingående balans (verifikation A1, 2026-01-01)"
    )
    assert "Importera filen utan ingående balanser" in refusal
    # The preflight reads the same rule and gets the same answer.
    answer = await rule(session, s, ib=True)
    assert answer is not None
    assert refusal == f"SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE: {answer.pop('message')}"
    assert answer == {"reason": "opening_balance", "entry_id": str(ib), "voucher": "A1", "entry_date": "2026-01-01"}

  async def test_admits_a_continuation_import_whatever_its_ib_option(self, session: AsyncSession, s: Seeded, year_2025: UUID) -> None:
    """The job never books the file's IB then."""
    lines = (Line("1930", debit_amount=1000), Line("3001", credit_amount=1000))
    await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2025, 6, 1), fiscal_period_id=year_2025, lines=lines)
    await book_manual_ib(session, s)
    assert await rule(session, s, ib=True) is None
    assert (await start(session, s, ib=True))["manifest"]["prior_activity"] is True

  async def test_answers_the_member_exactly_as_the_imports_own_call(self, session: AsyncSession, s: Seeded) -> None:
    await book_manual_ib(session, s)
    own = await rule(session, s, ib=True)
    async with company_scope(session, s.user_id, s.company_id):
      answer = await rule(session, s, ib=True)
      assert answer is not None
      assert (answer["reason"], answer["voucher"]) == ("opening_balance", "A1")
      assert answer == own
      assert await rule(session, s, ib=False) is None


class TestWhatStillRefusesAsAnExistingImport:
  async def test_an_earlier_imports_verifikat_in_the_year_whatever_the_ib_option(self, session: AsyncSession, s: Seeded) -> None:
    earlier = await insert_sie_import(session, s.company_id, s.user_id)
    lines = (Line("1930", debit_amount=100), Line("3001", credit_amount=100))
    await post_imported(session, s, earlier, "import", date(2026, 2, 1), lines)
    assert await start_refusal(session, s, ib=False) == EXISTING
    assert await rule(session, s, ib=False) == {"reason": "existing_import", "import_id": earlier}
    assert await rule(session, s, ib=True) == {"reason": "existing_import", "import_id": earlier}

  async def test_an_ib_verifikat_an_import_booked(self, session: AsyncSession, s: Seeded) -> None:
    earlier = await insert_sie_import(session, s.company_id, s.user_id)
    await post_imported(session, s, earlier, "opening_balance", date(2026, 1, 1), IB_LINES)
    assert await start_refusal(session, s, ib=False) == EXISTING

  async def test_an_import_record_whose_year_overlaps_also_for_a_year_the_import_would_create(self, session: AsyncSession, s: Seeded) -> None:
    earlier = await insert_sie_import(session, s.company_id, s.user_id, fiscal_year_start=YEAR[0], fiscal_year_end=YEAR[1])
    assert await start_refusal(session, s, ib=False) == EXISTING
    assert await rule_for_a_new_year(session, s, 2026) == {"reason": "existing_import", "import_id": earlier}
    assert await rule_for_a_new_year(session, s, 2027) is None

  async def test_another_import_of_the_company_that_is_not_finished(self, session: AsyncSession, s: Seeded, year_2025: UUID) -> None:
    running = await insert_sie_import(session, s.company_id, s.user_id, status="pending", job_state="running", job_phase="vouchers", fiscal_period_id=year_2025)
    assert await start_refusal(session, s, ib=False) == "SIE import is unfinished: resume or undo it"
    assert await rule(session, s, ib=False) == {"reason": "unfinished_import", "import_id": running}
