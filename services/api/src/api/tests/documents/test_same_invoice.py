"""src/lib/inkorg/__tests__/same-invoice.test.ts (documents.api.07): inbox items read as one supplier invoice."""

from typing import Any

from api.documents.same_invoice import same_invoice_items
from api.tests.documents.inkorg_fixtures import make_item, reading


def page(item_id: str, total: float | None = None, **overrides: Any) -> dict[str, Any]:
  """A two-page paper invoice photographed a page at a time (agent feedback 2026-11-06): uploaded as receipts, read as
  one supplier invoice, the total printed on the second page only."""
  return make_item(
    **{
      "id": item_id,
      "kind_hint": "receipt",
      "created_at": "2026-11-01T09:00:00.000Z" if item_id == "page-1" else "2026-11-01T09:00:02.000Z",
      "extracted_data": reading(
        documentKind="supplier_invoice",
        supplier={"name": "Bygg & Co AB"},
        invoice={"invoiceNumber": "F 1001", "invoiceDate": "2026-09-15"},
        totals={"total": total},
      ),
      **overrides,
    }
  )


def read_as(document_kind: str, supplier: str, **invoice: Any) -> dict[str, Any]:
  return reading(documentKind=document_kind, supplier={"name": supplier}, invoice=invoice)


class TestSameInvoiceItems:
  def test_names_each_page_of_one_invoice_to_the_other_whichever_carries_the_total(self) -> None:
    result = same_invoice_items([page("page-2", 1250), page("page-1")])
    assert result.get("page-1") == {"item_ids": ["page-2"], "handled_item_id": None}
    assert result.get("page-2") == {"item_ids": ["page-1"], "handled_item_id": None}

  def test_reads_the_number_and_the_supplier_as_printed(self) -> None:
    other = page("page-2", extracted_data=read_as("supplier_invoice", "BYGG & CO AB.", invoiceNumber="#F1001", invoiceDate=None))
    assert same_invoice_items([page("page-1"), other])["page-1"]["item_ids"] == ["page-2"]

  def test_names_the_page_already_registered_and_says_nothing_on_the_registered_one(self) -> None:
    registered = page("page-2", 1250, created_supplier_invoice_id="si-1")
    result = same_invoice_items([page("page-1"), registered])
    assert result.get("page-1") == {"item_ids": ["page-2"], "handled_item_id": "page-2"}
    assert "page-2" not in result

  def test_leaves_alone_different_numbers_different_suppliers_and_disagreeing_dates(self) -> None:
    number = page("page-2", extracted_data=read_as("supplier_invoice", "Bygg & Co AB", invoiceNumber="F1002"))
    assert len(same_invoice_items([page("page-1"), number])) == 0
    supplier = page("page-2", extracted_data=read_as("supplier_invoice", "Annan AB", invoiceNumber="F 1001"))
    assert len(same_invoice_items([page("page-1"), supplier])) == 0
    date = page("page-2", extracted_data=read_as("supplier_invoice", "Bygg & Co AB", invoiceNumber="F 1001", invoiceDate="2026-10-15"))
    assert len(same_invoice_items([page("page-1"), date])) == 0

  def test_never_groups_a_receipt_a_credit_note_an_unread_item_or_one_routed_to_arkiv(self) -> None:
    receipt = page("page-2", extracted_data=read_as("receipt", "Bygg & Co AB", invoiceNumber="F 1001"))
    assert len(same_invoice_items([page("page-1"), receipt])) == 0
    credit = page("page-2", extracted_data=read_as("credit_note", "Bygg & Co AB", invoiceNumber="F 1001"))
    assert len(same_invoice_items([page("page-1"), credit])) == 0
    assert len(same_invoice_items([page("page-1"), page("page-2", extracted_data=None)])) == 0
    assert len(same_invoice_items([page("page-1"), page("page-2", routed_to_arkiv_at="2026-11-01T10:00:00Z")])) == 0

  def test_needs_a_number_two_invoices_of_one_supplier_without_one_are_not_the_same_invoice(self) -> None:
    def no_number(item_id: str) -> dict[str, Any]:
      return page(item_id, extracted_data=read_as("supplier_invoice", "Bygg & Co AB", invoiceDate="2026-09-15"))

    assert len(same_invoice_items([no_number("page-1"), no_number("page-2")])) == 0

  def test_names_no_handled_one_when_two_of_the_group_are_handled_already(self) -> None:
    result = same_invoice_items([page("page-1"), page("page-2", created_journal_entry_id="je-1"), page("page-3", created_supplier_invoice_id="si-1")])
    assert result.get("page-1") == {"item_ids": ["page-2", "page-3"], "handled_item_id": None}
