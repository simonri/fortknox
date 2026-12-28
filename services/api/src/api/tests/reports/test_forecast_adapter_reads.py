"""What the liquidity forecast's adapters read (the loaders of src/lib/forecast/adapters), over real rows: the ported counterpart of
adapters.test.ts's "counts as past only the open rows no invoice took over", which asserted the queries on a mock."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.reports import service as report_service
from api.reports.forecast_adapters.forecast_rows import load_open_forecast_rows
from api.reports.forecast_adapters.invoices import load_payables_report, load_receivables_report, payable_flows, receivable_flows
from api.reports.forecast_adapters.opening import load_opening
from api.reports.forecast_adapters.payment_orders import load_payment_orders, payment_order_flows
from api.reports.forecast_adapters.recurring import load_recurring_schedules, recurring_flows
from api.reports.forecast_adapters.salary import load_salary_inputs, salary_flows
from api.reports.forecast_adapters.tax import load_tax_inputs
from api.reports.forecast_types import ForecastWindow
from api.reports.measures import registry as measures
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-28"
WINDOW: ForecastWindow = {"today": TODAY, "end": "2027-01-24"}


async def elsewhere(books: Books) -> Books:
  """Another company of the same user: none of its rows belong in this one's forecast."""
  return Books(books.session, uuid4(), books.user_id, books.period_id)


async def expected(books: Books, day: str, **columns: Any) -> str:
  row = {"amount": 100, "direction": "in", "category": "revenue", "source": "manual", "status": "open", "confidence": "likely", "currency": "SEK"}
  return await books.insert("cash_forecast_rows", **{**row, "expected_date": day, **columns})


async def test_the_open_rows_inside_the_window_and_as_past_only_those_no_invoice_took_over(books: Books) -> None:
  second = await expected(books, "2027-01-24", amount=Decimal("48000.55"), note="Bokning")
  first = await expected(books, TODAY)
  await expected(books, "2027-01-25")
  await expected(books, "2026-11-01", status="cancelled")
  await expected(await elsewhere(books), "2026-11-01")
  for past in (
    {},
    {"direction": "out"},
    {"invoice_id": str(uuid4())},
    {"supplier_invoice_id": str(uuid4())},
    {"status": "realised"},
  ):
    await expected(books, "2026-10-27", **past)
  await expected(await elsewhere(books), "2026-10-27")

  rows, past_open_rows = await load_open_forecast_rows(books.session, books.company_id, WINDOW)
  assert ([row["id"] for row in rows], past_open_rows) == ([first, second], 2)
  assert rows[1] == {
    "id": second,
    "expected_date": "2027-01-24",
    "amount": 48000.55,
    "direction": "in",
    "category": "revenue",
    "confidence": "likely",
    "invoice_id": None,
    "supplier_invoice_id": None,
    "external_source": None,
    "note": "Bokning",
  }


