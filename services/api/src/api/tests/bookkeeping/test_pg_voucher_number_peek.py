"""Port of tests/pg/voucher-number-peek.pg.test.ts: the v1 commit dry run projects the voucher number with
peek_next_voucher_number.

Accounted once took it from next_voucher_number, which increments voucher_sequences.last_number, so every dry run
consumed a real number and the next commit left a gap in the löpnummer series (BFL 5 kap. 7 §, BFNAR 2013:2). Pinned
here against the real commit_journal_entry: the peek leaves last_number where it was, and the number it projects is the
one the commit then assigns.
"""

from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.engine import allocate_voucher_number, peek_next_voucher_number
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.tests.fixtures.pg import Seeded, insert_balanced_lines, insert_draft_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def owner(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def last_number(session: AsyncSession, owner: Seeded, series: str = "A") -> int | None:
  rows = await session.execute(
    text("SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = :s"),
    {"c": owner.company_id, "fp": owner.fiscal_period_id, "s": series},
  )
  return rows.scalar_one_or_none()


async def peek(session: AsyncSession, owner: Seeded, series: str = "A") -> int:
  return await peek_next_voucher_number(session, owner.company_id, owner.fiscal_period_id, series)


async def commit(session: AsyncSession, owner: Seeded, entry_id: UUID) -> int:
  return (await commit_journal_entry(session, owner.company_id, entry_id))["voucher_number"]


async def draft(session: AsyncSession, owner: Seeded) -> UUID:
  entry_id = await insert_draft_journal_entry(session, owner)
  await insert_balanced_lines(session, entry_id)
  return entry_id


class TestPeekNextVoucherNumber:
  async def test_projects_the_number_commit_journal_entry_assigns_without_advancing_the_series(self, session: AsyncSession, owner: Seeded) -> None:
    first = await draft(session, owner)
    second = await draft(session, owner)

    # No row yet: the series starts at 1, and peeking does not create the row.
    assert await peek(session, owner) == 1
    assert await last_number(session, owner) is None
    assert await commit(session, owner, first) == 1

    # Two dry runs in a row: the same projection, last_number untouched.
    assert await peek(session, owner) == 2
    assert await peek(session, owner) == 2
    assert await last_number(session, owner) == 1

    # The commit gets exactly the projected number: no gap.
    assert await commit(session, owner, second) == 2

  async def test_reads_only_its_own_series(self, session: AsyncSession, owner: Seeded) -> None:
    assert await commit(session, owner, await draft(session, owner)) == 1

    assert await peek(session, owner, "B") == 1
    assert await last_number(session, owner, "B") is None

  async def test_allocate_voucher_number_by_contrast_takes_the_number(self, session: AsyncSession, owner: Seeded) -> None:
    assert await allocate_voucher_number(session, owner.company_id, owner.fiscal_period_id, "A") == 1
    assert await last_number(session, owner) == 1
    assert await peek(session, owner) == 2
