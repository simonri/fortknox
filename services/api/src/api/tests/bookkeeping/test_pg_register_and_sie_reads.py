"""The four posted-verifikat reads of db_objects bookkeeping whose only callers are reports' and import_export's
(get_journal_register_page, get_journal_register_totals, latest_posted_vouchers, check_sie_import_duplicate_vouchers):
the cases of tests/pg/ledger-account-days.pg.test.ts and tests/pg/sie-import-invariants.pg.test.ts that drive them. The
rest of those two files stays with its owners.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.journal_register_rpc import get_journal_register_page, get_journal_register_totals, latest_posted_vouchers
from api.bookkeeping.live_journal_entry import LiveEntry, live_journal_entry
from api.bookkeeping.sie_duplicate_vouchers import check_sie_import_duplicate_vouchers
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_balanced_lines,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  other = await seed_company(session)
  for series, number, day in (("A", 2, 5), ("A", 1, 20), ("B", 1, 9), ("B", 40, 1), ("", 3, 7)):
    await insert_posted_journal_entry(session, s, voucher_number=number, voucher_series=series, entry_date=date(2026, 2, day))
  await insert_posted_journal_entry(
    session,
    s,
    voucher_number=4,
    entry_date=date(2026, 8, 10),
    lines=(Line("3001", credit_amount="80.10"), Line("1510", debit_amount="100.13"), Line("2611", credit_amount="20.03")),
  )
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE company_id = :c AND voucher_number = 2"), {"c": s.company_id})
  await insert_draft_journal_entry(session, s)
  await insert_posted_journal_entry(session, other, voucher_number=99, voucher_series="Z")
  return s


class TestJournalRegister:
  @pytest.mark.parametrize("limit", [1, 2, 3, 200])
  async def test_the_pages_read_to_the_end_are_the_verifikat_in_registration_order(self, session: AsyncSession, world: Seeded, limit: int) -> None:
    seen: list[dict[str, Any]] = []
    after = None
    while page := await get_journal_register_page(session, world.company_id, world.fiscal_period_id, after=after, limit=limit):
      assert len(page) <= limit
      assert page[0] not in seen
      seen += page
      after = page[-1]
    # An empty series counts as A.
    assert [(e["voucher_series"], e["voucher_number"], e["status"]) for e in seen] == [
      ("A", 1, "posted"),
      ("A", 2, "reversed"),
      ("A", 3, "posted"),
      ("A", 4, "posted"),
      ("B", 1, "posted"),
      ("B", 40, "posted"),
    ]
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in seen[3]["lines"]] == [
      ("1510", Decimal("100.13"), 0),
      ("2611", 0, Decimal("20.03")),
      ("3001", 0, Decimal("80.10")),
    ]
    assert seen[3]["entry_date"] == "2026-08-10"

  @pytest.mark.parametrize("ready", [True, False], ids=["from the day summaries", "from the lines"])
  async def test_the_totals_are_the_whole_years_count_and_sums(self, session: AsyncSession, world: Seeded, ready: bool) -> None:
    await session.execute(
      text(
        "INSERT INTO ledger_account_days_companies (company_id) VALUES (:c) ON CONFLICT DO NOTHING"
        if ready
        else "DELETE FROM ledger_account_days_companies WHERE company_id = :c"
      ),
      {"c": world.company_id},
    )
    sums = (
      await session.execute(
        text("""
          SELECT count(DISTINCT e.id) AS n, sum(l.debit_amount) AS d, sum(l.credit_amount) AS k
            FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
           WHERE e.company_id = :c AND e.status IN ('posted', 'reversed')
        """),
        {"c": world.company_id},
      )
    ).one()
    totals = await get_journal_register_totals(session, world.company_id, world.fiscal_period_id)
    assert totals == {"total_entries": sums.n, "total_debit": sums.d, "total_credit": sums.k}
    assert totals["total_entries"] == 6


class TestLatestPostedVouchers:
  @pytest.mark.parametrize(
    ("from_date", "to_date", "expected"),
    [
      (None, "2026-12-31", {"A": 4, "B": 40}),
      (None, "2026-02-10", {"A": 3, "B": 40}),
      ("2026-02-05", "2026-02-09", {"A": 3, "B": 1}),
      ("2026-02-20", "2026-02-20", {"A": 1}),
      ("2026-02-21", None, {"A": 4}),
      ("2026-11-01", "2026-11-30", {}),
    ],
  )
  async def test_is_the_max_per_series_of_the_posted_window(
    self, session: AsyncSession, world: Seeded, from_date: str | None, to_date: str | None, expected: dict[str, int]
  ) -> None:
    rows = await latest_posted_vouchers(session, world.company_id, world.fiscal_period_id, from_date, to_date)
    assert {r["voucher_series"]: r["last_number"] for r in rows} == expected


async def _imported(session: AsyncSession, s: Seeded, number: int, source: int, *, batch: bool, day: date = date(2026, 2, 1), **kwargs: Any) -> UUID:
  entry_id = await insert_draft_journal_entry(session, s, voucher_number=number, source_type="import", legacy_import=not batch, entry_date=day, **kwargs)
  await insert_balanced_lines(session, entry_id)
  await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
  await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER guard_sie_entry_provenance"))
  await session.execute(
    text("UPDATE journal_entries SET source_voucher_series = 'A', source_voucher_number = :n WHERE id = :id"), {"n": source, "id": entry_id}
  )
  await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER guard_sie_entry_provenance"))
  return entry_id


async def _post(session: AsyncSession, entry_id: UUID) -> None:
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})


async def _page_of(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The page that holds exactly this company."""
  before = (await session.execute(text("SELECT id FROM companies WHERE id < :c ORDER BY id DESC LIMIT 1"), {"c": company_id})).scalar_one_or_none()
  return await check_sie_import_duplicate_vouchers(session, before, 1)


