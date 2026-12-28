"""Port of src/lib/measures/__tests__/parity.test.ts, and the measures against Accounted's own answers.

Every measure equals the report it declares (`equals`), on one company that both the measure and the report read from the
database. The report side calls the generator the page and the v1/MCP report doors call. The recorded half compares whole
answers and explanations with what getMeasure and explainMeasure answered on the same rows (record_reports_measures.py)."""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
import structlog
import time_machine
from api.bookkeeping.fiscal_year_service import OperationContext
from api.reports.ar_ledger import generate_ar_ledger
from api.reports.balance_sheet import generate_balance_sheet
from api.reports.data_status import build_report_data_status
from api.reports.income_statement import generate_income_statement
from api.reports.kpi import calculate_cash_position
from api.reports.kpi_report import generate_kpi_report
from api.reports.measures.registry import explain_measure, get_measure, list_measures
from api.reports.supplier_ledger import generate_supplier_ledger
from api.reports.trial_balance import generate_trial_balance
from api.reports.vat_declaration import calculate_vat_declaration
from api.tests.parity.conftest import load_parity, parity_diff
from api.tests.reconciliation.rows import failing_statements
from api.tests.reports.conftest import Books
from api.tests.reports.measure_world import CO, FP, NOW, SCENARIOS, TODAY, insert_world


@pytest.fixture(autouse=True)
def on_the_recorded_day() -> Iterator[None]:
  with time_machine.travel(NOW, tick=False):
    yield


async def measure(books: Books, id_: str, **params: Any) -> dict[str, Any]:
  outcome = await get_measure(books.session, books.company_id, id_, params)
  assert outcome.ok, f"{id_} refused: {outcome.code} {outcome.message_sv}"
  return outcome.data


def in_company(books: Books, value: Any) -> Any:
  """The recorded answer with the test's own company in the explain handle's path."""
  if isinstance(value, dict):
    return {key: in_company(books, v) for key, v in value.items()}
  return value.replace(CO, str(books.company_id)) if isinstance(value, str) else value


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_the_measures_answer_what_accounted_answers(books: Books, scenario: str) -> None:
  await insert_world(books, scenario)
  assert SCENARIOS[scenario]["answers"]
  for asked in SCENARIOS[scenario]["answers"]:
    name, params = asked["measure"], asked["params"]
    value = await get_measure(books.session, books.company_id, name, params)
    explanation = await explain_measure(books.session, books.company_id, name, params, **asked["page"])
    for outcome, expected in ((value, asked["value"]), (explanation, asked["explanation"])):
      actual: dict[str, Any] = {"ok": outcome.ok}
      if outcome.ok:
        actual["data"] = {key: v for key, v in outcome.data.items() if key != "data_status"}
      else:
        actual |= {"code": outcome.code, "messageSv": outcome.message_sv, "details": outcome.details}
      assert parity_diff(actual, in_company(books, expected), f"{name} {params}", signed_zero=False) == []


def test_the_list_is_accounteds() -> None:
  expected = load_parity("reports/measure_list.expected.json.gz").cases[0].result
  assert parity_diff(list_measures(), expected, "list") == []


def balance_row(report: dict[str, Any], account: str) -> Decimal:
  sections = [*report["asset_sections"], *report["equity_liability_sections"]]
  return next((row["amount"] for section in sections for row in section["rows"] if row["account_number"] == account), Decimal(0))


async def kpi(books: Books) -> dict[str, Any]:
  report = await generate_kpi_report(OperationContext(books.session, books.company_id, books.user_id, structlog.get_logger("measures-parity")), FP)
  assert report.ok
  return report.data


@pytest.mark.asyncio
class TestBalanceMeasuresEqualTheBalanceSheet:
  @pytest.mark.parametrize("as_of", ["2026-03-31", "2026-06-30", "2026-12-31"])
  @pytest.mark.parametrize(("id_", "accounts"), [("accounts_receivable", ["1510"]), ("accounts_payable", ["2440"]), ("bank_balance", ["1930", "1940"])])
  async def test_the_measure_is_the_accounts_rows(self, books: Books, id_: str, accounts: list[str], as_of: str) -> None:
    await insert_world(books)
    value = await measure(books, id_, as_of_date=as_of)
    report = await generate_balance_sheet(books.session, books.company_id, FP, to_date=as_of)
    assert value["value"] == sum(balance_row(report, account) for account in accounts)

  async def test_answers_the_hand_checked_figures(self, books: Books) -> None:
    await insert_world(books)
    # 1510: IB 12 000 + faktura 12 500 - inbetalning 12 000.
    assert (await measure(books, "accounts_receivable", as_of_date="2026-06-30"))["value"] == 12500
    # 2440: IB 8 000 + hyra 10 000 - betalning 8 000.
    assert (await measure(books, "accounts_payable", as_of_date="2026-06-30"))["value"] == 10000
    # 1930 55 350 + 1940 6 250; the till (1910) and the Stripe row (1686) are not bank accounts.
    assert (await measure(books, "bank_balance", as_of_date="2026-06-30"))["value"] == 61600


