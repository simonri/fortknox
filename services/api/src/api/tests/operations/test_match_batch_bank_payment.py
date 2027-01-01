"""Port of src/lib/operations/__tests__/match-batch-bank-payment.test.ts (9): transactions.match-batch (v1 POST /transactions/{id}/match-batch
and the MCP tool gnubok_match_batch_allocate, with its approval) and a payment the bank holds for one of its supplier invoices (Betala via
banken). The row may be that payment, so nothing is refused, but a signed payment still goes out on its date when the row is another debit:
the dry run names the orders (bank_payments) and says so (warnings), the booking answers the same warnings, and the staged proposal puts
them before the approver.

The bank row, the invoice and the order are database rows; the book-first steps and the RPC answer what a case says (match_batch_world)."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.operations.transactions import TRANSACTIONS_MATCH_BATCH
from api.operations.types import OperationOutcome
from api.tests.banking.conftest import company as company
from api.tests.banking.conftest import insert_cash_account, replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.banking.match_batch_world import BatchWorld, customer, supplier
from api.tests.banking.match_batch_world import world as world
from api.tests.banking.test_match_batch_book_first import rpc_ok
from api.tests.fixtures.payment_orders import InvoiceWorld, create_order
from api.tests.operations.door import Door
from api.transactions.payments.order_bank_held_codes import BANK_PAYMENT_CHECK_FAILED_WARNING, SIGNED_BANK_PAYMENT_WARNING, UNSIGNED_BANK_PAYMENT_WARNING
from api.transactions.payments.order_signed_payment import bank_held_payment_warning
from sqlalchemy import text

assert TRANSACTIONS_MATCH_BATCH.mcp is not None
assert TRANSACTIONS_MATCH_BATCH.mcp.stage is not None
STAGE = TRANSACTIONS_MATCH_BATCH.mcp.stage


class Batch:
  def __init__(self, world: BatchWorld) -> None:
    self.world = world
    self.door = Door(world.session, world.company, world.user.id)
    self.allocations: list[dict[str, Any]] = []
    self.row: UUID

  async def of_supplier(self, **row: Any) -> str:
    """A bank row of 1000 kr out, allocated to one supplier invoice."""
    self.row = await self.world.row(-1000, **row)
    invoice = await self.world.supplier_invoice(1000)
    self.allocations = [supplier(invoice, 1000)]
    self.world.rpc_answer = rpc_ok(self.row, self.allocations)
    return invoice

  async def order(self, invoice: str, status: str) -> str:
    account = await insert_cash_account(self.world.session, self.world.company, ledger_account="1920", iban="SE3550000000054910000003")
    order = (await create_order(self.world.session, InvoiceWorld(self.world.user.id, self.world.company, UUID(invoice), account), "1000")).id
    async with replica(self.world.session):
      await self.world.session.execute(
        text("UPDATE payment_orders SET status = :s, provider = 'open_payments', requested_execution_date = :d WHERE id = :id"),
        {"s": status, "d": date(2026, 12, 1), "id": order},
      )
    return str(order)

  async def run(self, *, dry_run: bool) -> OperationOutcome:
    return await self.door.call(TRANSACTIONS_MATCH_BATCH, {"transaction_id": str(self.row), "allocations": self.allocations}, dry_run=dry_run)

  def extras(self, preview: dict[str, Any]) -> Any:
    assert STAGE.extras is not None
    return STAGE.extras({"transaction_id": str(self.row), "allocations": self.allocations}, preview)


@pytest.fixture
def batch(world: BatchWorld) -> Batch:
  return Batch(world)


@pytest.mark.asyncio
class TestAPaymentTheBankHoldsForASupplierInvoice:
  async def test_the_dry_run_names_a_signed_order_and_says_it_still_goes_out_and_refuses_nothing(self, batch: Batch) -> None:
    invoice = await batch.of_supplier()
    order = await batch.order(invoice, "accepted")
    answer = await batch.run(dry_run=True)
    assert (answer.ok, answer.dry_run) == (True, True)
    (payment,) = answer.preview["bank_payments"]
    told = ("supplier_invoice_id", "payment_order_id", "status", "signed", "requested_execution_date", "amount")
    assert tuple(payment[key] for key in told) == (invoice, order, "accepted", True, "2026-12-01", 1000)
    (warning,) = answer.preview["warnings"]
    assert warning == bank_held_payment_warning(payment, "bank_row")
    assert warning["code"] == SIGNED_BANK_PAYMENT_WARNING
    # The order to cancel (POST /payment-orders/{id}/cancel) and its invoice.
    assert (warning["payment_order_id"], warning["supplier_invoice_id"]) == (order, invoice)
    # The verifikat is still previewed: a warning, not a refusal.
    assert answer.preview["expected_lines"]
    assert "rpc" not in batch.world.steps()

  async def test_the_booking_goes_through_and_answers_the_same_warning_beside_its_data(self, batch: Batch) -> None:
    invoice = await batch.of_supplier()
    order = await batch.order(invoice, "submitted")
    answer = await batch.run(dry_run=False)
    assert batch.world.steps().count("rpc") == 1
    assert (answer.ok, answer.data["journal_entry_id"]) == (True, batch.world.rpc_answer["journal_entry_id"])
    assert answer.warnings is not None
    (warning,) = answer.warnings
    assert (warning["code"], warning["payment_order_id"], warning["supplier_invoice_id"]) == (UNSIGNED_BANK_PAYMENT_WARNING, order, invoice)

  async def test_says_nothing_when_the_bank_holds_no_payment_for_the_invoices(self, batch: Batch) -> None:
    await batch.of_supplier()
    dry = await batch.run(dry_run=True)
    assert (dry.ok, dry.dry_run) == (True, True)
    assert not {"warnings", "bank_payments"} & set(dry.preview)
    booked = await batch.run(dry_run=False)
    assert (booked.ok, booked.warnings) == (True, None)

  async def test_asks_nothing_about_bank_payments_for_customer_invoices(self, batch: Batch) -> None:
    batch.row = await batch.world.row(1000)
    batch.allocations = [customer(await batch.world.invoice(1000), 1000)]
    async with statements(batch.world.session) as seen:
      answer = await batch.run(dry_run=True)
    assert (answer.ok, answer.dry_run) == (True, True)
    assert "warnings" not in answer.preview
    assert [statement for statement in seen if "payment_orders" in statement] == []

  async def test_a_refusal_stays_a_refusal_nothing_was_booked_so_nothing_is_said_of_the_payment(self, batch: Batch) -> None:
    await batch.order(await batch.of_supplier(is_ignored=True), "accepted")
    answer = await batch.run(dry_run=True)
    assert (answer.ok, answer.code, answer.warnings) == (False, "BANK_ROW_IGNORED", None)
    assert answer.details

  async def test_a_failed_read_of_the_orders_is_said_in_the_dry_run_and_the_batch_still_previews(self, batch: Batch) -> None:
    await batch.of_supplier()
    with structlog.testing.capture_logs() as logs:
      async with failing_statement(batch.world.session, "FROM payment_orders", "timeout"):
        answer = await batch.run(dry_run=True)
    assert (answer.ok, answer.dry_run) == (True, True)
    assert answer.preview["bank_payments"] == []
    assert [warning["code"] for warning in answer.preview["warnings"]] == [BANK_PAYMENT_CHECK_FAILED_WARNING]
    (said,) = [entry for entry in logs if entry["event"] == "match-batch: bank payment orders could not be read"]
    assert (said["log_level"], said["transactionId"]) == ("warning", str(batch.row))
    assert "timeout" in said["error"]


class TestStagedWithAPaymentTheBankHolds:
  @pytest.mark.asyncio
  async def test_puts_the_warning_before_the_approver_in_swedish_beside_the_other_notes(self, batch: Batch) -> None:
    await batch.order(await batch.of_supplier(), "accepted")
    preview = (await batch.run(dry_run=True)).preview
    sentence = preview["warnings"][0]["message_sv"]
    assert batch.extras(preview)["complianceNote"] == sentence
    both = batch.extras({**preview, "duplicate_check_failed": True})["complianceNote"]
    assert both.startswith("Dubblettkontrollen kunde inte köras")
    assert both.endswith(sentence)

  def test_adds_no_note_without_one(self) -> None:
    assert STAGE.extras is not None
    assert "complianceNote" not in STAGE.extras({}, {"allocations_kind": "supplier_invoice"})


class TestWhatTheStagedProposalCarries:
  def test_the_verifikat_it_books_first_per_deferred_invoice_beside_the_samlingsverifikation(self) -> None:
    assert STAGE.preview is not None
    input_ = {"transaction_id": "tx-1", "allocations": []}
    first = {
      "books_registration_first": True,
      "registration_entries": [{"supplier_invoice_id": "si-1", "journal_entry": {"entry_date": "2026-09-20", "lines": []}}],
      "books_sale_first": True,
      "sale_entries": [{"invoice_id": "inv-1", "journal_entry": {"entry_date": "2026-09-15", "lines": []}}],
    }
    staged = STAGE.preview(input_, {"expected_entry_date": "2026-09-27", "expected_lines": [], **first})
    assert staged == {"transaction_description": "tx-1", "expected_entry_date": "2026-09-27", "expected_lines": [], **first}
    assert "registration_entries" not in STAGE.preview(input_, {"expected_lines": []})