async def _scan_all(session: AsyncSession, page_size: int) -> dict[str, int]:
  keys = ("companies_checked", "duplicate_groups", "extra_vouchers", "legacy_duplicate_groups", "legacy_extra_vouchers")
  total = dict.fromkeys(keys, 0)
  after = None
  while True:
    page = await check_sie_import_duplicate_vouchers(session, after, page_size)
    # The last page says so itself: the scan never needs an empty page to end.
    assert page["companies_checked"] > 0 or after is None
    for key in keys:
      total[key] += page[key]
    if page["done"]:
      return total
    after = page["last_company_id"]


def _counts(page: dict[str, Any]) -> tuple[int, int, int, int]:
  return (page["duplicate_groups"], page["extra_vouchers"], page["legacy_duplicate_groups"], page["legacy_extra_vouchers"])


class TestCheckSieImportDuplicateVouchers:
  async def test_finds_a_batch_owned_voucher_posted_again_beside_a_legacy_one(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for number, source, batch in ((1, 7, True), (2, 7, False), (3, 8, False)):
      await _post(session, await _imported(session, s, number, source, batch=batch))
    page = await _page_of(session, s.company_id)
    assert (page["companies_checked"], page["last_company_id"]) == (1, str(s.company_id))
    assert _counts(page) == (1, 1, 0, 0)
    assert page["duplicate_samples"] == [
      {
        "company_id": str(s.company_id),
        "fiscal_period_id": str(s.fiscal_period_id),
        "source_voucher_series": "A",
        "source_voucher_number": 7,
        "entry_date": "2026-02-01",
        "n": 2,
      }
    ]

  async def test_reports_a_copy_made_only_of_pre_batch_vouchers_as_legacy(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for number, source in ((1, 7), (2, 7), (3, 8)):
      await _post(session, await _imported(session, s, number, source, batch=False))
    page = await _page_of(session, s.company_id)
    assert _counts(page) == (0, 0, 1, 1)
    assert page["duplicate_samples"] == []

  async def test_the_pages_partition_the_companies(self, session: AsyncSession) -> None:
    before = await _scan_all(session, 2)
    s = await seed_company(session)
    for number, source, batch in ((1, 7, True), (2, 7, False), (3, 7, False), (4, 9, False), (5, 9, False)):
      await _post(session, await _imported(session, s, number, source, batch=batch))
    after = await _scan_all(session, 2)
    assert after["companies_checked"] == await scalar(session, "SELECT count(*) FROM companies")
    assert {key: after[key] - before[key] for key in after if key != "companies_checked"} == {
      "duplicate_groups": 1,
      "extra_vouchers": 2,
      "legacy_duplicate_groups": 1,
      "legacy_extra_vouchers": 1,
    }

  async def test_another_date_a_draft_and_another_fiscal_year_are_no_copies(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    earlier = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    await _post(session, await _imported(session, s, 1, 7, batch=True))
    await _post(session, await _imported(session, s, 2, 7, batch=False, day=date(2026, 9, 1)))
    await _imported(session, s, 3, 7, batch=False)
    await _post(session, await _imported(session, s, 1, 7, batch=False, day=date(2025, 2, 1), fiscal_period_id=earlier))
    assert _counts(await _page_of(session, s.company_id)) == (0, 0, 0, 0)

  async def test_answers_done_with_an_empty_page_past_the_last_company(self, session: AsyncSession) -> None:
    last = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    timeout = await scalar(session, "SELECT current_setting('statement_timeout')")
    assert await check_sie_import_duplicate_vouchers(session, last, 500) == {
      "companies_checked": 0,
      "last_company_id": last,
      "done": True,
      "duplicate_groups": 0,
      "extra_vouchers": 0,
      "duplicate_samples": [],
      "legacy_duplicate_groups": 0,
      "legacy_extra_vouchers": 0,
    }
    assert await scalar(session, "SELECT current_setting('statement_timeout')") == timeout


async def test_live_journal_entry_never_reads_another_companys_verifikat(session: AsyncSession) -> None:
  s, other = await seed_company(session), await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  assert await live_journal_entry(session, s.company_id, entry_id) == LiveEntry(entry_id, False)
  assert await live_journal_entry(session, other.company_id, entry_id) == LiveEntry(None, False)
