"""Port of src/app/api/reports/kpi/__tests__/route.test.ts, over a real ledger, paid invoices and supplier invoices where the TS
queued a mocked Supabase client."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from api.reports import data_status, income_statement, kpi, kpi_aggregates, kpi_report, ledgers, monthly_breakdown, trial_balance
from api.tests.reports.conftest import Books, rebuild_summaries
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

KPI = "/reports/kpi"
DATA_STATUS = {"computed_at": "2026-03-15T09:00:00.000Z", "unbooked_transactions": 7, "preliminary": True}


def spy(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> AsyncMock:
  read = AsyncMock(wraps=getattr(module, name))
  monkeypatch.setattr(module, name, read)
  return read


@pytest.fixture(autouse=True)
def statuses(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """The data status has tests of its own."""
  read = AsyncMock(return_value=DATA_STATUS)
  monkeypatch.setattr(data_status, "build_report_data_status", read)
  return read


@pytest.fixture
def aggregates(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, kpi_aggregates, "fetch_kpi_aggregates")


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """January to March 2026 as the period: 10 000 sold with 2 500 moms in January, 3 000 rent in February; 5 000 on 1930 from 2025."""
  await books.accounts(k1930="Företagskonto", k3001="Försäljning 25%", k5010="Lokalhyra")
  await books.session.execute(text("UPDATE fiscal_periods SET period_end = '2026-03-31' WHERE id = :p"), {"p": books.period_id})
  last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  await books.verifikat("2025-06-01", ("1930", 5_000, 0), ("2010", 0, 5_000), fiscal_period_id=last_year)
  await books.verifikat("2026-01-10", ("1930", 12_500, 0), ("2611", 0, 2_500), ("3001", 0, 10_000))
  await books.verifikat("2026-02-10", ("5010", 3_000, 0), ("2440", 0, 3_000))
  return books


async def supplier(books: Books, name: str, *invoices: dict[str, Any]) -> str:
  supplier_id = await books.insert("suppliers", name=name, supplier_type="swedish_business")
  for invoice in invoices:
    count = (await books.session.execute(text("SELECT count(*) FROM supplier_invoices"))).scalar_one()
    row = {
      "invoice_date": "2026-02-01",
      "due_date": "2026-03-01",
      "status": "paid",
      "currency": "SEK",
      "vat_amount": 0,
      "arrival_number": count + 1,
      "supplier_invoice_number": f"L{count + 1}",
      "subtotal": invoice["total"],
      "paid_amount": invoice["total"],
      "remaining_amount": 0,
    }
    await books.insert("supplier_invoices", supplier_id=supplier_id, **{**row, **invoice})
  return supplier_id


async def get_kpi(client: httpx.AsyncClient, books: Books, **params: str) -> dict[str, Any]:
  res = await client.get(KPI, params={"period_id": str(books.period_id), **params})
  assert res.status_code == 200, res.text
  return res.json()


class TestKpi:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, aggregates: AsyncMock, statuses: AsyncMock) -> None:
    assert (await anonymous.get(KPI, params={"period_id": "period-1"})).status_code == 401
    aggregates.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_answers_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books, statuses: AsyncMock) -> None:
    assert (await client.get(KPI)).status_code == 400
    assert (await client.get(KPI, params={"period_id": str(books.period_id), "dim_no": "6"})).status_code == 400
    statuses.assert_not_awaited()

  async def test_answers_404_for_an_unknown_fiscal_period(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(KPI, params={"period_id": "period-1"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_NOT_FOUND"
    assert res.json()["error"]["details"] == {"period_id": "period-1"}

  @pytest.mark.parametrize("summaries", [False, True])
  async def test_builds_the_full_report_from_one_aggregate_read(
    self, client: httpx.AsyncClient, ledger: Books, aggregates: AsyncMock, monkeypatch: pytest.MonkeyPatch, summaries: bool
  ) -> None:
    legacy = [
      spy(monkeypatch, module, name)
      for module, name in (
        (trial_balance, "generate_trial_balance"),
        (income_statement, "generate_income_statement"),
        (monthly_breakdown, "generate_monthly_breakdown"),
      )
    ]
    customer = await ledger.customer()
    for number in range(5):
      await ledger.invoice(
        customer, f"P{number}", 100, invoice_date="2026-01-01", due_date="2026-01-31", status="paid", paid_amount=100, paid_at="2026-01-11T12:00:00+00:00"
      )
    await ledger.invoice(customer, "F1", 1_000, invoice_date="2026-03-01", due_date="2026-04-30")
    await ledger.invoice(customer, "F2", 500, invoice_date="2026-02-01", due_date="2026-03-01")
    first = await supplier(ledger, "Leverantören AB", {"total": 400}, {"total": 100}, {"total": 900, "status": "credited"})
    second = await supplier(ledger, "Andra AB", {"total": 200}, {"total": 5_000, "invoice_date": "2026-04-01"})
    if summaries:
      await rebuild_summaries(ledger)
    assert (await get_kpi(client, ledger))["data"] == {
      "netResult": 7000,
      "cashPosition": 17500,  # 5 000 IB and 12 500 in the period on 1930
      "outstandingReceivables": 1500,
      "overdueReceivables": 500,
      "vatLiability": 2500,
      "totalRevenue": 10000,
      "totalExpenses": 3000,
      "grossMargin": 100,
      "expenseRatio": 30,
      "avgPaymentDays": 10,
      "periodComplete": False,
      "months": [
        {"label": "Jan", "income": 10000, "expenses": 0, "net": 10000},
        {"label": "Feb", "income": 0, "expenses": 3000, "net": -3000},
        {"label": "Mar", "income": 0, "expenses": 0, "net": 0},
      ],
      "period": {"start": "2026-01-01", "end": "2026-03-31"},
      "expenseComposition": {"class4": 0, "class5": 3000, "class6": 0, "class7": 0},
      "topExpenseAccounts": [{"account_number": "5010", "account_name": "Lokalhyra", "total": 3000}],
      "topSuppliers": [
        {"supplier_id": first, "supplier_name": "Leverantören AB", "total": 500},
        {"supplier_id": second, "supplier_name": "Andra AB", "total": 200},
      ],
      "topSuppliersUnconvertedFxCount": 0,
    }
    [read] = aggregates.await_args_list
    assert [str(arg) for arg in read.args[1:]] == [str(ledger.company_id), str(ledger.period_id), "None"]
    for generator in legacy:
      generator.assert_not_awaited()

  async def test_returns_the_data_status_beside_the_report(self, client: httpx.AsyncClient, ledger: Books, statuses: AsyncMock) -> None:
    body = await get_kpi(client, ledger)
    assert body["data"]["netResult"] == 7000
    assert body["data_status"] == DATA_STATUS
    [read] = statuses.await_args_list
    assert (read.args[1], read.kwargs) == (ledger.company_id, {"period_id": str(ledger.period_id)})

  async def test_the_status_stays_company_wide_under_a_dimension_filter(self, client: httpx.AsyncClient, ledger: Books, statuses: AsyncMock) -> None:
    await get_kpi(client, ledger, dim_no="6", dim_code="P001")
    [read] = statuses.await_args_list
    assert (read.args[1], read.kwargs) == (ledger.company_id, {"period_id": str(ledger.period_id)})

  async def test_still_answers_with_the_report_when_the_status_could_not_be_read(self, client: httpx.AsyncClient, ledger: Books, statuses: AsyncMock) -> None:
    statuses.return_value = {"unavailable": True, "reason": "bank connection read failed"}
    body = await get_kpi(client, ledger)
    assert body["data"]["netResult"] == 7000
    assert body["data_status"] == {"unavailable": True, "reason": "bank connection read failed"}

  async def test_reads_the_account_overrides_and_the_receivables_as_of_the_periods_end(
    self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    receivables = spy(monkeypatch, ledgers, "generate_ar_ledger")
    preferences = {"accountOverrides": {"cashPosition": ["1940"], "vatLiability": ["2612"]}}
    await ledger.insert("extension_data", extension_id="core/kpi", key="preferences", value=preferences)
    data = (await get_kpi(client, ledger))["data"]
    # 1940 carries no balance: the 17 500 on 1930 are not in the figure.
    assert (data["cashPosition"], data["vatLiability"]) == (0, 0)
    assert receivables.await_args is not None
    assert receivables.await_args.args[1:] == (ledger.company_id, "2026-03-31")

  async def test_reads_no_prior_balances_when_the_period_has_an_opening_balance_entry(
    self, client: httpx.AsyncClient, ledger: Books, aggregates: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    opening = await ledger.verifikat("2026-01-01", ("1930", 4_000, 0), ("2081", 0, 4_000), source_type="opening_balance")
    await ledger.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": ledger.period_id})
    prior = spy(monkeypatch, kpi_report.migration, "compute_prior_opening_balances")
    assert (await get_kpi(client, ledger))["data"]["cashPosition"] == 16500  # the entry's 4 000 once, and 12 500
    prior.assert_not_awaited()
    [read] = aggregates.await_args_list
    assert str(read.args[3]) == opening

  async def test_a_dimension_filter_narrows_the_result_and_leaves_the_balances(
    self, client: httpx.AsyncClient, ledger: Books, aggregates: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ledger.verifikat("2026-03-05", ("1930", 0, 700), ("4010", 700, 0), dimensions={"6": "P001"})
    balances = spy(monkeypatch, trial_balance, "generate_trial_balance")
    months = spy(monkeypatch, monthly_breakdown, "generate_monthly_breakdown")
    statements = spy(monkeypatch, income_statement, "generate_income_statement")
    data = (await get_kpi(client, ledger, dim_no="6", dim_code="P001"))["data"]
    assert (data["netResult"], data["cashPosition"], data["vatLiability"]) == (-700, 16800, 2500)
    assert data["expenseComposition"] == {"class4": 700, "class5": 0, "class6": 0, "class7": 0}
    assert data["topExpenseAccounts"] == [{"account_number": "4010", "account_name": "Konto 4010", "total": 700}]
    assert data["months"][2] == {"label": "Mar", "income": 0, "expenses": 700, "net": -700}
    dimensions = {"6": "P001"}
    assert [read.kwargs for read in balances.await_args_list] == [{"closing_entry": "include"}, {"closing_entry": "include", "dimensions": dimensions}]
    for read in (months, statements):
      assert read.await_args is not None
      assert read.await_args.kwargs == {"dimensions": dimensions}
    aggregates.assert_not_awaited()

  async def test_lists_the_suppliers_of_a_kronor_only_company_whose_total_sek_is_null(self, client: httpx.AsyncClient, ledger: Books) -> None:
    cleaner = await supplier(ledger, "Städbolaget AB", {"total": 1_250}, {"total": "750.5"})
    office = await supplier(ledger, "Kontorsvaror AB", {"total": 400})
    data = (await get_kpi(client, ledger))["data"]
    assert data["topSuppliers"] == [
      {"supplier_id": cleaner, "supplier_name": "Städbolaget AB", "total": 2000.5},
      {"supplier_id": office, "supplier_name": "Kontorsvaror AB", "total": 400},
    ]
    assert data["topSuppliersUnconvertedFxCount"] == 0

  async def test_adds_a_mixed_sek_and_eur_company_up_in_sek(self, client: httpx.AsyncClient, ledger: Books) -> None:
    swedish = await supplier(ledger, "Svensk Lev AB", {"total": 1_000}, {"total": 100, "currency": "EUR", "exchange_rate": "11.4567"})
    # A stored SEK total wins over the rate.
    european = await supplier(ledger, "Euro Supplier GmbH", {"total": 200, "total_sek": 2_300, "currency": "EUR", "exchange_rate": "11.6"})
    data = (await get_kpi(client, ledger))["data"]
    assert data["topSuppliers"] == [
      {"supplier_id": european, "supplier_name": "Euro Supplier GmbH", "total": 2300},
      {"supplier_id": swedish, "supplier_name": "Svensk Lev AB", "total": 2145.67},
    ]
    assert data["topSuppliersUnconvertedFxCount"] == 0

  async def test_reports_a_foreign_invoice_it_cannot_convert_instead_of_dropping_it(self, client: httpx.AsyncClient, ledger: Books) -> None:
    swedish = await supplier(ledger, "Svensk Lev AB", {"total": 1_000})
    await supplier(ledger, "US Vendor Inc", {"total": 500, "currency": "USD"})
    data = (await get_kpi(client, ledger))["data"]
    assert data["topSuppliers"] == [{"supplier_id": swedish, "supplier_name": "Svensk Lev AB", "total": 1000}]
    assert data["topSuppliersUnconvertedFxCount"] == 1

  async def test_a_failed_supplier_read_leaves_the_rest_of_the_report(self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_read(session: AsyncSession, *_: str) -> None:
      await session.execute(text("SELECT no_such_column FROM supplier_invoices"))

    monkeypatch.setattr(kpi, "get_kpi_supplier_invoices", failing_read)
    data = (await get_kpi(client, ledger))["data"]
    assert (data["netResult"], data["topSuppliers"]) == (7000, [])

  async def test_answers_500_when_the_aggregates_cannot_be_read(self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kpi_aggregates, "fetch_kpi_aggregates", AsyncMock(side_effect=RuntimeError("connection reset")))
    res = await client.get(KPI, params={"period_id": str(ledger.period_id)})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "REPORT_GENERATION_FAILED"


class TestKpiFigures:
  async def test_the_gross_margin_takes_off_the_cost_of_goods_only(self) -> None:
    sections = [{"subtotal": 250, "rows": [{"account_number": "4010"}]}, {"subtotal": 400, "rows": [{"account_number": "5010"}]}]
    statement = {"total_revenue": 900, "total_expenses": 650, "expense_sections": sections}
    assert str(kpi.calculate_gross_margin(statement)) == "72.22"
    assert str(kpi.calculate_expense_ratio(statement)) == "72.22"
    assert kpi.calculate_gross_margin({**statement, "total_revenue": 0}) is None
    assert kpi.calculate_expense_ratio({**statement, "total_revenue": 0}) is None

  async def test_reverse_charge_moms_nets_to_nothing_and_2650_is_left_out(self) -> None:
    def row(number: str, debit: int, credit: int) -> dict[str, Any]:
      return {"account_number": number, "closing_debit": debit, "closing_credit": credit}

    rows = [row("2614", 0, 100), row("2645", 100, 0), row("2611", 0, 250), row("2641", 40, 0), row("2650", 0, 999), row("1930", 5, 0)]
    assert kpi.calculate_vat_liability(rows) == 210
    assert kpi.calculate_vat_liability(rows, ["2650", "1930"]) == 999

  async def test_too_few_paid_invoices_have_no_average(self) -> None:
    assert kpi.average_payment_days({"invoiceCount": 4, "totalDays": 40}) is None
    assert kpi.average_payment_days({"invoiceCount": 6, "totalDays": 15}) == 3

  async def test_receivables_of_a_past_range_are_those_of_its_last_day(self) -> None:
    assert kpi.kpi_receivables_as_of("2026-03-31", "2026-04-01") == "2026-03-31"
    assert kpi.kpi_receivables_as_of("2026-03-31", "2026-03-31") is None

  async def test_an_expense_account_in_credit_is_left_out_of_the_donut(self) -> None:
    def row(number: str, debit: str) -> dict[str, Any]:
      return {"account_number": number, "account_name": number, "account_class": int(number[0]), "closing_debit": Decimal(debit), "closing_credit": Decimal(0)}

    rows = [row("4010", "-50"), row("4011", "20"), row("7010", "0.004"), row("8410", "900"), row("3001", "7")]
    assert kpi_report._expenses(rows) == {
      "expenseComposition": {"class4": 20, "class5": 0, "class6": 0, "class7": 0},
      "topExpenseAccounts": [{"account_number": "4011", "account_name": "4011", "total": 20}],
    }
