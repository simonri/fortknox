"""Port of src/lib/transactions/__tests__/match-batch-single-supplier.test.ts (8).

PH 243: under kontantmetoden a registered supplier invoice has no verifikat; the cost and moms are booked when it is paid. The
batch (gnubok_match_batch_allocate, the only MCP door for an outgoing payment) refused one such invoice with
BATCH_CASH_METHOD_UNBOOKED_INVOICE, so the customer opened the web app for every invoice. One invoice on the whole row is now
booked by the dashboard's own single match (book_supplier_bank_match); its dry run shows the lines the dashboard's preview
shows. Several invoices still refuse.

The company, the bank row and the invoices are database rows; the single match answers what a case says, as the TS mocked it,
and one case of its own books for real.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices import book_supplier_bank_match as supplier_match
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import fetch_row
from api.tests.banking.match_batch_world import BatchWorld, customer, supplier, world
from api.tests.banking.match_fakes import insert_supplier_items, recorder
from api.tests.ledger.conftest import insert_account, insert_period
from api.transactions.match_batch import single_supplier_allocation
from sqlalchemy import text

__all__ = ["recorder", "world"]

SI_A = "22222222-2222-4222-8222-222222222222"
SI_B = "33333333-3333-4333-8333-333333333333"
ONE = {"allocations": [supplier(SI_A, 1000)]}


class TestSingleSupplierAllocation:
  def test_takes_one_supplier_allocation_with_no_fees(self) -> None:
    assert single_supplier_allocation(ONE) == ONE["allocations"][0]

  def test_leaves_every_other_shape_to_the_batch(self) -> None:
    assert single_supplier_allocation({"allocations": [*ONE["allocations"], supplier(SI_B, 1)]}) is None
    assert single_supplier_allocation({**ONE, "fees": [{"account": "6570", "amount": 5}]}) is None
    # crm#1954: a debt row beside it pays more than this invoice.
    assert single_supplier_allocation({**ONE, "supplier_debts": [{"account": "2440", "amount": 500}]}) is None
    assert single_supplier_allocation({"allocations": [customer(SI_A, 1000)]}) is None


class Single:
  """What the single match was handed, and what it answers."""

  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.answer: dict[str, Any] = {}


@pytest.fixture
def single(monkeypatch: pytest.MonkeyPatch) -> Single:
  s = Single()

  async def book(_session: Any, args: dict[str, Any]) -> dict[str, Any]:
    s.calls.append(args)
    return s.answer

  monkeypatch.setattr(supplier_match, "book_supplier_bank_match", book)
  return s


@pytest.mark.asyncio
@pytest.mark.usefixtures("recorder")
class TestOneUnbookedKontantmetodenSupplierInvoice:
  async def scene(self, world: BatchWorld, **invoice: Any) -> tuple[UUID, str]:
    await set_settings(world.session, world.company, accounting_method="cash", entity_type="aktiebolag")
    tx_id = await world.row(-1000, date(2026, 10, 20), description="Hyra oktober")
    invoice_id = await world.supplier_invoice(1000, subtotal=Decimal(800), vat_amount=Decimal(200), supplier_name="Hyresvärden AB", **invoice)
    await insert_supplier_items(
      world.session,
      UUID(invoice_id),
      [
        {
          "description": "Lokalhyra",
          "quantity": 1,
          "unit": "st",
          "unit_price": 800,
          "line_total": 800,
          "account_number": "5010",
          "vat_rate": Decimal("0.25"),
          "vat_amount": 200,
        }
      ],
    )
    return tx_id, invoice_id

  async def test_dry_run_shows_the_cost_and_moms_booked_at_payment_and_books_nothing(self, world: BatchWorld, single: Single) -> None:
    tx_id, invoice_id = await self.scene(world)
    outcome = await world.run(tx_id, [supplier(invoice_id, 1000)], dry_run=True)

    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert [(line["account_number"], line["debit"], line["credit"]) for line in outcome.preview["expected_lines"]] == [
      ("5010", 800, 0),
      ("2641", 200, 0),
      ("1930", 0, 1000),
    ]
    expected = {
      "allocations_kind": "supplier_invoice",
      "allocations_count": 1,
      "total_allocated": 1000,
      "expected_lines_balanced": True,
      "books_cost_at_payment": True,
    }
    assert {key: outcome.preview[key] for key in expected} == expected
    assert outcome.preview["expected_description"].startswith("Kontantbetalning leverantörsfaktura")
    assert single.calls == []
    assert world.steps() == []

  async def test_commit_books_through_the_single_match_and_answers_the_batch_result(self, world: BatchWorld, single: Single) -> None:
    tx_id, invoice_id = await self.scene(world)
    booked = await posted_entry(world.session, world.company, world.user, [("5010", 1000, 0), ("1930", 0, 1000)])
    voucher = await fetch_row(world.session, "journal_entries", booked)
    single.answer = {
      "ok": True,
      "journalEntryId": str(booked),
      "plan": {"newStatus": "paid", "newPaidAmount": 1000, "newRemaining": 0},
      "settledInvoice": {"id": invoice_id, "status": "paid"},
      "paidAt": "2026-10-20",
      "registrationJournalEntryId": None,
      "paymentRowId": "sip-1",
    }

    outcome = await world.run(tx_id, [supplier(invoice_id, 1000)])

    [args] = single.calls
    assert (args["transaction"]["id"], args["transaction"]["amount"], args["invoice"]["id"]) == (str(tx_id), -1000, invoice_id)
    assert (args["userId"], args["companyId"], args["linkBasis"]) == (world.user.id, world.company, {"basis": "user_confirmed"})
    assert args["match"] == {"action": "matched", "method": "batch_single_supplier", "confidence": 1.0}
    assert world.steps() == []
    assert outcome.ok
    assert outcome.data == {
      "journal_entry_id": str(booked),
      "voucher_series": voucher["voucher_series"],
      "voucher_number": voucher["voucher_number"],
      "allocations": [
        {
          "kind": "supplier_invoice",
          "supplier_invoice_id": invoice_id,
          "payment_id": "sip-1",
          "status": "paid",
          "paid_amount": 1000,
          "remaining_amount": 0,
          "amount": 1000,
        }
      ],
      "total_allocated": 1000,
      "leftover": 0,
    }

  async def test_a_refusal_of_the_single_match_is_the_batch_answer_with_its_code(self, world: BatchWorld, single: Single) -> None:
    tx_id, invoice_id = await self.scene(world)
    single.answer = {"ok": False, "code": "MATCH_SI_POSSIBLE_DUPLICATE", "details": {"candidate": {"journal_entry_id": "je-x"}}}
    outcome = await world.run(tx_id, [supplier(invoice_id, 1000)])
    assert (outcome.ok, outcome.code, outcome.details) == (False, "MATCH_SI_POSSIBLE_DUPLICATE", {"candidate": {"journal_entry_id": "je-x"}})

  async def test_an_allocation_short_of_the_row_is_refused_as_the_batch_refuses_it(self, world: BatchWorld, single: Single) -> None:
    tx_id, invoice_id = await self.scene(world)
    outcome = await world.run(tx_id, [supplier(invoice_id, 900)], dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "BATCH_AMOUNT_BELOW_TX")
    assert single.calls == []

  async def test_a_paid_invoice_is_not_open(self, world: BatchWorld, single: Single) -> None:
    tx_id, invoice_id = await self.scene(world, status="paid")
    outcome = await world.run(tx_id, [supplier(invoice_id, 1000)])
    assert (outcome.ok, outcome.code) == (False, "BATCH_SUPPLIER_INVOICE_NOT_OPEN")
    assert single.calls == []

  async def test_several_unbooked_supplier_invoices_on_one_row_still_refuse(self, world: BatchWorld, single: Single) -> None:
    tx_id, first = await self.scene(world)
    second = await world.supplier_invoice(400)
    outcome = await world.run(tx_id, [supplier(first, 600), supplier(second, 400)])
    assert (outcome.ok, outcome.code) == (False, "BATCH_CASH_METHOD_UNBOOKED_INVOICE")
    assert single.calls == []
    assert world.steps() == []

  async def test_the_real_single_match_posts_the_cost_and_moms_and_settles_the_invoice(self, world: BatchWorld) -> None:
    # Not in the TS suite, which mocks the single match.
    tx_id, invoice_id = await self.scene(world)
    for account in ("1930", "2641", "5010"):
      await insert_account(world.session, world.company, world.user.id, account)
    await insert_period(world.session, world.company, world.user.id)
    outcome = await world.run(tx_id, [supplier(invoice_id, 1000)])
    assert outcome.ok, (outcome.code, outcome.details, outcome.error)
    lines = (
      await world.session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) ORDER BY sort_order"),
        {"id": outcome.data["journal_entry_id"]},
      )
    ).all()
    assert [tuple(line) for line in lines] == [("5010", 800, 0), ("2641", 200, 0), ("1930", 0, 1000)]
    assert (await fetch_row(world.session, "supplier_invoices", UUID(invoice_id)))["status"] == "paid"
    assert str((await fetch_row(world.session, "transactions", tx_id))["journal_entry_id"]) == outcome.data["journal_entry_id"]
    assert outcome.data["voucher_number"] > 0
