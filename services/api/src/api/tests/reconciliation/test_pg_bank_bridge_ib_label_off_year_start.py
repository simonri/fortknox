"""Port of tests/pg/bank-bridge-ib-label-off-year-start.pg.test.ts (2): a verifikat labelled opening_balance on an
ordinary day is ledger-only history in the bank bridge, not an ingående balans.

Before 20261006121003, "Märk som IB" in bank reconciliation re-tagged ordinary mid-year verifikat (bank fees, payments)
as source_type 'opening_balance'. The status counts an IB only on the floor (account_ib_floor: a fiscal year's first
day), so such a verifikat stays in the ledger movement. The candidate predicates dropped every verifikat with the label,
so it was in no list either: the bridge kept its amount as an unexplained difference while the bank and the ledger agreed
to the öre.
"""

from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation.bank_reconciliation import run_reconciliation
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import as_user, scalar
from api.tests.reconciliation.bank_books import Books, matches, open_books
from api.tests.reconciliation.rows import L, bank_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR = ("2026-01-01", "2026-12-31")
YEAR_DATES = (date(2026, 1, 1), date(2026, 12, 31))


@pytest_asyncio.fixture
async def b(session: AsyncSession) -> Books:
  return await open_books(session, years=(2025, 2026))


class TestAnOpeningBalanceLabelOffAFiscalYearStart:
  async def test_is_ledger_only_history_in_the_bridge_the_real_ib_stays_out_of_every_list(self, b: Books) -> None:
    # The real IB, on the year's first day.
    ib = await b.verifikat("2026-01-01", bank_lines(1000, other="2099"), source_type="opening_balance")
    # A bank fee once marked as IB, and an ordinary one: both before the bank's history starts, neither linked to a bank
    # row.
    labelled = await b.verifikat("2026-02-10", bank_lines(-300, other="6570"), source_type="opening_balance")
    ordinary = await b.verifikat("2026-03-05", bank_lines(-100, other="6570"))
    # The bank's history starts in July, its one row booked.
    await b.bank_row("2026-07-01", 500, entry=await b.on_bank("2026-07-01", 500))
    # The bank reports what the ledger says: 1000 - 300 - 100 + 500.
    reported_at = datetime(2026, 8, 1, 10, tzinfo=timezone(timedelta(hours=2)))
    await b.session.execute(text("UPDATE cash_accounts SET balance = 1100, balance_updated_at = :at WHERE id = :id"), {"at": reported_at, "id": b.cash})

    matches(
      await b.status(*YEAR),
      gl_1930_balance=1100,
      gl_1930_opening_balance=1000,
      history_start="2026-07-01",
      before_history_count=2,
      before_history_total=-400,
      difference=0,
      unexplained_difference=0,
      ledger_balance_before_start=600,
      saldo_at_start=600,
      opening_difference=0,
    )

    # The two candidate reads agree: the labelled fee is a verifikat with no bank row, the real IB is no candidate.
    async with as_user(b.session, b.reader):
      matching = await get_account_gl_lines_for_matching(b.session, b.company_id, "1930", *YEAR)
      unlinked = await get_unlinked_gl_lines(b.session, b.company_id, "1930", *YEAR_DATES)
    for ids in ({str(r["journal_entry_id"]) for r in matching}, {str(r.journal_entry_id) for r in unlinked}):
      assert {str(labelled), str(ordinary)} <= ids
      assert str(ib) not in ids

  async def test_inside_the_bank_history_named_by_the_bridge_offered_to_no_link(self, b: Books) -> None:
    await b.verifikat("2026-01-01", bank_lines(1000, other="2099"), source_type="opening_balance")
    await b.bank_row("2026-07-01", 500, entry=await b.on_bank("2026-07-01", 500))
    # A payment once marked as IB, and its bank row: same day, same amount.
    labelled = await b.verifikat("2026-08-10", [L("1930", debit_amount=200), L("3001", credit_amount=200)], source_type="opening_balance")
    row = await b.bank_row("2026-08-10", 200)
    await b.session.execute(text("UPDATE transactions SET is_business = true WHERE company_id = :c"), {"c": b.company_id})

    # The matcher must not pair them: every link to the label is refused at the write, so a pair is an error on every run.
    async with as_user(b.session, b.reader):
      run = await run_reconciliation(b.session, b.company_id, b.reader, date_from=YEAR[0], date_to=YEAR[1], account_number="1930", cash_account_id=str(b.cash))
    assert run.errors == 0
    assert str(labelled) not in {str(m.gl_line["journal_entry_id"]) for m in run.matches}
    assert await scalar(b.session, "SELECT journal_entry_id FROM transactions WHERE id = :id", id=row) is None

    matches(await b.status(*YEAR), difference=0, unmatched_transaction_count=1, unmatched_gl_line_count=1, unexplained_difference=0)

    listed = await b.items(window_from=YEAR[0], window_to=YEAR[1])
    [item] = [i for i in listed["items"] if str(i["item_id"]) == str(labelled)]
    matches(item, bucket="unmatched_ledger", actions=["review"])