@pytest.mark.asyncio
class TestLiquidFundsEqualsTheKpiCashPosition:
  async def test_equals_the_kpi_report_for_the_whole_fiscal_year(self, books: Books) -> None:
    await insert_world(books)
    value = await measure(books, "liquid_funds", as_of_date="2026-12-31")
    assert value["value"] == (await kpi(books))["cashPosition"]
    # 1930 55 350 + 1940 6 250 + 1910 1 000.
    assert value["value"] == 62600

  async def test_equals_the_mcp_kpi_path_and_the_kassa_och_bank_group(self, books: Books) -> None:
    await insert_world(books)
    value = await measure(books, "liquid_funds", as_of_date="2026-03-31")
    balance = await generate_trial_balance(books.session, books.company_id, FP, closing_entry="include", to_date="2026-03-31")
    assert value["value"] == calculate_cash_position(balance["rows"])
    report = await generate_balance_sheet(books.session, books.company_id, FP, to_date="2026-03-31")
    assert value["value"] == next(s["subtotal"] for s in report["asset_sections"] if s["title"] == "Kassa och bank")

  async def test_follows_the_companys_kpi_account_override_and_says_so(self, books: Books) -> None:
    await insert_world(books)
    await books.insert("extension_data", extension_id="core/kpi", key="preferences", value={"accountOverrides": {"cashPosition": ["1930"]}})
    value = await measure(books, "liquid_funds", as_of_date="2026-12-31")
    assert value["value"] == (await kpi(books))["cashPosition"] == 55350
    assert [c["code"] for c in value["caveats"]] == ["KPI_CASH_ACCOUNTS_CHOSEN"]

  async def test_an_unreadable_override_leaves_the_default_19xx_accounts_in_both(self, books: Books) -> None:
    await insert_world(books)
    await books.insert("extension_data", extension_id="core/kpi", key="preferences", value={"accountOverrides": {"cashPosition": ["1930"]}})
    async with failing_statements(books.session, "'core/kpi'", "permission denied for table extension_data", "42501"):
      value = await measure(books, "liquid_funds", as_of_date="2026-12-31")
      assert value["value"] == (await kpi(books))["cashPosition"] == 62600
    assert value["caveats"] == []


@pytest.mark.asyncio
class TestIncomeStatementMeasuresEqualTheResultatrakning:
  @pytest.mark.parametrize(
    ("params", "bounds"),
    [
      ({"period_id": FP}, {}),
      ({"period_id": FP, "from_date": "2026-04-01", "to_date": "2026-06-30"}, {"from_date": "2026-04-01", "to_date": "2026-06-30"}),
      ({"to_date": "2026-05-31"}, {"to_date": "2026-05-31"}),
    ],
    ids=["the whole fiscal year", "Q2", "to a date, period found by the date"],
  )
  @pytest.mark.parametrize(("id_", "figure"), [("net_revenue", "nettoomsattning"), ("operating_expenses", "total_expenses")])
  async def test_the_measure_is_the_reports_figure(self, books: Books, id_: str, figure: str, params: dict[str, Any], bounds: dict[str, Any]) -> None:
    await insert_world(books)
    value = await measure(books, id_, **params)
    report = await generate_income_statement(books.session, books.company_id, FP, **bounds)
    assert value["value"] == report[figure]

  @pytest.mark.parametrize("as_of", ["2026-03-31", "2026-06-30", "2026-12-31"])
  async def test_result_to_date_is_net_result_from_the_year_start(self, books: Books, as_of: str) -> None:
    await insert_world(books)
    value = await measure(books, "result_to_date", as_of_date=as_of)
    assert value["value"] == (await generate_income_statement(books.session, books.company_id, FP, to_date=as_of))["net_result"]

  async def test_result_to_date_at_the_year_end_equals_the_kpi_net_result(self, books: Books) -> None:
    await insert_world(books)
    assert (await measure(books, "result_to_date", as_of_date="2026-12-31"))["value"] == (await kpi(books))["netResult"]

  async def test_answers_the_hand_checked_figures(self, books: Books) -> None:
    await insert_world(books)
    # 3001 10 000 + 5 000; 3911 hyresintäkt is övrig rörelseintäkt, not nettoomsättning.
    assert (await measure(books, "net_revenue", period_id=FP))["value"] == 15000
    # 5010 8 000 + 6110 400; the year-end avskrivning (7832) is a bokslut entry and the draft is not posted.
    assert (await measure(books, "operating_expenses", period_id=FP))["value"] == 8400
    # 15 000 + 2 000 - 8 400 - 150 ränta.
    assert (await measure(books, "result_to_date", as_of_date="2026-06-30"))["value"] == 8450


