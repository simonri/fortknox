"""Port of src/lib/documents/reading/__tests__/prepaid-amount.test.ts.

A document that deducts what was settled before this payment (an applied account balance, a credit, a deposit) is due
the total less that amount (BT-115 = BT-112 - BT-113), while the total stays what is booked (crm#1518). Every name and
number is made up.
"""

import copy
from typing import Any

import pytest
from api.documents.bank_match.facts import bank_match_facts
from api.documents.inbox_item_actions import merge_inbox_item_fields
from api.documents.person_corrections import keep_person_corrections
from api.documents.reading.assemble import prepaid_deduction, project_extraction
from api.documents.reading.resolve import ReadingItemRow, resolve_document_reading
from api.documents.reading.types import DocumentReading
from api.invoices.peppol_inbox_delivery import peppol_document_to_extraction
from api.supplier_invoices.extract_invoice_fields import parse_agent_extraction_schema, parse_extraction_schema
from api.tests.documents.reading_fixtures import receipt_extraction
from api.tests.documents.test_reading_resolve import matches

ITEM_ID = "11111111-1111-4111-8111-111111111111"
DOC_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def applied_balance_receipt(**totals: Any) -> dict[str, Any]:
  """A hosting receipt in USD paid entirely from the account's prepaid balance: Total 7.75, Applied balance -7.75,
  Amount due 0.00."""
  return receipt_extraction(
    supplier={
      "name": "Exempel Hosting Inc.",
      "orgNumber": None,
      "vatNumber": None,
      "address": None,
      "bankgiro": None,
      "plusgiro": None,
      "iban": None,
      "bic": None,
    },
    invoice={
      "invoiceNumber": "R-1001",
      "invoiceDate": "2026-10-01",
      "dueDate": None,
      "paymentReference": None,
      "currency": "USD",
      "creditedInvoiceNumber": None,
    },
    lineItems=[{"description": "Usage", "quantity": 1, "unitPrice": 7.75, "lineTotal": 7.75, "vatRate": 0, "accountSuggestion": None}],
    totals={"subtotal": 7.75, "vatAmount": 0, "total": 7.75, "roundingAmount": None, "prepaidAmount": 7.75, **totals},
    vatBreakdown=[],
  )


def reading_of(extraction: dict[str, Any]) -> DocumentReading:
  item: ReadingItemRow = {
    "id": ITEM_ID,
    "document_id": DOC_ID,
    "source": "upload",
    "extracted_data": copy.deepcopy(extraction),
    "extraction_skipped": False,
    "kind_hint": None,
    "channel_context": None,
    "email_from": None,
    "email_received_at": None,
    "matched_supplier_id": None,
  }
  document = {
    "id": DOC_ID,
    "mime_type": "application/pdf",
    "file_name": "receipt.pdf",
    "upload_source": "file_upload",
    "doc_type": None,
    "extracted_data": extraction,
    "extraction_model": "claude-sonnet-4-6",
    "extracted_at": "2026-10-02T10:00:00.000Z",
    "model_reading": None,
  }
  return resolve_document_reading(
    {"item": item, "document": document, "peppol": None, "peppol_to_extraction": peppol_document_to_extraction, "arkiv": None, "supplier": None}
  )


