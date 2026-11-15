"""Port of src/app/api/bookkeeping/journal-entries/__tests__/total-amount.pg.test.ts.

Accounted's `total_amount(journal_entries)` computed column (migration 20260811100000) is
`api.common.journal_total.journal_entry_total_amount`, a correlated subquery the verifikat list selects and sorts by.
It must return the debit-side sum (equal to the credit side on every balanced entry) and 0 for an entry with no lines.
"""

from decimal import Decimal

import pytest
from api.common.journal_total import journal_entry_total_amount
from api.models.bookkeeping import JournalEntry
from api.tests.fixtures.pg import Line, insert_draft_journal_entry, insert_posted_journal_entry, seed_company
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_returns_the_debit_side_sum_including_ore_amounts_and_multi_line_entries(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  single = await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=1,
    description="Single line pair",
    lines=(Line("1930", debit_amount="250.5"), Line("3001", credit_amount="250.5")),
  )
  # Multi-line: total = sum of the debit side (100 + 200), not the line count.
  multi = await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=2,
    description="Multi line",
    lines=(Line("1930", debit_amount=100), Line("5410", debit_amount=200), Line("2440", credit_amount=300)),
  )

  rows = (await session.execute(select(JournalEntry.id, journal_entry_total_amount(JournalEntry.id)).where(JournalEntry.id.in_([single, multi])))).all()
  by_id = {row[0]: row[1] for row in rows}
  assert by_id[single] == Decimal("250.5")
  assert by_id[multi] == Decimal(300)


async def test_returns_0_for_an_entry_without_lines_and_orders_a_query_correctly(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  mid = await insert_posted_journal_entry(
    session, seeded, voucher_number=1, description="Mid", lines=(Line("1930", debit_amount=200), Line("3001", credit_amount=200))
  )
  big = await insert_posted_journal_entry(
    session, seeded, voucher_number=2, description="Big", lines=(Line("1930", debit_amount=900), Line("3001", credit_amount=900))
  )
  # A draft with no lines yet must sort as 0, not error or drop out.
  empty = await insert_draft_journal_entry(session, seeded, voucher_number=0, description="Empty draft")

  total = journal_entry_total_amount(JournalEntry.id)
  rows = (
    await session.execute(
      select(JournalEntry.id, total).where(JournalEntry.company_id == seeded.company_id).order_by(total.desc(), JournalEntry.voucher_number.asc())
    )
  ).all()
  assert [row[0] for row in rows] == [big, mid, empty]
  assert rows[2][1] == Decimal(0)
