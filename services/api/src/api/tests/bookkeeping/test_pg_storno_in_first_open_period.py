"""Port of src/lib/core/bookkeeping/__tests__/storno-in-first-open-period.pg.test.ts (3 cases, 4 runs).

A verifikat in a locked or closed year, or dated on or before the company lock date, is corrected by a storno and a
corrected verifikat dated in the first open, unlocked period (correct_entry with in_first_open_period_when_locked,
api.bookkeeping.storno_target). The service itself runs in test_correct_entry_locked_year.py; as in Accounted, this
drives the rows it writes and proves what the database guarantees:

1. the storno and the corrected verifikat post in the open year, linked to the locked original by reverses_id and
   correction_of_id and numbered in the open year's series, while the original stays as it was booked;
2. the triggers still refuse every write into the locked stretch: the original's own status flip (which the moved path
   never asks for), a storno in the locked year, a storno dated in the locked year but booked in the open one, and one
   dated on or before the lock date.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_fiscal_period, insert_lines, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_draft(
  session: AsyncSession,
  s: Seeded,
  *,
  fiscal_period_id: UUID,
  entry_date: date,
  source_type: str,
  description: str | None = None,
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
) -> UUID:
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                   source_type, status, reverses_id, correction_of_id)
      VALUES (:id, :u, :c, :fp, 0, 'A', :entry_date, :description, :source_type, 'draft', :reverses_id, :correction_of_id)
    """),
    {
      "id": entry_id,
      "u": s.user_id,
      "c": s.company_id,
      "fp": fiscal_period_id,
      "entry_date": entry_date,
      "description": description or f"Entry {source_type}",
      "source_type": source_type,
      "reverses_id": reverses_id,
      "correction_of_id": correction_of_id,
    },
  )
  return entry_id


async def commit(session: AsyncSession, s: Seeded, entry_id: UUID, debit_account: str, credit_account: str, amount: int) -> int:
  """The draft's two lines, then commit_journal_entry; returns the number it drew."""
  await insert_lines(session, entry_id, (Line(debit_account, debit_amount=amount), Line(credit_account, credit_amount=amount)))
  number = (await commit_journal_entry(session, s.company_id, entry_id))["voucher_number"]
  await commit_checks(session)
  return number


async def entry(session: AsyncSession, entry_id: UUID) -> dict[str, Any]:
  row = await session.execute(
    text("""
      SELECT status, fiscal_period_id, entry_date, voucher_number, reverses_id, reversed_by_id, correction_of_id
      FROM journal_entries WHERE id = :id
    """),
    {"id": entry_id},
  )
  return dict(row.mappings().one())


@dataclass(frozen=True, slots=True)
class LockedOriginal:
  seeded: Seeded
  fp_2025: UUID
  original_id: UUID
  voucher: int

  @property
  def fp_2026(self) -> UUID:
    return self.seeded.fiscal_period_id


async def locked_original(session: AsyncSession, lock: Literal["locked", "closed"]) -> LockedOriginal:
  """A posted verifikat in 2025 (6110 / 1930), then 2025 locked or closed; 2026 open."""
  s = await seed_company(session)
  fp_2025 = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  original_id = await insert_draft(session, s, fiscal_period_id=fp_2025, entry_date=date(2025, 11, 15), source_type="manual", description="Kontorsmaterial")
  voucher = await commit(session, s, original_id, "6110", "1930", 1250)
  closed = "is_closed = true, closed_at = now(), " if lock == "closed" else ""
  await session.execute(text(f"UPDATE fiscal_periods SET {closed}locked_at = now() WHERE id = :id"), {"id": fp_2025})
  return LockedOriginal(s, fp_2025, original_id, voucher)


