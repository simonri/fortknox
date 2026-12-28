"""Port of src/lib/forecast/__tests__/build.test.ts: build_cash_forecast composes the adapters: the opening, then every source, each krona
once across them, and a source that cannot be read becomes a caveat instead of a failed forecast. The loaders are replaced; the pure rules
run for real."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from api.reports import forecast_build
from api.reports.forecast_adapters.opening import LoadedOpening
from api.reports.forecast_adapters.salary import LoadedSalaryInputs
from api.reports.forecast_adapters.tax import AgiMonthDue, LoadedTaxInputs, UpcomingSkattekontoRow
from api.reports.forecast_types import CashForecast
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-28"
COMPANY = "00000000-0000-4000-8000-000000000001"
SYNCED = LoadedTaxInputs(True, Decimal(0), None, [], None, [], [], [], [])
REPORTED = datetime(2026, 10, 28, 5, tzinfo=UTC)


def order(**columns: Any) -> dict[str, Any]:
  row = {"supplier_invoice_id": None, "salary_run_id": None, "executed_at": None, "matched_at": None, "signing": None}
  return {**row, "status": "approved", "currency": "SEK", "cash_account_id": "ca-1", **columns}


@pytest.fixture
def loaders(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
  opening = {"amount": Decimal(100000), "source": "bank", "as_of": "2026-10-28T05:00:00Z", "age_days": 0, "accounts": []}
  answers: dict[str, Any] = {
    "load_opening": LoadedOpening(opening, [], {"ca-1": REPORTED}),  # type: ignore[arg-type]
    "load_payment_orders": [],
    "load_receivables_report": {"entries": []},
    "load_payables_report": {"entries": [], "unconverted_fx_count": 0},
    "load_salary_inputs": LoadedSalaryInputs([], None, [], 25, None, []),
    "load_tax_inputs": SYNCED,
    "load_recurring_schedules": ([], True),
    "load_open_forecast_rows": ([], 0),
  }
  mocks = {name: AsyncMock(return_value=answer) for name, answer in answers.items()}
  for name, mock in mocks.items():
    monkeypatch.setattr(forecast_build, name, mock)
  return mocks


async def build(session: AsyncSession, weeks: int | None = None) -> CashForecast:
  return await forecast_build.build_cash_forecast(session, COMPANY, today=TODAY, weeks=weeks)


def moves(forecast: CashForecast) -> list[tuple[str, str, Decimal]]:
  return [(f["date"], f["source"], f["amount"]) for f in forecast["flows"]]


async def test_counts_a_bill_in_a_payment_order_once_and_a_salary_run_as_net_pay_with_its_tax_via_the_skattekonto(
  session: AsyncSession, loaders: dict[str, AsyncMock]
) -> None:
  loaders["load_payment_orders"].return_value = [
    order(
      id="po-1",
      purpose="supplier_invoice",
      amount=4000,
      requested_execution_date="2026-11-02",
      supplier_invoice_id="si-1",
      payee_name="Städbolaget AB",
      reference="4471",
    )
  ]
  bill = {"supplier_invoice_id": "si-1", "supplier_invoice_number": "4471", "due_date": "2026-11-09", "currency": "SEK", "outstanding_sek": 4000}
  loaders["load_payables_report"].return_value = {"entries": [{"supplier_name": "Städbolaget AB", "invoices": [bill]}], "unconverted_fx_count": 0}
  run = {"id": "run-11", "period_year": 2026, "period_month": 11, "payment_date": "2026-11-25", "status": "approved", "is_correction": False}
  loaders["load_salary_inputs"].return_value = LoadedSalaryInputs(
    [{**run, "total_net": 30000, "total_tax": 12000, "total_avgifter": 13196}], None, [], 25, None, []
  )
  november: AgiMonthDue = {"month": "2026-11", "due_date": "2026-12-14", "declared": None, "filed": False, "paid": False}
  loaders["load_tax_inputs"].return_value = SYNCED._replace(synced=False, agi=[november])

  forecast = await build(session, 13)
  assert moves(forecast) == [("2026-11-02", "payment_order", 4000), ("2026-11-25", "salary_run", 30000), ("2026-12-14", "agi", 25196)]
  assert forecast["closing"] == 100000 - 4000 - 30000 - 25196
  assert (forecast["lowest"]["closing"], forecast["lowest"]["date"]) == (40804, "2026-12-14")
  assert (forecast["complete"], forecast["caveats"]) == (True, [])
  assert forecast["horizon"] == {"start": TODAY, "end": "2027-01-24", "weeks": 13}
  assert (len(forecast["days"]), len(forecast["weeks"])) == (30, 13)


async def test_meets_charges_from_the_saldo_and_a_payment_to_it_under_way_and_asks_for_a_debt_today(
  session: AsyncSession, loaders: dict[str, AsyncMock]
) -> None:
  loaders["load_payment_orders"].return_value = [
    order(id="po-skv", purpose="skattekonto", amount=5000, requested_execution_date="2026-11-10", payee_name="Skatteverket", reference="1655")
  ]
  tax_debit: UpcomingSkattekontoRow = {"due_date": "2026-11-12", "amount": -6000, "text": "Debiterad preliminärskatt"}
  loaders["load_tax_inputs"].return_value = SYNCED._replace(
    saldo=Decimal(-8000), snapshot_fetched_at=datetime(2026, 10, 28, 4, tzinfo=UTC), upcoming=[tax_debit]
  )
  # Saldo -8000 + 5000 under way = -3000: 3000 is owed now, and the 6000 charge is paid in on its day.
  assert moves(await build(session)) == [(TODAY, "skattekonto", 3000), ("2026-11-10", "payment_order", 5000), ("2026-11-12", "skattekonto", 6000)]


async def test_leaves_a_source_it_cannot_read_out_says_so_and_still_answers(session: AsyncSession, loaders: dict[str, AsyncMock]) -> None:
  # The database refused the read: the transaction goes on for the sources after it.
  async def broken(own: AsyncSession, _company: Any) -> None:
    await own.execute(text("SELECT 1 / 0"))

  loaders["load_receivables_report"].side_effect = broken
  row = {"id": "r1", "expected_date": "2026-11-20", "amount": 48000, "direction": "in", "category": "revenue", "confidence": "possible"}
  loaders["load_open_forecast_rows"].return_value = (
    [{**row, "invoice_id": None, "supplier_invoice_id": None, "external_source": "boom", "note": None}],
    0,
  )
  forecast = await build(session)
  assert forecast["complete"] is False
  assert forecast["caveats"] == [
    {
      "code": "SOURCE_UNAVAILABLE",
      "message_sv": "Kundfakturorna kunde inte läsas och ingår inte i prognosen. Försök igen.",
      "message_en": "Customer invoices could not be read and are not in the forecast. Try again.",
    }
  ]
  assert [(f["source"], f["confidence"], f["amount"]) for f in forecast["flows"]] == [("forecast_row", "possible", 48000)]
  assert forecast["closing"] == 148000
  assert await session.scalar(text("SELECT 1")) == 1


async def test_clamps_the_horizon_to_1_to_26_weeks(session: AsyncSession, loaders: dict[str, AsyncMock]) -> None:
  assert len((await build(session, 99))["weeks"]) == 26
  assert len((await build(session, 0))["weeks"]) == 1


async def test_the_route_answers_the_forecast_over_the_real_tables(books: Books, client: httpx.AsyncClient) -> None:
  account = {"ledger_account": "1930", "currency": "SEK", "enabled": True, "is_primary": True, "kind": "bank", "source": "manual", "invoice_payee": False}
  await books.insert("cash_accounts", name="Företagskonto", balance=Decimal("1000.25"), balance_updated_at="2026-10-28T06:00:00+00:00", **account)
  answer = await client.get("/reports/cash-forecast", params={"weeks": 2})
  assert answer.status_code == 200, answer.text
  forecast = answer.json()["data"]["forecast"]
  assert (forecast["complete"], forecast["flows"], forecast["closing"], len(forecast["weeks"])) == (True, [], 1000.25, 2)
  assert [c["code"] for c in forecast["caveats"]] == ["SKATTEKONTO_NOT_SYNCED"]
