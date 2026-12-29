"""A file imported twice before the import jobs, for the suites of the reviewed repair (api.sie.duplicate_repair)."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from api.sie.duplicate_repair import stage_sie_duplicate_repair
from api.sie.job_rpc import Job
from api.sie.job_writer import repair_content_hash_sql
from api.tests.bookkeeping.sie_jobs import seed_sie_job
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines, post, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

REVIEW = "d" * 64
DAY = date(2026, 2, 1)


@dataclass(slots=True)
class Duplicates:
  """Two posted verifikat of one source voucher, A1 of the old system, neither with an import batch."""

  s: Seeded
  keep: UUID
  reverse: UUID
  content_hash: str

  def pair(self, **changed: Any) -> dict[str, Any]:
    return {"keepId": str(self.keep), "reverseId": str(self.reverse), "contentHash": self.content_hash, "keepLinks": [], "reverseLinks": [], **changed}


async def seed_duplicates(session: AsyncSession) -> Duplicates:
  s = (await seed_sie_job(session)).s
  ids = []
  for number in (1, 2):
    entry_id = await insert_draft_journal_entry(
      session, s, voucher_number=number, source_type="import", legacy_import=True, entry_date=DAY, description="Legacy duplicate"
    )
    await session.execute(text("UPDATE journal_entries SET source_voucher_series = 'A', source_voucher_number = 1 WHERE id = :id"), {"id": entry_id})
    await insert_lines(session, entry_id, (Line("1930", debit_amount=100), Line("3001", credit_amount=100)))
    await post(session, entry_id)
    ids.append(entry_id)
  await session.execute(
    text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', 2)"),
    {"c": s.company_id, "u": s.user_id, "p": s.fiscal_period_id},
  )
  content_hash = await scalar(session, f"SELECT {repair_content_hash_sql('CAST(:id AS uuid)')}", id=ids[0])
  return Duplicates(s, ids[0], ids[1], content_hash)


async def stage(session: AsyncSession, found: Duplicates, *items: dict[str, Any], review: str = REVIEW, actor: UUID | None = None) -> Job:
  given = list(items) or [found.pair()]
  return await stage_sie_duplicate_repair(session, found.s.company_id, actor or found.s.user_id, found.s.fiscal_period_id, review, given)


async def match(session: AsyncSession, found: Duplicates, entry_id: UUID) -> None:
  """A bank row matched to one of the verifikat."""
  await session.execute(
    text("INSERT INTO transactions (company_id, user_id, date, amount, description, journal_entry_id) VALUES (:c, :u, :day, 100, 'Synthetic match', :e)"),
    {"c": found.s.company_id, "u": found.s.user_id, "day": DAY, "e": entry_id},
  )
