"""Port of tests/sim/books.sim.test.ts: the books as a whole, what must hold between the reports whatever the company did.
These read the ledger, the bank rows and the two reskontra against each other, and all of them against the answer key."""

from typing import Any

import pytest
from api.reports import service as reports
from api.tests.sim.doors import Answer
from api.tests.sim.generate import SIM_COMPANY
from api.tests.sim.judge.readings import CLOSED_YEARS, COMPANY, KEY, STATE, assert_ore, call, trial_balance
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

EVENTS = COMPANY.plan.events


def closing(row: dict[str, Any] | None) -> float:
  return float(row["closing_debit"]) - float(row["closing_credit"]) if row else 0


def opening(row: dict[str, Any] | None) -> float:
  return float(row["opening_debit"]) - float(row["opening_credit"]) if row else 0


@pytest.mark.parametrize("year", list(STATE.fiscal_periods))
class TestBooksOfAYear:
  async def test_balance(self, year: int) -> None:
    balance = await trial_balance(year)
    assert balance["is_balanced"] is True
    assert_ore(balance["total_debit"], balance["total_credit"])

  async def test_have_no_voucher_number_gaps(self, year: int) -> None:
    assert (await call("gnubok_list_voucher_gaps", fiscal_period_id=STATE.fiscal_periods[year]))["gaps"] == []


@pytest.mark.parametrize("year", CLOSED_YEARS)
async def test_the_next_year_opens_every_balance_account_where_the_year_closed_it(year: int) -> None:
  closed, following = await trial_balance(year), await trial_balance(year + 1)
  opened = {row["account_number"]: row for row in following["rows"]}
  differences = [
    (row["account_number"], closing(row), opening(opened.get(row["account_number"])))
    for row in closed["rows"]
    if row["account_number"] < "3000" and abs(closing(row) - opening(opened.get(row["account_number"]))) > 0.004
  ]
  assert differences == []


async def test_the_bank_has_a_booked_row_behind_every_krona_on_1930() -> None:
  async with COMPANY.doors.session() as session:
    found = await session.execute(
      text("SELECT amount, journal_entry_id, date FROM transactions WHERE company_id = CAST(:c AS uuid)"), {"c": STATE.company_id}
    )
    rows = found.mappings().all()
  assert [dict(row) for row in rows if row["journal_entry_id"] is None] == []
  year = int(EVENTS[-1].date[:4])
  ledger = closing(next((row for row in (await trial_balance(year))["rows"] if row["account_number"] == "1930"), None))
  assert_ore(ledger, sum(row["amount"] for row in rows))
  assert_ore(ledger, KEY.years[year].cash)


def outstanding(ledger: Answer) -> Any:
  total = ledger.get("total_outstanding")
  return ledger["total"] if total is None else total


@pytest.mark.parametrize("year", CLOSED_YEARS)
class TestReskontra:
  async def test_agree_with_the_balance_sheet_at_the_end_of_the_year(self, year: int) -> None:
    as_of = f"{year}-12-31"
    assert_ore(outstanding(await call("gnubok_get_ar_ledger", as_of_date=as_of)), KEY.years[year].receivables)
    assert_ore(outstanding(await call("gnubok_get_supplier_ledger", as_of_date=as_of)), KEY.years[year].supplier_payables)

  async def test_reconcile_against_1510_and_2440_at_the_end_of_the_year(self, year: int) -> None:
    period_id = STATE.fiscal_periods[year]
    async with COMPANY.doors.session() as session:
      customers = await reports.generate_ar_reconciliation(session, STATE.company_id, period_id)
      suppliers = await reports.generate_supplier_reconciliation(session, STATE.company_id, period_id)
    assert_ore(customers["ar_ledger_total"], KEY.years[year].receivables)
    assert customers["is_reconciled"] is True
    assert_ore(suppliers["supplier_ledger_total"], KEY.years[year].supplier_payables)
    assert suppliers["is_reconciled"] is True


class TestBuild:
  @pytest.mark.skipif(STATE.until is not None, reason="the build was told to stop early")
  async def test_played_the_whole_company_and_closed_its_years(self) -> None:
    assert STATE.events == len(EVENTS)
    assert tuple(CLOSED_YEARS) == SIM_COMPANY.closed_years

  async def test_left_real_books_behind(self) -> None:
    """Proof of life: a build that booked next to nothing would pass everything above."""
    async with COMPANY.doors.session() as session:
      count = await session.scalar(text("SELECT count(*) FROM journal_entries WHERE company_id = CAST(:c AS uuid)"), {"c": STATE.company_id})
    assert count > len(EVENTS) / 2
