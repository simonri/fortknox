"""reconcile_statements against Node (record_reports_statement_reconciliation.py): the whole report, Swedish notes and disagreements
included, over Accounted's report books in both ledgers."""

from typing import Any

import pytest
from api.reports.statement_reconciliation import reconcile_statements
from api.tests.fixtures.report_books import LedgerRow, report_books
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff
from api.tests.reports.conftest import Books
from api.tests.reports.ledger_rows import store_ledger
from sqlalchemy import text

CASES = load_parity("reports/statement_reconciliation.expected.json.gz").cases


def _tables(scenario: dict[str, Any]) -> dict[str, list[LedgerRow]]:
  """The books with the changes the oracle made to them."""
  tables = report_books(scenario["books"])
  period = next(p for p in tables["fiscal_periods"] if p["id"] == scenario["period"])
  if not scenario["closingLinked"]:
    period["closing_entry_id"] = None
  if scenario["extra"]:
    tables["journal_entries"].append(
      {
        **tables["journal_entries"][-1],
        "id": "je-extra",
        "fiscal_period_id": period["id"],
        "entry_date": f"{period['name']}-06-15",
        "description": "Tillägg",
        "voucher_number": 9001,
        "source_type": "manual",
      }
    )
  for n, (account, debit, credit) in enumerate(scenario["extra"]):
    line = {"id": f"jl-x{n}", "journal_entry_id": "je-extra", "account_number": account, "debit_amount": debit, "credit_amount": credit}
    tables["journal_entry_lines"].append({**tables["journal_entry_lines"][0], **line})
  return tables


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_tax_adjustments")
@pytest.mark.parametrize("case", CASES, ids=lambda case: "-".join(str(value) for value in case.args[0].values() if not isinstance(value, list)))
async def test_the_reconciliation_is_accounteds(books: Books, case: ParityCase) -> None:
  scenario = case.args[0]
  company = {"c": books.company_id}
  await books.session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {**company, "e": scenario["entityType"]})
  await books.settings(entity_type=scenario["entityType"])
  if not scenario["settings"]:
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), company)
  await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), company)
  ids = await store_ledger(books, _tables(scenario))
  made = await reconcile_statements(books.session, books.company_id, ids[scenario["period"]])
  assert made["fiscalYear"]["id"] == ids[scenario["period"]]
  made["fiscalYear"]["id"] = scenario["period"]
  assert parity_diff(made, case.result, signed_zero=False) == []