class TestStornoOfALockedVerifikatInTheFirstOpenPeriod:
  @pytest.mark.parametrize("lock", ["locked", "closed"])
  async def test_posts_the_storno_and_the_corrected_verifikat_in_the_open_year_and_leaves_the_original_as_booked(
    self, session: AsyncSession, lock: Literal["locked", "closed"]
  ) -> None:
    o = await locked_original(session, lock)
    s, day = o.seeded, date(2026, 11, 24)

    storno_id = await insert_draft(
      session,
      s,
      fiscal_period_id=o.fp_2026,
      entry_date=day,
      source_type="storno",
      description=f"Storno av verifikat A{o.voucher} (2025-11-15): Kontorsmaterial",
      reverses_id=o.original_id,
    )
    storno_voucher = await commit(session, s, storno_id, "1930", "6110", 1250)  # the original's sides swapped
    corrected_id = await insert_draft(
      session,
      s,
      fiscal_period_id=o.fp_2026,
      entry_date=day,
      source_type="correction",
      description=f"Rättelse av verifikat A{o.voucher} (2025-11-15): Kontorsmaterial",
      correction_of_id=o.original_id,
    )
    corrected_voucher = await commit(session, s, corrected_id, "5460", "1930", 1250)

    # Numbered in 2026's own series, one after the other.
    assert storno_voucher > 0
    assert corrected_voucher == storno_voucher + 1
    new_year = {"status": "posted", "fiscal_period_id": o.fp_2026, "entry_date": day}
    assert (await entry(session, storno_id)).items() >= {**new_year, "reverses_id": o.original_id}.items()
    assert (await entry(session, corrected_id)).items() >= {**new_year, "correction_of_id": o.original_id}.items()
    # The original stands in its year exactly as it was booked.
    assert (await entry(session, o.original_id)).items() >= {
      "status": "posted",
      "fiscal_period_id": o.fp_2025,
      "entry_date": date(2025, 11, 15),
      "voucher_number": o.voucher,
      "reversed_by_id": None,
    }.items()

    # 2025 still holds the original alone; 2026 holds the difference.
    balances = await session.execute(
      text("""
        SELECT e.fiscal_period_id, l.account_number, sum(l.debit_amount - l.credit_amount)
        FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
        WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') GROUP BY 1, 2
      """),
      {"c": s.company_id},
    )
    assert {(period, account): net for period, account, net in balances} == {
      (o.fp_2025, "6110"): Decimal(1250),
      (o.fp_2025, "1930"): Decimal(-1250),
      (o.fp_2026, "6110"): Decimal(-1250),
      (o.fp_2026, "5460"): Decimal(1250),
      (o.fp_2026, "1930"): Decimal(0),
    }

  async def test_still_refuses_every_write_into_the_locked_year(self, session: AsyncSession) -> None:
    o = await locked_original(session, "locked")
    s = o.seeded
    # A storno booked in the open year first, so the flip below is the one the open-year path makes.
    storno_id = await insert_draft(session, s, fiscal_period_id=o.fp_2026, entry_date=date(2026, 11, 24), source_type="storno", reverses_id=o.original_id)
    await commit(session, s, storno_id, "1930", "6110", 1250)

    # The original's own status flip, which the moved path never makes.
    async with refused(session, "locked/closed fiscal period"):
      await session.execute(
        text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :id"), {"storno": storno_id, "id": o.original_id}
      )
    # A storno booked in the locked year: refused on insert.
    async with refused(session, "locked/closed fiscal period"):
      await insert_draft(session, s, fiscal_period_id=o.fp_2025, entry_date=date(2025, 11, 15), source_type="storno", reverses_id=o.original_id)
    # Numbered in the open year but dated in the locked one: refused, so a moved storno can only carry a date of the
    # year it is booked in.
    async with refused(session, "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"):
      await insert_draft(session, s, fiscal_period_id=o.fp_2026, entry_date=date(2025, 11, 15), source_type="storno", reverses_id=o.original_id)

    assert (await entry(session, o.original_id)).items() >= {"status": "posted", "reversed_by_id": None}.items()

  async def test_refuses_a_storno_dated_on_or_before_the_company_lock_date_and_takes_one_dated_after_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    fp_2026 = s.fiscal_period_id
    original_id = await insert_draft(session, s, fiscal_period_id=fp_2026, entry_date=date(2026, 3, 15), source_type="manual")
    await commit(session, s, original_id, "6110", "1930", 400)
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-06-30')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = '2026-06-30'
      """),
      {"u": s.user_id, "c": s.company_id},
    )

    async with refused(session, "Bokföringen är låst"):
      await insert_draft(session, s, fiscal_period_id=fp_2026, entry_date=date(2026, 3, 15), source_type="storno", reverses_id=original_id)

    storno_id = await insert_draft(session, s, fiscal_period_id=fp_2026, entry_date=date(2026, 7, 1), source_type="storno", reverses_id=original_id)
    await commit(session, s, storno_id, "1930", "6110", 400)
    assert (await entry(session, storno_id)).items() >= {"status": "posted", "entry_date": date(2026, 7, 1), "reverses_id": original_id}.items()
    assert (await entry(session, original_id)).items() >= {"status": "posted", "reversed_by_id": None}.items()