class TestTheAmountDueOfADocumentThatDeductsAPrepaidAmount:
  """crm#1518"""

  def test_reads_a_receipt_paid_from_an_applied_balance_as_due_nothing(self) -> None:
    assert project_extraction(applied_balance_receipt())["amount_due_for_payment"] == 0

  def test_subtracts_a_partial_deposit_and_keeps_the_total_to_book(self) -> None:
    extraction = receipt_extraction(
      documentKind="supplier_invoice", totals={"subtotal": 1000, "vatAmount": 250, "total": 1250, "roundingAmount": None, "prepaidAmount": 250}
    )
    assert project_extraction(extraction)["amount_due_for_payment"] == 1000
    assert extraction["totals"]["total"] == 1250

  def test_reads_the_deduction_the_same_whichever_sign_it_was_printed_with(self) -> None:
    assert project_extraction(applied_balance_receipt(prepaidAmount=-7.75))["amount_due_for_payment"] == 0

  def test_moves_a_credit_note_toward_zero(self) -> None:
    assert prepaid_deduction({"total": -500, "prepaidAmount": 100}) == -100
    assert project_extraction({"totals": {"total": -500, "prepaidAmount": 100}})["amount_due_for_payment"] == -400

  def test_ignores_a_deduction_larger_than_the_total_and_reads_the_total_as_before_without_one(self) -> None:
    assert project_extraction(applied_balance_receipt(prepaidAmount=9))["amount_due_for_payment"] == 7.75
    assert project_extraction(applied_balance_receipt(prepaidAmount=None))["amount_due_for_payment"] == 7.75
    assert project_extraction(receipt_extraction())["amount_due_for_payment"] == 148
    assert project_extraction({"totals": {"total": 7.755}})["amount_due_for_payment"] == 7.755

  def test_expects_no_bank_payment_for_a_receipt_the_balance_settled_and_the_partial_rest_for_a_deposit(self) -> None:
    assert bank_match_facts(reading_of(applied_balance_receipt()), None, "2026-10-02") is None
    facts = bank_match_facts(reading_of(applied_balance_receipt(prepaidAmount=2.75)), None, "2026-10-02")
    assert matches(facts, {"kind": "receipt", "direction": "out", "amount": 5, "currency": "USD"})

  def test_still_lets_the_vat_breakdown_corroborate_an_amount_due_that_a_deposit_reduced(self) -> None:
    extraction = receipt_extraction(totals={"subtotal": 134.86, "vatAmount": 13.14, "total": 148, "roundingAmount": 0, "prepaidAmount": 48})
    reading = reading_of(extraction)
    assert matches(reading["fields"]["amount_due_for_payment"], {"value": 100, "evidence": "stark", "corroborated_by": ["vat_breakdown"]})
    assert matches(reading["fields"]["vat_breakdown"], {"evidence": "stark"})


class TestAPersonWhoTypesTheAmountDueOnADocumentWithAPrepaidDeduction:
  def test_sets_the_amount_due_the_hand_set_total_drops_the_read_deduction(self) -> None:
    merged = merge_inbox_item_fields(applied_balance_receipt(), {"totals": {"total": 7.75}})
    assert matches(merged["totals"], {"total": 7.75, "prepaidAmount": None})
    assert project_extraction(merged)["amount_due_for_payment"] == 7.75

  def test_leaves_a_reading_without_a_deduction_exactly_as_before(self) -> None:
    merged = merge_inbox_item_fields(receipt_extraction(), {"totals": {"total": 150}})
    assert "prepaidAmount" not in merged["totals"]

  def test_keeps_the_persons_amount_due_over_a_new_readings_deduction(self) -> None:
    corrected = merge_inbox_item_fields(receipt_extraction(), {"totals": {"total": 7.75}})
    next_ = keep_person_corrections(corrected, applied_balance_receipt())
    assert matches(next_["totals"], {"total": 7.75, "prepaidAmount": None})


class TestTheExtractionSchemas:
  # ExtractionSchema's prepaidAmount arrives with the head extract-invoice-fields.ts, which purchasing.delta.08 ports.
  @pytest.mark.needs_stub("api.supplier_invoices.extract_invoice_fields.parse_extraction_schema (purchasing.delta.08)")
  def test_carry_prepaid_amount_for_the_model_and_an_agent_and_still_take_a_reading_without_it(self) -> None:
    assert parse_extraction_schema(applied_balance_receipt())["totals"]["prepaidAmount"] == 7.75
    assert parse_agent_extraction_schema(applied_balance_receipt())["totals"]["prepaidAmount"] == 7.75
    assert "prepaidAmount" not in parse_extraction_schema(receipt_extraction())["totals"]
    assert parse_extraction_schema(applied_balance_receipt(prepaidAmount="none"))["totals"]["prepaidAmount"] is None
