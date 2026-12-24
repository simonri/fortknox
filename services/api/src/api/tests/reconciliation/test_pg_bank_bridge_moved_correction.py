"""Port of tests/pg/bank-bridge-moved-correction.pg.test.ts (2): a rättelse booked in a later open period is no bank work
there.

A verifikat whose year is locked is corrected with a storno and a corrected verifikat dated in the first open period. The
original stays posted with its bank row in its own year; the pair carries the bank leg in the open year and cancels there.
The candidate predicates left the storno out and kept the corrected verifikat, so its bank leg was a ledger-only
verifikat with nothing to match and an unexplained difference in the bridge
(20261124150000_bank_candidates_skip_moved_correction).
"""

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import as_user, commit_checks
from api.tests.reconciliation.bank_books import Books, matches, open_books
from api.tests.reconciliation.rows import L, bank_lines, entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def b(session: AsyncSession) -> Books:
  return await open_books(session, years=(2025, 2026))


async def post(
  b: Books, on: str, lines: Sequence[L], *, source_type: str = "manual", reverses_id: UUID | None = None, correction_of_id: UUID | None = None
) -> UUID:
  """A verifikat posted through commit_journal_entry, as the storno service posts its two."""
  entry_id = await entry(
    b.session,
    b.s,
    0,
    lines,
    on=date.fromisoformat(on),
    source_type=source_type,
    status="draft",
    reverses_id=reverses_id,
    correction_of_id=correction_of_id,
    fiscal_period_id=b.periods[on[:4]],
    description="Bankavgift",
  )
  await commit_journal_entry(b.session, b.company_id, entry_id)
  await commit_checks(b.session)
  return entry_id


async def locked_original(b: Books, amount: int) -> UUID:
  """A bank fee in 2025 with its bank row, then 2025 locked."""
  original = await post(b, "2025-11-15", bank_lines(-amount, other="6570"))
  await b.bank_row("2025-11-15", -amount, entry=original)
  await b.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": b.periods["2025"]})
  return original


async def candidates(b: Books) -> tuple[set[str], set[str]]:
  """The verifikat get_unlinked_gl_lines and get_account_gl_lines_for_matching offer in 2026."""
  async with as_user(b.session, b.reader):
    unlinked = await get_unlinked_gl_lines(b.session, b.company_id, "1930", date(2026, 1, 1), date(2026, 12, 31))
    matching = await get_account_gl_lines_for_matching(b.session, b.company_id, "1930", "2026-01-01", "2026-12-31")
  return {str(r.journal_entry_id) for r in unlinked}, {str(r["journal_entry_id"]) for r in matching}


class TestARattelseBookedInALaterOpenPeriodInTheBankBridge:
  async def test_leaves_the_open_year_storno_and_corrected_verifikat_out_of_the_bank_work_when_they_cancel_on_the_account(self, b: Books) -> None:
    original = await locked_original(b, 300)
    # The fee belonged on 6110: storno and corrected verifikat, same day in 2026.
    storno = await post(b, "2026-11-24", bank_lines(300, other="6570"), source_type="storno", reverses_id=original)
    corrected = await post(b, "2026-11-24", bank_lines(-300, other="6110"), source_type="correction", correction_of_id=original)
    for ids in await candidates(b):
      assert ids.isdisjoint({str(storno), str(corrected)})

    # The bank reports what the ledger says: -300 since the 2025 fee.
    reported_at = datetime(2026, 12, 1, 10, tzinfo=timezone(timedelta(hours=1)))
    await b.session.execute(text("UPDATE cash_accounts SET balance = -300, balance_updated_at = :at WHERE id = :id"), {"at": reported_at, "id": b.cash})
    matches(await b.status("2026-01-01", "2026-12-31"), unmatched_gl_line_count=0, unexplained_difference=0)

  async def test_keeps_a_corrected_verifikat_that_moves_money_on_the_account_a_candidate(self, b: Books) -> None:
    original = await locked_original(b, 100)
    await post(b, "2026-11-24", bank_lines(100, other="6570"), source_type="storno", reverses_id=original)
    # The rättelse takes 150 off the bank account: 50 of it is new money out.
    lines = [L("6570", debit_amount=100), L("2893", debit_amount=50), L("1930", credit_amount=150)]
    corrected = await post(b, "2026-11-24", lines, source_type="correction", correction_of_id=original)
    for ids in await candidates(b):
      assert str(corrected) in ids
