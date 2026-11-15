"""Ports of src/lib/core/bookkeeping/__tests__/correct-correction.pg.test.ts and recordate-entry.pg.test.ts.

Both drove the SQL directly to prove the database guarantees the storno/rättelse services rely on:

- correct-correction: a posted entry of source_type 'correction' can itself be reversed and corrected (CHECK, FK and
  immutability trigger accept the two-level chain, BFL 5 kap. 5 §).
- recordate-entry: a correction posts into a different open period than its original (voucher number from that
  period's sequence) while the storno and original stay put, and enforce_period_lock refuses a write into a locked
  target period.

needs_stub: the chain cases post through `commit_journal_entry`, an RPC that is the bookkeeping engine's commit_entry
(python_service, PLAN 4.3), so they call api.bookkeeping.service.commit_journal_entry with every expected value kept.
The period-lock case needs only the trigger and runs.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.service import commit_journal_entry
from api.tests.fixtures.pg import Seeded, commit_checks, insert_fiscal_period, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMMIT_STUB = pytest.mark.needs_stub("api.bookkeeping.service.commit_journal_entry")


async def _insert_draft(
  session: AsyncSession,
  seeded: Seeded,
  *,
  source_type: str,
  entry_date: date = date(2026, 6, 15),
  fiscal_period_id: UUID | None = None,
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
) -> UUID:
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type,
         status, reverses_id, correction_of_id)
      VALUES (:id, :u, :c, :fp, 0, 'A', :d, :description, :source_type, 'draft', :reverses_id, :correction_of_id)
    """),
    {
      "id": entry_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "fp": fiscal_period_id or seeded.fiscal_period_id,
      "d": entry_date,
      "description": f"Entry {source_type}",
      "source_type": source_type,
      "reverses_id": reverses_id,
      "correction_of_id": correction_of_id,
    },
  )
  return entry_id


