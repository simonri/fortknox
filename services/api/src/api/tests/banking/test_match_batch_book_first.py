"""Ports of three suites of src/lib/transactions/__tests__: match-batch-registration-first.test.ts (7),
match-batch-sale-first.test.ts (8) and match-batch-book-first-order.test.ts (3).

match_transaction_batch at a deferring company (faktureringsmetoden with defer_invoice_booking): the supplier
registrations and then the customer sales are booked by the Bokför step before the samlingsverifikat's RPC, a refused
plan refuses the batch with nothing written, and a later failure names every verifikat posted before it. The two rules
themselves have their own suites and answer here what a case says (match_batch_world)."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.invoices.sale_first import SaleFirstBatchBooking, SaleFirstBatchPlan, SaleFirstPlan, SaleFirstRefusal
from api.tests.banking.match_batch_world import BatchWorld, customer, supplier, world
from api.tests.banking.match_fakes import recorder

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("recorder")]
__all__ = ["recorder", "world"]


def entry(*lines: tuple[str, int, int]) -> dict[str, Any]:
  total = sum(debit for _, debit, _ in lines)
  return {
    "entry_date": "2026-05-02",
    "description": "Bokför",
    "lines": [{"account_number": a, "debit_amount": d, "credit_amount": c, "line_description": None} for a, d, c in lines],
    "total_debit": total,
    "total_credit": total,
    "balanced": True,
    "note": "",
  }


REGISTRATION_ENTRY = entry(("6110", 800, 0), ("2641", 200, 0), ("2440", 0, 1000))
SALE_ENTRY = entry(("1510", 500, 0), ("3001", 0, 400), ("2611", 0, 100))


def registration(invoice_id: str) -> dict[str, Any]:
  return {
    "ok": True,
    "required": True,
    "supplierInvoiceId": invoice_id,
    "entry": REGISTRATION_ENTRY,
    "payableSek": Decimal(1000),
    "createsAccrualSchedules": False,
  }


def registered(invoice_id: str) -> dict[str, Any]:
  booked = {invoice_id: "je-registration-a"}
  return {"ok": True, "journalEntryIds": booked, "postedJournalEntryIds": booked, "warnings": []}


def sale(invoice_id: str) -> SaleFirstPlan:
  return SaleFirstPlan(required=True, invoice_id=invoice_id, entry=SALE_ENTRY, receivable_sek=Decimal(500))


def sold(invoice_id: str) -> SaleFirstBatchBooking:
  booked = {invoice_id: "je-sale-a"}
  return SaleFirstBatchBooking(journal_entry_ids=booked, posted_journal_entry_ids=booked)


def rpc_ok(tx_id: Any, allocations: list[dict[str, Any]], **last: Any) -> dict[str, Any]:
  answered = [{**a, "payment_id": str(uuid4()), "status": "paid", "paid_amount": a["amount"], "remaining_amount": 0} for a in allocations]
  answered[-1] |= last
  return {
    "ok": True,
    "tx_id": str(tx_id),
    "journal_entry_id": str(uuid4()),
    "voucher_series": "A",
    "voucher_number": 44,
    "allocations": answered,
    "total_allocated": sum(a["amount"] for a in allocations),
    "leftover": 0,
  }


class TestRegistrationFirst:
  async def supplier_batch(self, world: BatchWorld) -> tuple[Any, str, str, list[dict[str, Any]]]:
    tx_id = await world.row(-1400)
    a, b = await world.supplier_invoice(1000), await world.supplier_invoice(400, supplier_invoice_number="LF-101")
    allocations = [supplier(a, 1000), supplier(b, 400)]
    world.rpc_answer = rpc_ok(tx_id, allocations)
    return tx_id, a, b, allocations

  async def test_plans_every_supplier_invoice_of_the_batch_the_transaction_date_as_the_settlement_date(self, world: BatchWorld) -> None:
    tx_id, a, b, allocations = await self.supplier_batch(world)
    await world.run(tx_id, allocations)
    assert world.handed("plan_registrations") == [[a, b]]
    assert world.settlement_date is not None
    assert await world.settlement_date() == "2026-05-12"

  async def test_books_the_registrations_before_the_samlingsverifikation_and_names_them(self, world: BatchWorld) -> None:
    tx_id, a, _, allocations = await self.supplier_batch(world)
    world.registration_plan = {"ok": True, "plans": [registration(a)]}
    world.registration_booking = registered(a)
    outcome = await world.run(tx_id, allocations)
    assert outcome.ok and not outcome.dry_run
    assert outcome.data["registration_journal_entry_ids"] == {a: "je-registration-a"}
    assert world.handed("book_registrations") == [[registration(a)]]
    assert world.steps().index("book_registrations") < world.steps().index("rpc")

  async def test_a_refused_plan_refuses_the_batch_with_the_bokfor_code_before_anything_is_booked(self, world: BatchWorld) -> None:
    tx_id, _, b, allocations = await self.supplier_batch(world)
    details = {"currentStatus": "partially_paid", "registration_first": True, "supplier_invoice_id": b}
    world.registration_plan = {"ok": False, "code": "SI_BOOK_INVALID_STATUS", "details": details}
    outcome = await world.run(tx_id, allocations)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SI_BOOK_INVALID_STATUS", details)
    assert "book_registrations" not in world.steps()
    assert "rpc" not in world.steps()

  async def test_a_refusal_while_booking_names_the_registrations_already_posted_and_the_rpc_never_runs(self, world: BatchWorld) -> None:
    tx_id, a, b, allocations = await self.supplier_batch(world)
    world.registration_plan = {"ok": True, "plans": [registration(a), registration(b)]}
    world.registration_booking = {
      "ok": False,
      "code": "SI_BOOK_CONFLICT",
      "details": {"registration_first": True, "supplier_invoice_id": b},
      "postedJournalEntryIds": {a: "je-registration-a"},
    }
    outcome = await world.run(tx_id, allocations)
    assert (outcome.ok, outcome.code) == (False, "SI_BOOK_CONFLICT")
    assert outcome.partial_posted_ids == {f"registration:{a}": "je-registration-a"}
    assert "rpc" not in world.steps()

  async def test_an_rpc_refusal_after_the_registrations_posted_names_them_as_partially_posted(self, world: BatchWorld) -> None:
    tx_id, a, _, allocations = await self.supplier_batch(world)
    world.registration_plan = {"ok": True, "plans": [registration(a)]}
    world.registration_booking = registered(a)
    world.rpc_answer = {"ok": False, "code": "BATCH_PERIOD_LOCKED"}
    outcome = await world.run(tx_id, allocations)
    assert (outcome.ok, outcome.code) == (False, "BATCH_PERIOD_LOCKED")
    assert outcome.partial_posted_ids == {f"registration:{a}": "je-registration-a"}

  async def test_the_dry_run_shows_each_registration_before_the_samlingsverifikation_and_books_nothing(self, world: BatchWorld) -> None:
    tx_id, a, _, allocations = await self.supplier_batch(world)
    world.registration_plan = {"ok": True, "plans": [registration(a)]}
    outcome = await world.run(tx_id, allocations, dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview["books_registration_first"] is True
    assert outcome.preview["registration_entries"] == [{"supplier_invoice_id": a, "journal_entry": REGISTRATION_ENTRY}]
    assert world.steps() == ["plan_registrations", "plan_sales"]

  async def test_a_customer_batch_has_no_supplier_invoice_to_book_first(self, world: BatchWorld) -> None:
    tx_id, invoice = await world.row(1000), await world.invoice(1000)
    await world.run(tx_id, [customer(invoice, 1000)])
    assert world.handed("plan_registrations") == [[]]
    assert world.handed("book_registrations") == [[]]


class TestSaleFirst:
  async def customer_batch(self, world: BatchWorld) -> tuple[Any, str, str, list[dict[str, Any]]]:
    tx_id = await world.row(1250)
    a, b = await world.invoice(500, invoice_number="F-1"), await world.invoice(1000, invoice_number="F-2")
    allocations = [customer(a, 500), customer(b, 750)]
    world.rpc_answer = rpc_ok(tx_id, allocations, status="partially_paid", remaining_amount=250)
    return tx_id, a, b, allocations

  async def test_plans_the_sales_of_the_customer_invoices_with_the_transaction_date_read_on_demand(self, world: BatchWorld) -> None:
    tx_id, a, b, allocations = await self.customer_batch(world)
    await world.run(tx_id, allocations)
    assert world.handed("plan_sales") == [[a, b]]
    assert world.settlement_date is not None
    assert await world.settlement_date() == "2026-05-12"

  async def test_books_the_sales_before_the_samlingsverifikation_and_names_them(self, world: BatchWorld) -> None:
    tx_id, a, _, allocations = await self.customer_batch(world)
    world.sale_plan = SaleFirstBatchPlan([sale(a)])
    world.sale_booking = sold(a)
    outcome = await world.run(tx_id, allocations)
    assert outcome.ok and not outcome.dry_run
    assert world.handed("book_sales") == [[sale(a)]]
    assert world.steps().index("book_sales") < world.steps().index("rpc")
    assert outcome.data["sale_journal_entry_ids"] == {a: "je-sale-a"}
    # The partial payment of the second invoice settles as before.
    second = outcome.data["allocations"][1]
    assert (second["status"], second["remaining_amount"]) == ("partially_paid", 250)

  async def test_refuses_the_batch_with_the_bokfor_step_code_before_anything_is_booked(self, world: BatchWorld) -> None:
    tx_id, a, _, allocations = await self.customer_batch(world)
    details = {"reason": "period_locked_at_set", "invoice_date": "2026-01-15", "sale_first": True, "invoice_id": a}
    world.sale_plan = SaleFirstRefusal(code="PERIOD_LOCKED", details=details)
    outcome = await world.run(tx_id, allocations)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "PERIOD_LOCKED", details)
    assert world.steps() == ["plan_registrations", "plan_sales"]

  async def test_a_refusal_at_booking_names_the_sales_posted_before_it_and_never_calls_the_rpc(self, world: BatchWorld) -> None:
    tx_id, a, b, allocations = await self.customer_batch(world)
    world.sale_plan = SaleFirstBatchPlan([sale(a)])
    refused = SaleFirstRefusal(code="INVOICE_BOOK_CONFLICT", details={"sale_first": True, "invoice_id": b})
    world.sale_booking = SaleFirstBatchBooking(posted_journal_entry_ids={a: "je-sale-a"}, refusal=refused)
    outcome = await world.run(tx_id, allocations)
    assert (outcome.ok, outcome.code) == (False, "INVOICE_BOOK_CONFLICT")
    assert outcome.partial_posted_ids == {f"sale:{a}": "je-sale-a"}
    assert "rpc" not in world.steps()

  async def test_an_rpc_refusal_after_a_booked_sale_carries_it_in_partial_posted_ids(self, world: BatchWorld) -> None:
    tx_id, a, _, allocations = await self.customer_batch(world)
    world.sale_plan = SaleFirstBatchPlan([sale(a)])
    world.sale_booking = sold(a)
    world.rpc_answer = {"ok": False, "code": "BATCH_PERIOD_LOCKED"}
    outcome = await world.run(tx_id, allocations)
    assert (outcome.ok, outcome.code) == (False, "BATCH_PERIOD_LOCKED")
    assert outcome.partial_posted_ids == {f"sale:{a}": "je-sale-a"}

  async def test_without_sales_to_book_the_batch_is_unchanged_no_sale_fields_no_partial_ids(self, world: BatchWorld) -> None:
    tx_id, _, _, allocations = await self.customer_batch(world)
    answer = world.rpc_answer
    world.rpc_answer = {"ok": False, "code": "BATCH_RPC_FAILED"}
    failed = await world.run(tx_id, allocations)
    assert (failed.ok, failed.code, failed.details, failed.partial_posted_ids) == (False, "BATCH_RPC_FAILED", None, None)

    world.rpc_answer = answer
    outcome = await world.run(tx_id, allocations)
    assert outcome.ok and not outcome.dry_run
    assert "sale_journal_entry_ids" not in outcome.data
    assert outcome.warnings is None

  async def test_the_dry_run_shows_each_sale_verifikat_booked_first_and_writes_nothing(self, world: BatchWorld) -> None:
    tx_id, a, _, allocations = await self.customer_batch(world)
    world.sale_plan = SaleFirstBatchPlan([sale(a)])
    outcome = await world.run(tx_id, allocations, dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview["books_sale_first"] is True
    assert outcome.preview["sale_entries"] == [{"invoice_id": a, "journal_entry": SALE_ENTRY}]
    assert world.steps() == ["plan_registrations", "plan_sales"]

  async def test_a_supplier_batch_plans_no_customer_sale(self, world: BatchWorld) -> None:
    tx_id, invoice = await world.row(-1250), await world.supplier_invoice(1250)
    await world.run(tx_id, [supplier(invoice, 1250)])
    assert world.handed("plan_sales") == [[]]


class TestRegistrationsFirstThenSalesThenTheRpc:
  """A batch is all one kind (MatchBatchSchema and the RPC refuse a mix), so at most one step books anything: these pin
  the order. Only an internal caller that skips the schema could send the mixed batch."""

  async def test_books_the_registrations_then_the_sales_before_the_samlingsverifikation(self, world: BatchWorld) -> None:
    tx_id, a = await world.row(-1000), await world.supplier_invoice(1000)
    world.registration_plan = {"ok": True, "plans": [registration(a)]}
    world.registration_booking = registered(a)
    world.rpc_answer = {"ok": False, "code": "BATCH_PERIOD_LOCKED"}
    outcome = await world.run(tx_id, [supplier(a, 1000)])
    # A supplier batch hands the sale step no customer invoice at all.
    assert (world.handed("plan_sales"), world.handed("book_sales")) == ([[]], [[]])
    assert world.steps() == ["plan_registrations", "plan_sales", "book_registrations", "book_sales", "rpc"]
    assert (outcome.ok, outcome.code) == (False, "BATCH_PERIOD_LOCKED")
    assert outcome.partial_posted_ids == {f"registration:{a}": "je-registration-a"}

  async def test_a_sale_refused_after_a_registration_posted_names_both_the_registration_and_the_sales_posted(self, world: BatchWorld) -> None:
    tx_id = await world.row(1000)
    si, a, b = await world.supplier_invoice(1000), await world.invoice(500, invoice_number="F-1"), await world.invoice(300, invoice_number="F-2")
    world.registration_plan = {"ok": True, "plans": [registration(si)]}
    world.registration_booking = registered(si)
    world.sale_plan = SaleFirstBatchPlan([sale(a), sale(b)])
    refused = SaleFirstRefusal(code="INVOICE_BOOK_CONFLICT", details={"sale_first": True, "invoice_id": b})
    world.sale_booking = SaleFirstBatchBooking(posted_journal_entry_ids={a: "je-sale-a"}, refusal=refused)
    outcome = await world.run(tx_id, [supplier(si, 1000), customer(a, 500), customer(b, 300)])
    assert (outcome.ok, outcome.code) == (False, "INVOICE_BOOK_CONFLICT")
    assert outcome.partial_posted_ids == {f"registration:{si}": "je-registration-a", f"sale:{a}": "je-sale-a"}
    assert "rpc" not in world.steps()

  async def test_a_refused_registration_plan_stops_the_batch_before_the_sale_step_plans_anything(self, world: BatchWorld) -> None:
    tx_id, a = await world.row(-1000), await world.supplier_invoice(1000)
    details = {"registration_first": True, "supplier_invoice_id": a}
    world.registration_plan = {"ok": False, "code": "SI_BOOK_INVALID_STATUS", "details": details}
    outcome = await world.run(tx_id, [supplier(a, 1000)])
    assert (outcome.ok, outcome.code) == (False, "SI_BOOK_INVALID_STATUS")
    assert world.steps() == ["plan_registrations"]