class TestOpening:
  async def account(self, books: Books, ledger_account: str = "1930", **columns: Any) -> str:
    row = {"currency": "SEK", "enabled": True, "is_primary": False, "kind": "bank", "source": "manual", "invoice_payee": False, "name": "Företagskonto"}
    return await books.insert("cash_accounts", ledger_account=ledger_account, **{**row, **columns})

  async def test_starts_from_what_the_banks_reported(self, books: Books) -> None:
    account = await self.account(books, balance=Decimal("1000.25"), balance_updated_at="2026-10-26T06:00:00+00:00")
    await self.account(await elsewhere(books), balance=5, balance_updated_at="2026-10-26T06:00:00+00:00")
    opening, caveats, times = await load_opening(books.session, books.company_id, TODAY)
    assert (opening["amount"], opening["source"], opening["age_days"], caveats) == (Decimal("1000.25"), "bank", 2, [])
    assert [a["cash_account_id"] for a in opening["accounts"]] == [account] == list(times)

  async def test_starts_from_the_booked_balance_when_no_bank_has_reported_one(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.account(books)
    measure = AsyncMock(return_value=OperationOutcome(ok=True, data={"value": 812.5, "as_of": TODAY}))
    monkeypatch.setattr(measures, "get_measure", measure)
    opening, caveats, _ = await load_opening(books.session, books.company_id, TODAY)
    assert opening == {"amount": Decimal("812.5"), "source": "booked", "as_of": TODAY, "age_days": 0, "accounts": []}
    assert [c["code"] for c in caveats] == ["OPENING_BALANCE_BOOKED"]
    measure.assert_awaited_once_with(books.session, books.company_id, "bank_balance", {"as_of_date": TODAY}, today=TODAY)

  async def test_starts_from_zero_and_says_so_when_neither_could_be_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(measures, "get_measure", AsyncMock(return_value=OperationOutcome(ok=False, code="MEASURE_NO_FISCAL_PERIOD")))
    opening, caveats, _ = await load_opening(books.session, books.company_id, TODAY)
    assert opening == {"amount": 0, "source": "unknown", "as_of": None, "age_days": None, "accounts": []}
    assert [c["code"] for c in caveats] == ["OPENING_BALANCE_UNKNOWN"]


class TestPaymentOrders:
  async def order(self, books: Books, status: str, day: str = "2026-11-05", **columns: Any) -> str:
    row = {
      "purpose": "supplier_invoice",
      "supplier_invoice_id": str(uuid4()),
      "provider": "open_payments",
      "amount": 1000,
      "currency": "SEK",
      "cash_account_id": str(uuid4()),
      "debtor_snapshot": {},
      "payee_type": "bankgiro",
      "payee_bankgiro": "50501055",
      "payee_name": "Städbolaget AB",
      "payee_source": "supplier",
      "payee_check": "unchecked",
      "reference_type": "ocr",
      "reference": "4471",
      "end_to_end_id": uuid4().hex,
      "idempotency_key": uuid4().hex,
    }
    return await books.insert("payment_orders", status=status, requested_execution_date=day, **{**row, **columns})

  async def test_reads_the_orders_on_their_way_with_their_signing_and_those_executed_lately(self, books: Books) -> None:
    batch = await books.insert(
      "payment_order_batches",
      provider="open_payments",
      signing_target="basket",
      status="awaiting_signature",
      signing_started_at="2026-10-28T09:55:00+00:00",
      order_count=2,
      total_amount=700,
      currency="SEK",
    )
    signing = await self.order(
      books, "awaiting_signature", "2026-11-06", batch_id=batch, purpose="skattekonto", supplier_invoice_id=None, payee_source="skatteverket", amount=700
    )
    draft = await self.order(books, "draft")
    lately = await self.order(books, "executed", batch_id=batch, executed_at="2026-10-14T00:00:00+00:00")
    await self.order(books, "executed", executed_at="2026-10-13T23:59:59+00:00")
    await self.order(books, "cancelled")
    await self.order(await elsewhere(books), "approved")

    orders = await load_payment_orders(books.session, books.company_id, TODAY)
    assert [o["id"] for o in orders] == [draft, signing, lately]
    # An executed order's signing is over: only an order on its way reads it.
    assert [o["signing"] and o["signing"]["status"] for o in orders] == [None, "awaiting_signature", None]
    flows = payment_order_flows(orders, WINDOW, {}, orders[1]["signing"]["signing_started_at"]).flows
    assert [(f["date"], f["amount"]) for f in flows] == [("2026-11-05", 1000), ("2026-11-06", 700), (TODAY, 1000)]


async def test_reads_the_active_schedules_with_their_customer_and_lines(books: Books) -> None:
  await books.settings(vat_registered=True)
  customer = await books.customer("Kund AB")

  async def schedule(in_: Books, **columns: Any) -> str:
    row = {"customer_id": customer, "day_of_month": 1, "interval_months": 1, "payment_terms_days": 30, "currency": "SEK", "status": "active"}
    defaults = {"auto_send": False, "generated_count": 0, "send_hour": 8, "default_dimensions": {}, "next_run_date": "2026-11-01"}
    id_ = await in_.insert("recurring_invoice_schedules", name="Hyra lokal", **{**row, **defaults, **columns})
    for order, line in enumerate(({"quantity": 2, "unit_price": 500, "vat_rate": 25}, {"quantity": 1, "unit_price": 0, "line_type": "text"})):
      columns = {"schedule_id": id_, "sort_order": order, "description": "Rad", **line}
      insert = f"INSERT INTO recurring_invoice_schedule_items ({', '.join(columns)}) VALUES ({', '.join(f':{name}' for name in columns)})"
      await in_.session.execute(text(insert), columns)
    return id_

  hyra = await schedule(books)
  await schedule(books, status="paused")
  await schedule(await elsewhere(books))
  schedules, vat_registered = await load_recurring_schedules(books.session, books.company_id)
  assert ([s["id"] for s in schedules], vat_registered) == ([hyra], True)
  flows, _ = recurring_flows(schedules, vat_registered, WINDOW)
  assert [(f["date"], f["amount"], f["counterparty"], f["reference"]) for f in flows] == [
    ("2026-12-01", 1250, "Kund AB", "Hyra lokal"),
    ("2026-12-31", 1250, "Kund AB", "Hyra lokal"),
  ]


@pytest.mark.parametrize(("stored", "registered"), [(True, True), (None, True), (False, False)])
async def test_only_an_explicit_false_is_not_vat_registered(books: Books, stored: bool | None, registered: bool) -> None:
  await books.settings(vat_registered=stored)
  assert (await load_recurring_schedules(books.session, books.company_id))[1] is registered


async def test_the_reskontras_reports_are_what_the_forecast_reads(books: Books) -> None:
  await books.invoice(await books.customer(), "F1", 1250, due_date="2026-11-15")
  supplier = await books.insert("suppliers", name="Städbolaget AB", supplier_type="swedish_business")
  bill = await books.insert(
    "supplier_invoices",
    supplier_id=supplier,
    supplier_invoice_number="L1",
    arrival_number=1,
    invoice_date="2026-10-01",
    due_date="2026-11-20",
    received_date="2026-10-01",
    currency="SEK",
    status="registered",
    vat_treatment="standard_25",
    subtotal=800,
    vat_amount=200,
    total=1000,
    remaining_amount=1000,
    paid_amount=0,
  )
  receivables = receivable_flows(await load_receivables_report(books.session, books.company_id), WINDOW)
  assert [(f["date"], f["amount"], f["reference"], f["counterparty"]) for f in receivables.flows] == [("2026-11-15", 1250, "F1", "Acme AB")]
  payables = payable_flows(await load_payables_report(books.session, books.company_id), {bill: Decimal(600)}, WINDOW)
  assert [(f["date"], f["amount"], f["reference"], f["counterparty"]) for f in payables.flows] == [("2026-11-20", 400, "L1", "Städbolaget AB")]


class TestSalary:
  async def run(self, books: Books, month: int, status: str = "booked", net: int = 30000, **columns: Any) -> str:
    totals = {"total_net": net, "total_tax": 12000, "total_avgifter": 13196, "is_correction": False}
    row = {"period_year": 2026, "period_month": month, "payment_date": f"2026-{month:02d}-25", "status": status, **totals, **columns}
    return await books.insert("salary_runs", **row)

  async def employee(self, books: Books, **columns: Any) -> str:
    row = {"first_name": "Bo", "last_name": "Ek", "personnummer": uuid4().hex, "personnummer_last4": "1234", "employment_type": "employee"}
    pay = {"salary_type": "monthly", "monthly_salary": 40000, "employment_degree": 100, "employment_start": "2020-01-01", "is_active": True}
    return await books.insert("employees", **{**row, **pay, **columns})

  async def test_reads_the_runs_two_months_back_and_the_latest_that_paid_anything(self, books: Books) -> None:
    await books.settings(salary_pay_day=20)
    await self.run(books, 7)
    august = await self.run(books, 8, payment_date="2026-08-01")
    september = await self.run(books, 9)
    correction = await self.run(books, 10, is_correction=True)
    nothing = await self.run(books, 11, net=0)
    draft = await self.run(books, 12, "draft")
    await self.run(await elsewhere(books), 10)
    await self.employee(books)
    await self.employee(books, is_active=False)
    inputs = await load_salary_inputs(books.session, books.company_id, WINDOW)
    assert [run["id"] for run in inputs.runs] == [august, september, correction, nothing, draft]
    assert inputs.basis_run is not None
    assert inputs.basis_run["id"] == september
    # A run to repeat: the register's estimate, and its rate, are not needed.
    assert (len(inputs.employees), inputs.pay_day, inputs.avgifter_rate, inputs.caveats) == (1, 20, None, [])

  async def test_a_company_without_a_run_is_estimated_at_the_years_rate_or_says_that_it_is_missing(self, books: Books) -> None:
    employee = await self.employee(books)
    inputs = await load_salary_inputs(books.session, books.company_id, WINDOW)
    assert ([e["id"] for e in inputs.employees], inputs.avgifter_rate, inputs.caveats) == ([employee], 0.3142, [])
    flows = salary_flows(**{k: v for k, v in inputs._asdict().items() if k != "caveats"}, covered={}, window=WINDOW).flows
    assert [(f["date"], f["amount"]) for f in flows] == [("2026-11-25", 28000), ("2026-12-25", 28000)]

    later: ForecastWindow = {"today": "2090-01-02", "end": "2090-04-02"}
    unknown = await load_salary_inputs(books.session, books.company_id, later)
    assert (unknown.avgifter_rate, [c["code"] for c in unknown.caveats]) == (None, ["SALARY_RATES_MISSING"])


@pytest.mark.usefixtures("accounted_sql")
class TestTaxes:
  async def sale(self, books: Books, day: str, net: int) -> None:
    await books.verifikat(day, ("1930", net * 1.25, 0), ("3001", 0, net), ("2611", 0, net * 0.25))

  async def test_reads_what_is_declared_and_what_the_books_say_so_far(self, books: Books) -> None:
    await books.settings(vat_registered=True, moms_period="quarterly", preliminary_tax_monthly=1500, preliminary_tax_first_due_date="2026-12-14")
    await self.sale(books, "2026-08-15", 10000)
    # The fourth quarter is due after the horizon.
    await self.sale(books, "2026-10-15", 20000)
    agi = {
      "period_year": 2026,
      "total_tax": 12000,
      "total_avgifter": 13196,
      "employee_count": 1,
      "is_correction": False,
      "xml_content": "<x/>",
      "individuppgifter": [],
    }
    await books.insert("agi_declarations", period_month=10, status="submitted", **agi)
    paid = {"tax_paid_at": "2026-12-10T00:00:00+00:00", "status": "generated"}
    await books.insert("agi_declarations", period_month=11, **paid, **agi)
    inputs = await load_tax_inputs(books.session, books.company_id, WINDOW)
    assert inputs.vat == [{"period": "2026-Q3", "due_date": "2026-11-12", "declared": 2500, "filed": False, "open": False}]
    assert inputs.agi == [
      {"month": "2026-10", "due_date": "2026-11-12", "declared": 25196, "filed": True, "paid": False},
      {"month": "2026-11", "due_date": "2026-12-14", "declared": 25196, "filed": False, "paid": True},
      {"month": "2026-12", "due_date": "2027-01-18", "declared": None, "filed": False, "paid": False},
    ]
    assert (inputs.f_skatt_monthly, inputs.f_skatt_dates) == (1500, ["2026-12-14", "2027-01-18"])
    assert (inputs.synced, inputs.saldo, inputs.snapshot_fetched_at, inputs.upcoming) == (False, 0, None, [])
    assert [c["code"] for c in inputs.caveats] == ["SKATTEKONTO_NOT_SYNCED", "VAT_ESTIMATED"]

  @pytest.mark.parametrize(
    ("cadence", "periods"),
    [("monthly", [("2026-09", False), ("2026-10", True), ("2026-11", True)]), ("yearly", []), (None, [])],
  )
  async def test_asks_for_the_momsperioder_of_the_companys_cadence(self, books: Books, cadence: str | None, periods: list[tuple[str, bool]]) -> None:
    await books.settings(vat_registered=True, moms_period=cadence)
    vat = (await load_tax_inputs(books.session, books.company_id, WINDOW)).vat
    assert [(v["period"], v["open"]) for v in vat] == periods

  async def test_a_company_outside_moms_has_none(self, books: Books) -> None:
    await books.settings(vat_registered=False, moms_period="quarterly")
    await self.sale(books, "2026-08-15", 10000)
    assert (await load_tax_inputs(books.session, books.company_id, WINDOW)).vat == []

  async def test_fails_whole_when_a_momsdeklaration_cannot_be_computed(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.settings(vat_registered=True, moms_period="quarterly")
    monkeypatch.setattr(report_service, "compute_vat_declaration", AsyncMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="VAT declaration 2026-Q3 could not be computed"):
      await load_tax_inputs(books.session, books.company_id, WINDOW)

  @pytest.mark.parametrize(
    ("saldo", "read"),
    [({"saldoSkatteverket": -812.5}, (True, Decimal("-812.5"))), ({"saldoSkatteverket": None}, (True, 0)), ({}, (False, 0)), (None, (False, 0))],
  )
  async def test_reads_the_synced_skattekonto(self, books: Books, saldo: dict[str, Any] | None, read: tuple[bool, Any]) -> None:
    snapshot = {"saldo": saldo, "fetchedAt": 1793160000000}
    await books.insert("extension_data", extension_id="skatteverket", key="skattekonto_balance_snapshot", value=snapshot)
    debit = {"transaktionstext": "Debiterad preliminärskatt", "belopp_skatteverket": Decimal("-1500"), "source": "api"}
    await books.insert("skattekonto_transactions", dedup_key="a", status="upcoming", transaktionsdatum="2026-11-14", forfallodatum="2026-11-12", **debit)
    await books.insert("skattekonto_transactions", dedup_key="b", status="upcoming", transaktionsdatum="2026-12-14", **debit)
    await books.insert("skattekonto_transactions", dedup_key="c", status="booked", transaktionsdatum="2026-10-12", **debit)
    inputs = await load_tax_inputs(books.session, books.company_id, WINDOW)
    assert (inputs.synced, inputs.saldo) == read
    assert inputs.snapshot_fetched_at == datetime(2026, 10, 28, 4, tzinfo=UTC)
    assert inputs.upcoming == [
      {"due_date": "2026-11-12", "amount": -1500, "text": "Debiterad preliminärskatt"},
      {"due_date": "2026-12-14", "amount": -1500, "text": "Debiterad preliminärskatt"},
    ]
    assert ("SKATTEKONTO_NOT_SYNCED" in [c["code"] for c in inputs.caveats]) is not inputs.synced
