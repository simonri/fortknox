"""Port of tests/pg/kontantmetod-cutoff-unique.pg.test.ts: the live cut-off marker uniqueness on journal_entries and
the kontantmetod_cutoff_entries marker table (20260914150109) the two VAT functions read instead of the Swedish
descriptions.

- run: the concurrent live-marker race (two transactions that really overlap and commit, so on two raw connections to a
  scratch database of this module's own), the corporate-tax race guard, and the service role marking a valid pair.
- 'refuses a vändning marker with no mirrored cut-off and takes it once there is one' is split: a member marking the
  cut-off and then its mirrored vändning runs; its refusals are in the strict xfail below.
- strict xfail, expected values kept: the two refusals of guard_kontantmetod_cutoff_entry. The guard returns early
  unless `current_user IN ('anon', 'authenticated', 'service_role')`, roles Fortknox does not have (PLAN 4.1 step 4),
  so its trusted-caller branch lets every marker through (FOLLOWUPS: the closing module's cut-off writer has to refuse
  them, or the trigger has to read app.actor_type(), when it ports the writes).
- dropped: 'backfills every legacy description to its kind, and is idempotent' and 'marks a reversed legacy cut-off
  too' replay the one-time data backfill of migration 20260914150109 over production rows; Fortknox starts fresh with
  a schema-only baseline (PLAN 1 Data), as bas2026-retired-12xx-labels. 'is append-only: no UPDATE or DELETE for any
  API role, and anon sees nothing' asserts role grants, and 'shows a member only its own company markers' asserts RLS
  (PLAN 4.1 step 4; the kontantmetod_cutoff_entries policy rows stay open for the tenancy tests).
"""

import asyncio
from collections.abc import Iterator
from datetime import date
from uuid import UUID, uuid4

import asyncpg
import pytest
from api.common.db import DBContext, set_session_context
from api.tests.fixtures.pg import DEFAULT_LINES, Line, Seeded, as_user, insert_fiscal_period, insert_posted_journal_entry, refused, seed_company
from api.tests.fixtures.scratch import asyncpg_dsn, scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLE_GATED = pytest.mark.xfail(
  strict=True,
  reason="guard_kontantmetod_cutoff_entry refuses this only for current_user IN ('anon', 'authenticated', 'service_role') (no such roles; FOLLOWUPS)",
)

INSERT_MARKER = text("""
  INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id)
  VALUES (:c, :fp, :kind, :je)
""")


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "kontantmetod") as url:
    yield url


async def seed_committed(conn: asyncpg.Connection) -> Seeded:
  """seedCompany(), committed."""
  user_id, company_id, period_id = uuid4(), uuid4(), uuid4()
  async with conn.transaction():
    await conn.execute("INSERT INTO users (id, auth0_sub, email) VALUES ($1, $2, $3)", user_id, f"auth0|{user_id}", f"pg-real-{user_id}@test.invalid")
    await conn.execute("INSERT INTO companies (id, name, entity_type, created_by) VALUES ($1, 'Test AB', 'aktiebolag', $2)", company_id, user_id)
    await conn.execute("INSERT INTO company_members (company_id, user_id, role) VALUES ($1, $2, 'owner')", company_id, user_id)
    await conn.execute(
      """INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, is_closed)
         VALUES ($1, $2, $3, '2026', '2026-01-01', '2026-12-31', false)""",
      period_id,
      user_id,
      company_id,
    )
  return Seeded(user_id, company_id, period_id)


async def insert_posted_committed(conn: asyncpg.Connection, seeded: Seeded, voucher_number: int, description: str) -> UUID:
  """insertPostedJournalEntry: a draft, its default lines and draft -> posted in one committed transaction."""
  entry_id = uuid4()
  async with conn.transaction():
    await conn.execute(
      """INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                      description, source_type, source_id, status)
         VALUES ($1, $2, $3, $4, $5, 'A', '2026-12-31', $6, 'year_end', $4, 'draft')""",
      entry_id,
      seeded.user_id,
      seeded.company_id,
      seeded.fiscal_period_id,
      voucher_number,
      description,
    )
    await conn.execute(
      """INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order)
         VALUES ($1, '1930', 1000, 0, 0), ($1, '3001', 0, 1000, 1)""",
      entry_id,
    )
    await conn.execute("UPDATE journal_entries SET status = 'posted' WHERE id = $1", entry_id)
  return entry_id


async def year_end_entry(
  session: AsyncSession, seeded: Seeded, voucher_number: int, entry_date: date, description: str, lines: list[tuple[str, int, int]] | None = None
) -> UUID:
  # A vändning is booked on the next year's first day, in that year (enforce_entry_date_in_fiscal_period).
  period_id = None
  if entry_date.year == 2027:
    period_id = await session.scalar(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND name = '2027'"), {"c": seeded.company_id})
    period_id = period_id or await insert_fiscal_period(
      session, seeded.user_id, seeded.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027"
    )
  return await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=voucher_number,
    entry_date=entry_date,
    description=description,
    source_type="year_end",
    source_id=seeded.fiscal_period_id,
    fiscal_period_id=period_id,
    lines=[Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in lines] if lines else DEFAULT_LINES,
  )


async def mark(session: AsyncSession, seeded: Seeded, kind: str, entry_id: UUID) -> None:
  await session.execute(INSERT_MARKER, {"c": seeded.company_id, "fp": seeded.fiscal_period_id, "kind": kind, "je": entry_id})


