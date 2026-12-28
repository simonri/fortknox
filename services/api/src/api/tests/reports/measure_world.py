"""The measure tests' company (src/lib/measures/__tests__/fixtures.ts on fake-ledger.ts), as rows. The recorded parity fixture
(record_reports_measures.py) holds each scenario's rows and what Accounted answers on them; `insert_world` writes the rows to the
database under the fixture's own ids, in the test's own company."""

from typing import Any

from api.tests.parity.conftest import load_parity
from api.tests.reports.conftest import Books
from sqlalchemy import text

SCENARIOS: dict[str, dict[str, Any]] = {case.args[0]: case.result for case in load_parity("reports/measures.expected.json.gz").cases}
CO = SCENARIOS["base"]["data"]["companyId"]
FP = SCENARIOS["base"]["data"]["fiscalPeriods"][0]["id"]
# The day the oracle answered on, a clock that reads "now" as Accounted's fixed one did.
TODAY = "2026-10-16"
NOW = f"{TODAY}T10:00:00+00:00"


async def insert_world(books: Books, scenario: str = "base") -> None:
  data = SCENARIOS[scenario]["data"]
  for table in ("chart_of_accounts", "cash_accounts", "fiscal_periods"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": books.company_id})
  for period in data["fiscalPeriods"]:
    await books.insert("fiscal_periods", **period)
  for a in data["chart"]:
    await books.insert_chart(a["account_number"], a["account_name"])
  for entry in data["entries"]:
    lines = [(line["account_number"], line.get("debit", 0), line.get("credit", 0)) for line in entry["lines"]]
    await books.verifikat(entry["entry_date"], *lines, **{key: value for key, value in entry.items() if key not in ("lines", "entry_date")})
  for party, table, rows in (("customer", "customers", data["invoices"]), ("supplier", "suppliers", data["supplierInvoices"])):
    kind = {f"{party}_type": "swedish_business"}
    for row in {r[party]["id"]: r[party] for r in rows}.values():
      await books.insert(table, **row, **kind)
  for invoice in data["invoices"]:
    row = {key: value for key, value in invoice.items() if key != "customer"}
    await books.insert("invoices", **row, subtotal=row["total"], vat_amount=0, vat_treatment="standard_25", vat_rate=25)
  for invoice in data["supplierInvoices"]:
    row = {key: value for key, value in invoice.items() if key != "supplier"}
    amounts = {"subtotal": row["total"], "vat_amount": 0, "vat_treatment": "standard_25", "paid_amount": row["total"] - row["remaining_amount"]}
    await books.insert("supplier_invoices", **row, **amounts, received_date=row["invoice_date"])
  for account in data["cashAccounts"]:
    await books.insert("cash_accounts", **account, name=account["ledger_account"], currency="SEK", source="manual")
  if "kpiOverrides" in data:
    await books.insert("extension_data", extension_id="core/kpi", key="preferences", value={"accountOverrides": data["kpiOverrides"]})
  await books.session.flush()
