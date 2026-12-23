"""A corrected or reversed verifikat as the engine leaves it, for the delete_last_voucher pg suites
(test_pg_delete_last_voucher_*.py): the storno, the correction, and the delete as the signed-in owner."""

from typing import Any
from uuid import UUID, uuid4

from api.bookkeeping import engine
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_lines, insert_posted_journal_entry, post, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def storno_of(session: AsyncSession, s: Seeded, original_id: UUID, voucher_number: int) -> UUID:
  """Storno of a posted entry: swapped lines, posted, the original reversed."""
  lines = await session.execute(
    text("SELECT account_number, credit_amount, debit_amount, currency FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"),
    {"id": original_id},
  )
  storno_id = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=voucher_number,
    description="Storno",
    source_type="storno",
    reverses_id=original_id,
    lines=[Line(*row) for row in lines],
  )
  await session.execute(
    text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id"),
    {"storno": storno_id, "id": original_id},
  )
  return storno_id


async def correction_of(session: AsyncSession, s: Seeded, original_id: UUID, voucher_number: int, lines: tuple[Line, ...]) -> UUID:
  """The corrected verifikat correct_entry posts: source_type 'correction', correction_of_id, its own lines."""
  correction_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
         entry_date, description, source_type, correction_of_id, status, bank_booking_context)
      VALUES (:id, :u, :c, :fp, :number, 'A', '2026-06-01', 'Correction', 'correction', :original, 'draft', '[]'::jsonb)
    """),
    {"id": correction_id, "u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id, "number": voucher_number, "original": original_id},
  )
  await insert_lines(session, correction_id, lines)
  await post(session, correction_id)
  return correction_id


async def delete_last(session: AsyncSession, s: Seeded, entry_id: UUID) -> dict[str, Any]:
  async with as_user(session, s.user_id, s.company_id):
    return await engine.delete_last_voucher(session, s.company_id, str(entry_id))


async def status_of(session: AsyncSession, entry_id: UUID) -> str | None:
  """The verifikat's status, None once it is deleted."""
  return await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id)


async def register_effects(session: AsyncSession, entry_id: UUID) -> dict[str, Any]:
  """register_effects of the one audit snapshot delete_last_voucher wrote for the entry."""
  rows = await session.execute(
    text("""
      SELECT old_state -> 'register_effects' FROM audit_log
       WHERE record_id = :id AND action = 'DELETE' AND table_name = 'journal_entries' AND old_state ? 'register_effects'
    """),
    {"id": entry_id},
  )
  return rows.scalar_one()