class TestKontantmetodCutoffLiveMarkerUniqueness:
  async def test_allows_exactly_one_of_two_concurrent_live_markers(self, scratch_url: str) -> None:
    dsn = asyncpg_dsn(scratch_url)
    seed_conn, first, second = await asyncpg.connect(dsn), await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    try:
      seeded = await seed_committed(seed_conn)
      description = "Kundfordringar vid bokslut (kontantmetoden)"
      results = await asyncio.gather(
        insert_posted_committed(first, seeded, 11, description),
        insert_posted_committed(second, seeded, 12, description),
        return_exceptions=True,
      )
      assert len([result for result in results if not isinstance(result, BaseException)]) == 1
      rejected = [result for result in results if isinstance(result, BaseException)]
      assert len(rejected) == 1
      assert "journal_entries_kontantmetod_cutoff_live_marker_unique" in str(rejected[0])
    finally:
      for conn in (seed_conn, first, second):
        conn.terminate()

  async def test_preserves_the_corporate_tax_race_guard_without_blocking_other_year_end_entries(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    description = "Bokslutsdisposition: Bolagsskatt 20,6 %"

    await year_end_entry(session, seeded, 21, date(2026, 12, 31), description)
    async with refused(session, "uq_year_end_corporate_tax_per_period"):
      await year_end_entry(session, seeded, 22, date(2026, 12, 31), description)


class TestKontantmetodCutoffMarkers:
  @ROLE_GATED
  async def test_refuses_a_marker_on_a_verifikat_that_is_not_a_year_end_posting_for_that_period(self, session: AsyncSession) -> None:
    # Without this a member could mark an ordinary sale and take it out of their own momsdeklaration. Asserted from a
    # real member session: the guard is enforced for the API roles, not for migrations.
    seeded = await seed_company(session)
    ordinary_id = await insert_posted_journal_entry(session, seeded, voucher_number=140, description="Vanlig försäljning", source_type="invoice_created")

    async with as_user(session, seeded.user_id):
      async with refused(session, "must reference a year_end journal entry"):
        await mark(session, seeded, "receivable", ordinary_id)

  # Accounted's 'refuses a vändning marker with no mirrored cut-off and takes it once there is one' is split: the two
  # refusals are role-gated (strict xfail), the member marking the cut-off and then its mirrored vändning runs.
  @ROLE_GATED
  async def test_refuses_a_vandning_marker_with_no_mirrored_cut_off(self, session: AsyncSession) -> None:
    # What binds a marker to the cut-off writer without a shared secret: a vändning may only be marked when a marked
    # cut-off for the same period is its exact mirror.
    seeded = await seed_company(session)
    cutoff_id = await year_end_entry(session, seeded, 160, date(2026, 12, 31), "Avgränsning", [("1510", 1250, 0), ("2618", 0, 250), ("3001", 0, 1000)])
    reversal_id = await year_end_entry(session, seeded, 161, date(2027, 1, 1), "Vändning", [("1510", 0, 1250), ("2618", 250, 0), ("3001", 1000, 0)])
    unrelated_id = await year_end_entry(session, seeded, 162, date(2027, 1, 1), "Inte en vändning", [("2611", 500, 0), ("1930", 0, 500)])

    async with as_user(session, seeded.user_id):
      # No cut-off marker yet: the vändning cannot be marked at all.
      async with refused(session, "requires an already marked cut-off"):
        await mark(session, seeded, "receivable_reversal", reversal_id)

    async with as_user(session, seeded.user_id):
      await mark(session, seeded, "receivable", cutoff_id)
      await mark(session, seeded, "receivable_reversal", reversal_id)
      # An unrelated year-end entry cannot ride along on the real vändning.
      async with refused(session, "requires an already marked cut-off"):
        await mark(session, seeded, "payable_reversal", unrelated_id)

  async def test_takes_a_vandning_marker_once_its_mirrored_cut_off_is_marked(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    cutoff_id = await year_end_entry(session, seeded, 160, date(2026, 12, 31), "Avgränsning", [("1510", 1250, 0), ("2618", 0, 250), ("3001", 0, 1000)])
    reversal_id = await year_end_entry(session, seeded, 161, date(2027, 1, 1), "Vändning", [("1510", 0, 1250), ("2618", 250, 0), ("3001", 1000, 0)])

    async with as_user(session, seeded.user_id):
      await mark(session, seeded, "receivable", cutoff_id)
      # Now the mirror exists, so the real vändning goes through.
      await mark(session, seeded, "receivable_reversal", reversal_id)
    rows = await session.execute(
      text("SELECT kind, journal_entry_id FROM kontantmetod_cutoff_entries WHERE company_id = :c ORDER BY kind"), {"c": seeded.company_id}
    )
    assert [tuple(row) for row in rows] == [("receivable", cutoff_id), ("receivable_reversal", reversal_id)]

  async def test_lets_the_service_role_the_mcp_commit_path_mark_a_valid_pair(self, session: AsyncSession) -> None:
    # The guard runs SECURITY INVOKER, so it has to work for a caller that bypasses tenancy as well as for a member
    # session. The service role is the trusted server path: no user in the context.
    seeded = await seed_company(session)
    cutoff_id = await year_end_entry(
      session, seeded, 170, date(2026, 12, 31), "Avgränsning leverantörsskulder", [("2440", 0, 1250), ("2648", 250, 0), ("5410", 1000, 0)]
    )
    reversal_id = await year_end_entry(
      session, seeded, 171, date(2027, 1, 1), "Vändning leverantörsskulder", [("2440", 1250, 0), ("2648", 0, 250), ("5410", 0, 1000)]
    )

    await set_session_context(session, DBContext())
    await mark(session, seeded, "payable", cutoff_id)
    await mark(session, seeded, "payable_reversal", reversal_id)
    rows = await session.execute(text("SELECT kind FROM kontantmetod_cutoff_entries WHERE company_id = :c ORDER BY kind"), {"c": seeded.company_id})
    assert list(rows.scalars()) == ["payable", "payable_reversal"]