async def _insert_lines(session: AsyncSession, entry_id: UUID, debit_account: str, credit_account: str, amount: str | int) -> None:
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
      VALUES (:je, :d, :amount, 0), (:je, :c, 0, :amount)
    """),
    {"je": entry_id, "d": debit_account, "c": credit_account, "amount": Decimal(amount)},
  )


async def _commit(session: AsyncSession, company_id: UUID, entry_id: UUID) -> int:
  result = await commit_journal_entry(session, company_id, entry_id)
  await commit_checks(session)
  return int(result["voucher_number"])


async def _mark_reversed(session: AsyncSession, entry_id: UUID, reversed_by_id: UUID) -> None:
  await session.execute(
    text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :by WHERE id = :id AND status = 'posted'"),
    {"id": entry_id, "by": reversed_by_id},
  )


async def _state(session: AsyncSession, company_id: UUID) -> dict[UUID, dict[str, Any]]:
  rows = (
    await session.execute(
      text("""
        SELECT id, status, source_type, fiscal_period_id, entry_date::text AS entry_date, reverses_id, correction_of_id, reversed_by_id
          FROM journal_entries WHERE company_id = :c ORDER BY voucher_number
      """),
      {"c": company_id},
    )
  ).mappings()
  return {row["id"]: dict(row) for row in rows}


@COMMIT_STUB
async def test_accepts_a_correction_whose_original_is_itself_a_correction(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  c = seeded.company_id

  # Step 1: original posted.
  original = await _insert_draft(session, seeded, source_type="manual")
  await _insert_lines(session, original, "5410", "1930", 1000)
  await _commit(session, c, original)

  # Step 2: first storno + first correction.
  storno1 = await _insert_draft(session, seeded, source_type="storno", reverses_id=original)
  await _insert_lines(session, storno1, "1930", "5410", 1000)
  await _commit(session, c, storno1)
  await _mark_reversed(session, original, storno1)

  correction1 = await _insert_draft(session, seeded, source_type="correction", correction_of_id=original)
  await _insert_lines(session, correction1, "5420", "1930", 1200)
  await _commit(session, c, correction1)

  mid = await _state(session, c)
  assert mid[original]["status"] == "reversed"
  assert mid[correction1]["status"] == "posted"
  assert mid[correction1]["source_type"] == "correction"

  # Step 3: storno + correction OF the first correction.
  storno2 = await _insert_draft(session, seeded, source_type="storno", reverses_id=correction1)
  await _insert_lines(session, storno2, "1930", "5420", 1200)
  await _commit(session, c, storno2)
  await _mark_reversed(session, correction1, storno2)

  correction2 = await _insert_draft(session, seeded, source_type="correction", correction_of_id=correction1)
  await _insert_lines(session, correction2, "5430", "1930", 1500)
  assert await _commit(session, c, correction2) > 0

  state = await _state(session, c)
  assert len(state) == 5
  assert (state[original]["status"], state[original]["source_type"], state[original]["reversed_by_id"]) == ("reversed", "manual", storno1)
  assert (state[storno1]["status"], state[storno1]["source_type"], state[storno1]["reverses_id"]) == ("posted", "storno", original)
  assert (state[correction1]["status"], state[correction1]["source_type"], state[correction1]["correction_of_id"], state[correction1]["reversed_by_id"]) == (
    "reversed",
    "correction",
    original,
    storno2,
  )
  assert (state[storno2]["status"], state[storno2]["source_type"], state[storno2]["reverses_id"]) == ("posted", "storno", correction1)
  assert (state[correction2]["status"], state[correction2]["source_type"], state[correction2]["correction_of_id"]) == ("posted", "correction", correction1)


async def _period_2025(session: AsyncSession, seeded: Seeded) -> UUID:
  return await insert_fiscal_period(session, seeded.user_id, seeded.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))


@COMMIT_STUB
async def test_books_the_corrected_entry_in_the_target_year_while_storno_and_original_stay(session: AsyncSession) -> None:
  seeded = await seed_company(session)  # 2026, open
  c = seeded.company_id
  fp2026 = seeded.fiscal_period_id
  fp2025 = await _period_2025(session, seeded)

  # Original booked on the wrong year (2026-07-03, should be 2025-07-03).
  original = await _insert_draft(session, seeded, source_type="manual", entry_date=date(2026, 7, 3), fiscal_period_id=fp2026)
  await _insert_lines(session, original, "6230", "1930", "1008.75")
  await _commit(session, c, original)

  # Storno in the original period.
  storno = await _insert_draft(session, seeded, source_type="storno", entry_date=date(2026, 7, 3), fiscal_period_id=fp2026, reverses_id=original)
  await _insert_lines(session, storno, "1930", "6230", "1008.75")
  await _commit(session, c, storno)
  await _mark_reversed(session, original, storno)

  # Corrected re-booking in the target year with the right date.
  corrected = await _insert_draft(session, seeded, source_type="correction", entry_date=date(2025, 7, 3), fiscal_period_id=fp2025, correction_of_id=original)
  await _insert_lines(session, corrected, "6230", "1930", "1008.75")
  assert await _commit(session, c, corrected) > 0

  state = await _state(session, c)
  assert (state[original]["status"], state[original]["fiscal_period_id"], state[original]["reversed_by_id"]) == ("reversed", fp2026, storno)
  assert (state[storno]["status"], state[storno]["fiscal_period_id"], state[storno]["reverses_id"]) == ("posted", fp2026, original)
  assert (state[corrected]["status"], state[corrected]["fiscal_period_id"], state[corrected]["entry_date"], state[corrected]["correction_of_id"]) == (
    "posted",
    fp2025,
    "2025-07-03",
    original,
  )


async def test_enforce_period_lock_rejects_re_booking_into_a_locked_target_period(session: AsyncSession) -> None:
  seeded = await seed_company(session)  # 2026, open
  fp2025 = await _period_2025(session, seeded)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": fp2025})

  # The trigger fires on INSERT, so even staging the corrected draft fails.
  async with refused(session, match="locked/closed fiscal period"):
    await _insert_draft(session, seeded, source_type="correction", entry_date=date(2025, 7, 3), fiscal_period_id=fp2025)