@pytest.mark.asyncio
class TestVatPayableEqualsRuta49:
  @pytest.mark.parametrize(("period_type", "period", "expected"), [("quarterly", 1, 500), ("quarterly", 2, 1150), ("monthly", 2, 500), ("yearly", 1, 1650)])
  async def test_equals_the_momsdeklaration(self, books: Books, period_type: str, period: int, expected: int) -> None:
    await insert_world(books)
    value = await measure(books, "vat_payable", period_type=period_type, year=2026, period=period)
    report = await calculate_vat_declaration(books.session, books.company_id, period_type, 2026, period)
    # Q1: 2611 2 500 - 2641 2 000. Q2: 1 250 - 100; the Q1 momsredovisning booked in April is left out.
    assert value["value"] == report["rutor"]["ruta49"] == expected
    assert (value["period"]["start"], value["period"]["end"]) == (report["period"]["start"], report["period"]["end"])


@pytest.mark.asyncio
class TestInvoiceMeasuresEqualTheReskontra:
  async def test_unpaid_customer_invoices_live(self, books: Books) -> None:
    await insert_world(books)
    value = await measure(books, "unpaid_customer_invoices")
    report = await generate_ar_ledger(books.session, books.company_id)
    assert (value["value"], value["count"]) == (report["total_outstanding"], report["unpaid_count"])
    # 12 500 open + 5 000 - 2 000 paid.
    assert (value["value"], value["count"], value["as_of"]) == (15500, 2, TODAY)

  async def test_unpaid_customer_invoices_rebuilt_at_a_past_date(self, books: Books) -> None:
    await insert_world(books)
    value = await measure(books, "unpaid_customer_invoices", as_of_date="2026-03-01")
    report = await generate_ar_ledger(books.session, books.company_id, "2026-03-01")
    assert (value["value"], value["count"]) == (report["total_outstanding"], report["unpaid_count"])
    assert value["value"] == 12500

  @pytest.mark.parametrize(("params", "count"), [({}, 3), ({"as_of_date": TODAY}, 3), ({"as_of_date": "2026-10-15"}, 2)])
  async def test_today_is_the_live_register_with_an_invoice_dated_ahead(self, books: Books, params: dict[str, str], count: int) -> None:
    await insert_world(books)
    ahead = {"invoice_number": "1099", "invoice_date": "2026-11-01", "due_date": "2026-12-01", "status": "sent", "document_type": "invoice"}
    amounts = {"subtotal": 700, "vat_amount": 0, "total": 700, "vat_treatment": "standard_25", "vat_rate": 25, "currency": "SEK"}
    await books.insert("invoices", customer_id="c1000000-0000-4000-8000-000000000001", **ahead, **amounts)
    assert (await measure(books, "unpaid_customer_invoices", **params))["count"] == count

  async def test_unpaid_supplier_invoices(self, books: Books) -> None:
    await insert_world(books)
    value = await measure(books, "unpaid_supplier_invoices")
    report = await generate_supplier_ledger(books.session, books.company_id)
    assert (value["value"], value["count"]) == (report["total_outstanding"], report["unpaid_count"]) == (10000, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("id_", "params", "bounds"),
  [
    ("accounts_receivable", {"as_of_date": "2026-06-30"}, {"to_date": "2026-06-30"}),
    ("result_to_date", {"as_of_date": "2026-06-30"}, {"to_date": "2026-06-30"}),
    ("net_revenue", {"from_date": "2026-06-01"}, {"from_date": "2026-06-01"}),
    ("vat_payable", {"period_type": "quarterly", "year": 2026, "period": 2}, {"from_date": "2026-04-01", "to_date": "2026-06-30"}),
  ],
)
async def test_carries_the_reports_trust_signals_over_its_own_range(books: Books, id_: str, params: dict[str, Any], bounds: dict[str, str]) -> None:
  await insert_world(books)
  status = (await measure(books, id_, **params))["data_status"]
  assert status == await build_report_data_status(books.session, books.company_id, period_id=FP, **bounds)
  # The draft of 15 June.
  assert any("1 draft entry" in caveat for caveat in status["caveats"])
