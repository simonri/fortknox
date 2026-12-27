"""The seeded books are the fixture's: the needs_stub report tests that build on them start from the right ledger."""

from collections import defaultdict
from decimal import Decimal

import pytest
from api.tests.closing.pg_books import seed_report_books
from api.tests.fixtures.report_books import BooksForm, report_books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("form", ["aktiebolag", "enskild_firma", "ekonomisk_forening"])
async def test_the_ledger_holds_the_books_of_the_fixture(session: AsyncSession, form: BooksForm) -> None:
  books = report_books(form)
  company = await seed_report_books(session, books)

  expected: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
  period_of = {entry["id"]: entry["fiscal_period_id"] for entry in books["journal_entries"]}
  for line in books["journal_entry_lines"]:
    expected[period_of[line["journal_entry_id"]], line["account_number"]] += line["debit_amount"] - line["credit_amount"]
  rows = await session.execute(
    text("""
      SELECT je.fiscal_period_id, jel.account_number, sum(jel.debit_amount - jel.credit_amount)
      FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.journal_entry_id
      WHERE je.company_id = :c GROUP BY 1, 2
    """),
    {"c": company.company_id},
  )
  names = {uuid: name for name, uuid in company.ids.items()}
  assert {(names[period], account): net for period, account, net in rows} == dict(expected)

  periods = await session.execute(
    text(
      "SELECT id, previous_period_id, opening_balance_entry_id, closing_entry_id, is_closed FROM fiscal_periods WHERE company_id = :c ORDER BY period_start"
    ),
    {"c": company.company_id},
  )
  assert [(names[p.id], names.get(p.previous_period_id), names[p.opening_balance_entry_id], names[p.closing_entry_id], p.is_closed) for p in periods] == [
    (p["id"], p["previous_period_id"], p["opening_balance_entry_id"], p["closing_entry_id"], p["is_closed"]) for p in books["fiscal_periods"]
  ]
  reversed_entries = await session.execute(text("SELECT id FROM journal_entries WHERE company_id = :c AND status = 'reversed'"), {"c": company.company_id})
  assert {names[id_] for (id_,) in reversed_entries} == {entry["id"] for entry in books["journal_entries"] if entry["status"] == "reversed"}
