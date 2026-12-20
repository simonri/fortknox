"""Port of tests/pg/underlag-left-on-replaced-copies.pg.test.ts and its script
tests/pg/sql/underlag-left-on-replaced-copies.sql (migration 20261110090000): the count behind the migration workspace's
offer to run "Hämta underlag" again. A live verifikat counts when it has no underlag while the copy a re-run migration
reversed, of the same source voucher in the same fiscal year, still holds one, and its year is open.

The RPC is api.documents.replaced_copy_underlag here. Its RLS is the company scope (PLAN 4.1 step 4), and the service
role a session without one.
"""

from dataclasses import dataclass, field
from datetime import date
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.documents.replaced_copy_underlag import underlag_left_on_replaced_copies
from api.tests.fixtures.pg import Line, commit_checks, insert_company, insert_company_member, insert_fiscal_period, insert_lines, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINES = (Line("5010", debit_amount=100), Line("1930", credit_amount=100))


async def run(session: AsyncSession, sql: str, **params: object) -> None:
  await session.execute(text(sql), params)


@dataclass(slots=True)
class Books:
  """One company's imported verifikat: each import run is a batch, and a verifikat's ordinal its place in the batch."""

  session: AsyncSession
  user_id: UUID
  company_id: UUID
  number: int = 0
  ordinals: dict[UUID, int] = field(default_factory=dict)

  async def batch(self, status: str) -> UUID:
    batch_id = uuid4()
    await run(
      self.session,
      """INSERT INTO sie_imports (id, company_id, user_id, filename, file_hash, sie_type, status)
         VALUES (:id, :c, :u, 'sie.se', md5(CAST(gen_random_uuid() AS text)), 4, :status)""",
      id=batch_id,
      c=self.company_id,
      u=self.user_id,
      status=status,
    )
    return batch_id

  async def entry(self, period_id: UUID, day: date, batch_id: UUID, series: str, source_number: int) -> UUID:
    """A posted imported verifikat of source voucher `series``source_number`."""
    entry_id = uuid4()
    self.number += 1
    ordinal = self.ordinals.get(batch_id, 0)
    self.ordinals[batch_id] = ordinal + 1
    await run(
      self.session,
      """INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                      source_type, status, source_voucher_series, source_voucher_number, import_batch_id, source_ordinal,
                                      source_content_hash)
         VALUES (:id, :u, :c, :fp, :number, :series, :day, 'Imported verifikat', 'import', 'draft', :series, :source, :batch, :ordinal,
                 repeat('a', 64))""",
      id=entry_id,
      u=self.user_id,
      c=self.company_id,
      fp=period_id,
      number=self.number,
      series=series,
      day=day,
      source=source_number,
      batch=batch_id,
      ordinal=ordinal,
    )
    await insert_lines(self.session, entry_id, LINES)
    await run(self.session, "UPDATE journal_entries SET status = 'posted' WHERE id = :id", id=entry_id)
    return entry_id

  async def replace(self, entry_id: UUID) -> None:
    """What undo_sie_import_chunk leaves of a first copy: a posted Makulering, then the original reversed."""
    storno = uuid4()
    self.number += 1
    await run(
      self.session,
      """INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                      source_type, status, reverses_id)
         SELECT CAST(:s AS uuid), user_id, company_id, fiscal_period_id, :number, 'M', entry_date, 'Makulering: ' || description, 'storno', 'draft', id
           FROM journal_entries WHERE id = :o""",
      s=storno,
      number=self.number,
      o=entry_id,
    )
    await insert_lines(self.session, storno, (Line("5010", credit_amount=100), Line("1930", debit_amount=100)))
    await run(self.session, "UPDATE journal_entries SET status = 'posted' WHERE id = :s", s=storno)
    await run(self.session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o", s=storno, o=entry_id)

  async def underlag(self, entry_id: UUID) -> None:
    await run(
      self.session,
      """INSERT INTO document_attachments (user_id, company_id, journal_entry_id, storage_path, file_name, sha256_hash, upload_source)
         VALUES (:u, :c, :e, :path, 'kvitto.pdf', repeat('a', 64), 'api')""",
      u=self.user_id,
      c=self.company_id,
      e=entry_id,
      path=f"test/{uuid4()}.pdf",
    )


async def test_counts_the_live_verifikat_whose_underlag_sits_on_the_copy_a_re_run_migration_reversed_in_open_years_only(session: AsyncSession) -> None:
  user = await insert_user(session)
  company, other = await insert_company(session, user), await insert_company(session, user)
  # The caller is a member of the first company only.
  await insert_company_member(session, company, user, "owner")
  fy = await insert_fiscal_period(session, user, company)
  fy_prev = await insert_fiscal_period(session, user, company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  fy_other = await insert_fiscal_period(session, user, other)

  books, others = Books(session, user, company), Books(session, user, other)
  first, second = await books.batch("replaced"), await books.batch("completed")
  prev_first, prev_second = await books.batch("replaced"), await books.batch("completed")
  other_first, other_second = await others.batch("replaced"), await others.batch("completed")

  # First copies, reversed by the re-run, and whether an earlier "Hämta underlag" put a file on them.
  copy_moved = await books.entry(fy, date(2026, 3, 2), first, "B", 1)
  copy_both = await books.entry(fy, date(2026, 3, 3), first, "B", 2)
  copy_bare = await books.entry(fy, date(2026, 3, 4), first, "B", 3)
  copy_alone = await books.entry(fy, date(2026, 3, 5), first, "B", 4)
  copy_series = await books.entry(fy, date(2026, 3, 6), first, "C", 5)
  copy_year = await books.entry(fy_prev, date(2025, 3, 9), prev_first, "B", 7)
  copy_locked = await books.entry(fy_prev, date(2025, 3, 10), prev_first, "B", 6)
  copy_other = await others.entry(fy_other, date(2026, 3, 2), other_first, "B", 1)
  for entry_id in (copy_moved, copy_both, copy_bare, copy_alone, copy_series, copy_year, copy_locked):
    await books.replace(entry_id)
  await others.replace(copy_other)

  # The live copies of the re-run.
  live_moved = await books.entry(fy, date(2026, 3, 2), second, "B", 1)  # B1: the copy holds the file, this has none.
  live_both = await books.entry(fy, date(2026, 3, 3), second, "B", 2)  # B2: has a file of its own.
  await books.entry(fy, date(2026, 3, 4), second, "B", 3)  # B3: neither copy has one.
  # B4: copy_alone has a file and no live copy (an undone year).
  await books.entry(fy, date(2026, 3, 6), second, "B", 5)  # B5: the file sits on series C.
  await books.entry(fy, date(2026, 3, 9), second, "B", 7)  # B7: the copy with the file is a year earlier.
  await books.entry(fy_prev, date(2025, 3, 10), prev_second, "B", 6)  # B6: the state, in a year locked afterwards.
  await others.entry(fy_other, date(2026, 3, 2), other_second, "B", 1)  # The other company has the state too.
  await commit_checks(session)

  for entry_id in (copy_moved, copy_both, live_both, copy_alone, copy_series, copy_year, copy_locked):
    await books.underlag(entry_id)
  await others.underlag(copy_other)
  # Before the lock the earlier year counts as well, so the 1 below is the lock's doing.
  assert await underlag_left_on_replaced_copies(session, company) == 2
  await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :id", id=fy_prev)

  assert await underlag_left_on_replaced_copies(session, company) == 1
  assert await underlag_left_on_replaced_copies(session, other) == 1

  # A member counts its own company, never another.
  async with company_scope(session, user, company):
    assert await underlag_left_on_replaced_copies(session, company) == 1
    assert await underlag_left_on_replaced_copies(session, other) == 0
  async with company_scope(session, user, other):
    assert await underlag_left_on_replaced_copies(session, other) == 0

  # What the run does: the live copy gets its own document and the count drops. The reversed copy keeps its file.
  await books.underlag(live_moved)
  assert await underlag_left_on_replaced_copies(session, company) == 0
  assert await scalar(session, "SELECT count(*) FROM document_attachments WHERE journal_entry_id = :id", id=copy_moved) == 1
