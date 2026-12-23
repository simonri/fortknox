"""Port of src/lib/bookkeeping/__tests__/sql-posting-business-events.test.ts: the business events of the posting port's SQL
step, each the same business act as the door that books it one at a time.

The TS reads each event through the port's buildRow (src/lib/posting/port.ts, bookkeeping.api.18), which refuses what is
outside the closed kinds, subjects and evidence; until it is ported `accepted` checks the kind and answers the event
itself. mapping_version is that chunk's too, faked with the sources of mapping-version.ts.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import posting_port
from api.bookkeeping.bank_line_business_events import bank_line_booking_business_event
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.posting_kinds import BUSINESS_EVENT_KINDS
from api.bookkeeping.sql_posting_business_events import (
  BatchAllocationFacts,
  VoucherLinkFacts,
  batch_allocation_business_event,
  batch_allocation_settled_amount,
  bulk_booked_bank_line_business_event,
  expense_payout_business_event,
  voucher_link_kursdifferens_business_event,
)

CREATED: LinkBasisColumns = {"link_basis": "user_created", "link_evidence": None}
CONFIRMED: LinkBasisColumns = {"link_basis": "user_confirmed", "link_evidence": None}
STAGED: LinkBasisColumns = {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": "op-1"}}
ROW = {"id": "tx-1", "date": "2026-03-10", "amount": Decimal(-50), "currency": "SEK", "amount_sek": None, "exchange_rate": None}
SOURCES = {
  "bookingTemplate": "se.booking-template",
  "customerPayment": "se.customer-payment-lines",
  "supplierPayment": "se.supplier-payment-lines",
  "expenseClaim": "se.expense-claim",
}


@pytest.fixture(autouse=True)
def _mapping_version(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(posting_port, "mapping_version", lambda source: f"{SOURCES[source]}@build")


def accepted(event: dict[str, Any], **expected: Any) -> None:
  assert event["kind"] in BUSINESS_EVENT_KINDS
  assert {key: event.get(key) for key in expected} == expected


class TestBulkBookedBankLineBusinessEvent:
  def test_is_the_book_routes_bank_categorized_for_the_bank_line_own_rows_naming_no_rule(self) -> None:
    event = bulk_booked_bank_line_business_event(ROW, link_basis=CREATED)
    assert event == bank_line_booking_business_event(ROW, {"link_basis": CREATED})
    accepted(
      event,
      kind="bank.categorized",
      subject={"type": "transaction", "id": "tx-1"},
      amount=50,
      amountSek=50,
      currency="SEK",
      mappingVersion=None,
      evidence={"direction": "out", "link_basis": "user_created"},
    )

  def test_names_the_booking_template_it_was_booked_through_and_the_template_rule(self) -> None:
    accepted(
      bulk_booked_bank_line_business_event(ROW, link_basis=CREATED, template_id="tpl-1"),
      evidence={"template_id": "tpl-1", "direction": "out", "link_basis": "user_created"},
      mappingVersion="se.booking-template@build",
    )


def facts(amount: float, currency: str, remaining: float | None, total: float = 1000) -> BatchAllocationFacts:
  return {
    "kind": "customer_invoice",
    "invoice_id": "inv-1",
    "party_id": "party-1",
    "amount": amount,
    "invoice": {"currency": currency, "remaining_amount": remaining, "total": total},
  }


class TestBatchAllocationSettledAmount:
  """As match_batch_allocate records the payment row."""

  def test_settles_the_allocation_on_an_invoice_in_the_bank_lines_currency(self) -> None:
    assert batch_allocation_settled_amount(facts(1000, "SEK", 1000), "SEK") == 1000
    assert batch_allocation_settled_amount(facts(600, "SEK", 1000), "SEK") == 600

  def test_settles_the_whole_remainder_inside_the_oresavrundning_band(self) -> None:
    assert batch_allocation_settled_amount(facts(1750, "SEK", 1750.4), "SEK") == Decimal("1750.4")
    assert batch_allocation_settled_amount(facts(1001, "SEK", 1000.5), "SEK") == Decimal("1000.5")
    assert batch_allocation_settled_amount(facts(1749, "SEK", 1750.4), "SEK") == 1749

  def test_settles_the_whole_remainder_of_an_invoice_in_another_currency_the_total_when_none_is_stored(self) -> None:
    assert batch_allocation_settled_amount(facts(1120, "EUR", 100), "SEK") == 100
    assert batch_allocation_settled_amount(facts(1120, "EUR", None, 120), "SEK") == 120


class TestBatchAllocationBusinessEvent:
  def test_a_customer_invoice_sale_payment_received_the_invoice_and_its_customer_money_in(self) -> None:
    accepted(
      batch_allocation_business_event(facts(1120, "EUR", 100, 100), {"date": "2026-03-15", "currency": "SEK"}, STAGED),
      kind="sale.payment_received",
      occurredOn="2026-03-15",
      subject={"type": "invoice", "id": "inv-1"},
      party={"type": "customer", "id": "party-1"},
      currency="EUR",
      amount=100,
      amountSek=1120,
      taxAmounts=[],
      pendingOperationId="op-1",
      evidence={"direction": "in", "link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": "op-1"}},
      mappingVersion="se.customer-payment-lines@build",
    )

  def test_a_supplier_invoice_purchase_paid_money_out_no_kronor_from_a_bank_line_in_another_currency(self) -> None:
    accepted(
      batch_allocation_business_event({**facts(800, "EUR", 800, 800), "kind": "supplier_invoice"}, {"date": "2026-03-16", "currency": "EUR"}, CONFIRMED),
      kind="purchase.paid",
      subject={"type": "supplier_invoice", "id": "inv-1"},
      party={"type": "supplier", "id": "party-1"},
      currency="EUR",
      amount=800,
      amountSek=None,
      evidence={"direction": "out", "link_basis": "user_confirmed"},
      mappingVersion="se.supplier-payment-lines@build",
    )


class TestVoucherLinkKursdifferensBusinessEvent:
  @pytest.mark.parametrize(
    ("side", "kind", "subject", "source"),
    [
      ("customer", "sale.payment_received", "invoice", "se.customer-payment-lines"),
      ("supplier", "purchase.paid", "supplier_invoice", "se.supplier-payment-lines"),
    ],
  )
  def test_the_payment_the_link_records_dated_the_linked_verifikat_settled_in_full(self, side: Any, kind: str, subject: str, source: str) -> None:
    link: VoucherLinkFacts = {
      "side": side,
      "invoice_id": "inv-1",
      "party_id": "party-1",
      "currency": "EUR",
      "remaining": 1000,
      "voucher_date": "2026-03-17",
    }
    accepted(
      voucher_link_kursdifferens_business_event(link, CONFIRMED),
      kind=kind,
      occurredOn="2026-03-17",
      subject={"type": subject, "id": "inv-1"},
      party={"type": side, "id": "party-1"},
      currency="EUR",
      amount=1000,
      amountSek=None,
      evidence={"link_basis": "user_confirmed"},
      mappingVersion=f"{source}@build",
    )


class TestExpensePayoutBusinessEvent:
  def test_one_claim_repaid_expense_paid_out_the_kronor_repaid_the_employee_as_party(self) -> None:
    accepted(
      expense_payout_business_event(
        {"id": "claim-1", "employee_id": "emp-1", "amount_sek": 265, "document_id": "doc-1"}, payout_date="2026-03-21", bank_line=True, link_basis=CREATED
      ),
      kind="expense.paid_out",
      occurredOn="2026-03-21",
      subject={"type": "expense_claim", "id": "claim-1"},
      party={"type": "employee", "id": "emp-1"},
      currency=None,
      amount=None,
      amountSek=265,
      evidence={"direction": "out", "document_id": "doc-1", "link_basis": "user_created"},
      mappingVersion="se.expense-claim@build",
    )

  def test_an_owners_claim_names_nobody_a_transfer_not_matched_to_a_bank_line_has_no_direction(self) -> None:
    accepted(
      expense_payout_business_event(
        {"id": "claim-1", "employee_id": None, "amount_sek": 500, "document_id": None}, payout_date="2026-03-20", bank_line=False, link_basis=CREATED
      ),
      party=None,
      amountSek=500,
      evidence={"link_basis": "user_created"},
    )
