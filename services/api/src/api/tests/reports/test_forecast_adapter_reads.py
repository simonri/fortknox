"""What the liquidity forecast's adapters read (the loaders of src/lib/forecast/adapters), over real rows: the ported counterpart of
adapters.test.ts's "counts as past only the open rows no invoice took over", which asserted the queries on a mock."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.reports.forecast_adapters.forecast_rows import load_open_forecast_rows
from api.reports.forecast_adapters.invoices import load_payables_report, load_receivables_report, payable_flows, receivable_flows
from api.reports.forecast_adapters.opening import load_opening
from api.reports.forecast_adapters.payment_orders import load_payment_orders, payment_order_flows
from api.reports.forecast_adapters.recurring import load_recurring_schedules, recurring_flows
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
