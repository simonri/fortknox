"""Port of tests/pg/sie-import-invariants.pg.test.ts: the weekly SIE import invariant checks on real rows.

The duplicate check's own cases (a batch-owned copy, legacy copies, the pages partitioning the companies, drafts and other
years, the empty last page) are in tests/bookkeeping/test_pg_register_and_sie_reads.py, with the RPC's port. Here: a reused
number on another date, the index the page reads, why a legacy copy goes unalerted (the database refuses every other way to
add one), and the job check on an orphaned batch.

Dropped (PLAN 4.1 step 4, no database roles): the EXECUTE grants of the two functions and their run as service_role. What
that run answers (one company checked, the job check's keys) the cases above and test_sie_invariants_cron.py assert."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.sie_duplicate_vouchers import check_sie_import_duplicate_vouchers
from api.sie.import_invariants import check_sie_import_job_invariants
from api.tests.fixtures.pg import Seeded, insert_balanced_lines, insert_draft_journal_entry, insert_fiscal_period, post, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NO_COPIES = {"duplicate_groups": 0, "extra_vouchers": 0, "duplicate_samples": [], "legacy_duplicate_groups": 0, "legacy_extra_vouchers": 0}


async def import_job(session: AsyncSession, s: Seeded, period: UUID, state: str) -> UUID:
  done = state == "completed"
  return await scalar(
    session,
    """INSERT INTO sie_imports (company_id, user_id, execution_actor_id, filename, file_hash, status, sie_type, fiscal_period_id, job_state,
                                job_phase, job_kind)
       VALUES (:c, :u, :u, 'synthetic.se', :hash, :status, 4, :p, :state, :phase, 'import') RETURNING id""",
    c=s.company_id,
    u=s.user_id,
    hash=str(uuid4()),
    status="completed" if done else "pending",
    p=period,
    state=state,
    phase="finalize" if done else "vouchers",
  )


async def imported(session: AsyncSession, s: Seeded, number: int, source: int, day: date = date(2026, 2, 1), batch: UUID | None = None) -> UUID:
  """A posted imported verifikat of source voucher A<source>; without a batch, one from before imports had any."""
  if batch is None:
    entry_id = await insert_draft_journal_entry(session, s, voucher_number=number, source_type="import", legacy_import=True, entry_date=day)
    await session.execute(
      text("UPDATE journal_entries SET source_voucher_series = 'A', source_voucher_number = :n WHERE id = :id"), {"n": source, "id": entry_id}
    )
  else:
    entry_id = await scalar(
      session,
      """INSERT INTO journal_entries (company_id, user_id, fiscal_period_id, voucher_series, voucher_number, source_type, source_voucher_series,
                                      source_voucher_number, entry_date, description, status, import_batch_id, source_ordinal, source_content_hash)
         VALUES (:c, :u, :p, 'A', :number, 'import', 'A', :source, :day, 'Synthetic import', 'draft', :batch, :number, repeat('b', 64)) RETURNING id""",
      c=s.company_id,
      u=s.user_id,
      p=s.fiscal_period_id,
      number=number,
      source=source,
      day=day,
      batch=batch,
    )
  await insert_balanced_lines(session, entry_id)
  await post(session, entry_id)
  return entry_id


class TestDuplicateVouchers:
  async def test_a_reused_source_number_on_another_date_in_the_same_year_is_another_voucher(self, session: AsyncSession) -> None:
    # A first year longer than twelve months, where the old system restarted its numbering each calendar year.
    s = await seed_company(session)
    job = await import_job(session, s, s.fiscal_period_id, "completed")
    await imported(session, s, 1, 1, date(2026, 1, 5))
    await imported(session, s, 2, 1, date(2026, 9, 1))
    await imported(session, s, 3, 2, date(2026, 1, 7), job)
    await imported(session, s, 4, 2, date(2026, 9, 3))
    before = await session.scalar(text("SELECT id FROM companies WHERE id < :c ORDER BY id DESC LIMIT 1"), {"c": s.company_id})
    page = await check_sie_import_duplicate_vouchers(session, before, 1)
    assert page["last_company_id"] == str(s.company_id)
    assert {key: page[key] for key in NO_COPIES} == NO_COPIES

  async def test_reads_a_page_from_the_partial_index_in_group_order_without_a_sort_or_a_hash_table(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await imported(session, s, 1, 7)
    # With the paths a handful of rows makes cheap priced out, the plan names the index only if its predicate covers the
    # page query's filter and its keys give the grouping order.
    for knob in ("seqscan", "bitmapscan", "sort", "incremental_sort", "hashagg"):
      await session.execute(text(f"SET LOCAL enable_{knob} = off"))
    plan = json.dumps(
      await scalar(
        session,
        """EXPLAIN (FORMAT JSON)
           SELECT company_id, fiscal_period_id, source_voucher_series, source_voucher_number, count(*) n
             FROM journal_entries
            WHERE source_type = 'import' AND status = 'posted' AND source_voucher_series IS NOT NULL AND source_voucher_number IS NOT NULL
              AND company_id BETWEEN :c AND :c
            GROUP BY company_id, fiscal_period_id, source_voucher_series, source_voucher_number HAVING count(*) > 1""",
        c=s.company_id,
      )
    )
    assert "idx_journal_entries_posted_import_source_voucher" in plan
    for node in ('"Node Type": "Sort"', '"Node Type": "Incremental Sort"', '"Node Type": "Seq Scan"', '"Strategy": "Hashed"'):
      assert node not in plan


class TestWhyLegacyCopiesGoUnalerted:
  """The database refuses every other way to add a copy."""

  async def _insert(self, session: AsyncSession, s: Seeded, source_type: str, series: str | None, number: int | None) -> UUID:
    return await scalar(
      session,
      """INSERT INTO journal_entries (company_id, user_id, fiscal_period_id, voucher_series, voucher_number, source_type, source_voucher_series,
                                      source_voucher_number, entry_date, description, status)
         VALUES (:c, :u, :p, 'A', 1, :type, :series, :number, '2026-02-01', 'Synthetic voucher', 'draft') RETURNING id""",
      c=s.company_id,
      u=s.user_id,
      p=s.fiscal_period_id,
      type=source_type,
      series=series,
      number=number,
    )

  async def test_refuses_a_new_imported_voucher_without_a_batch_identity(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session) as refusal:
      await self._insert(session, s, "import", "A", 7)
    assert refusal.sqlstate == "23514"

  async def test_refuses_to_turn_a_voucher_into_an_import_without_a_batch_identity(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await self._insert(session, s, "manual", None, None)
    async with refused(session) as refusal:
      await session.execute(
        text("UPDATE journal_entries SET source_type = 'import', source_voucher_series = 'A', source_voucher_number = 7 WHERE id = :i"), {"i": entry_id}
      )
    assert refusal.sqlstate == "23514"

  async def test_refuses_to_post_a_second_batch_owned_voucher_for_the_same_source_voucher(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await import_job(session, s, s.fiscal_period_id, "completed")
    second = await import_job(session, s, s.fiscal_period_id, "completed")
    await imported(session, s, 1, 7, batch=first)
    async with refused(session) as refusal:
      await imported(session, s, 2, 7, batch=second)
    assert refusal.sqlstate == "23505"


class TestJobInvariants:
  async def _hold(self, session: AsyncSession, period: UUID, job: UUID) -> None:
    await session.execute(text("UPDATE fiscal_periods SET import_hold = :j WHERE id = :p"), {"p": period, "j": job})

  async def _holds(self, session: AsyncSession) -> tuple[Any, Any]:
    found = await check_sie_import_job_invariants(session)
    return found["stale_holds"], found["missing_holds"]

  async def test_finds_a_year_held_by_a_finished_job_and_an_unfinished_job_its_year_does_not_hold(self, session: AsyncSession) -> None:
    stale, missing = await self._holds(session)
    s = await seed_company(session)
    earlier = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    await self._hold(session, s.fiscal_period_id, await import_job(session, s, s.fiscal_period_id, "completed"))
    await import_job(session, s, earlier, "running")
    assert await self._holds(session) == (stale + 1, missing + 1)

  async def test_does_not_count_a_running_job_that_holds_its_fiscal_year(self, session: AsyncSession) -> None:
    before = await self._holds(session)
    s = await seed_company(session)
    await self._hold(session, s.fiscal_period_id, await import_job(session, s, s.fiscal_period_id, "running"))
    assert await self._holds(session) == before
