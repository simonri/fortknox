"""Parity of the kvittning id and its kvittningsavräkning with Accounted (docs/port/tools/parity/record_invoicing_setoff_note.py): the
words of the rendered PDF are compared sorted since react-pdf and WeasyPrint order them differently, and in any case, since
react-pdf writes the upper-cased headers as upper-case letters."""

from decimal import Decimal
from typing import Any

import pypdfium2 as pdfium
import pytest
from api.invoices.counterparty_setoff import setoff_id
from api.invoices.counterparty_setoff_note import SetoffNoteInput, SetoffNoteInvoice, SetoffNoteSupplierInvoice, render_setoff_note, setoff_note_filename
from api.invoices.counterparty_setoff_plan import SetoffNet


def _money(value: Any) -> Decimal:
  return Decimal(str(value))


def _note(input_: dict[str, Any]) -> SetoffNoteInput:
  def shared(side: dict[str, Any]) -> dict[str, Any]:
    return {
      "number": side["number"],
      "invoice_date": side["invoiceDate"],
      "total": _money(side["total"]),
      "remaining_before": _money(side["remainingBefore"]),
      "remaining_after": _money(side["remainingAfter"]),
    }

  invoice, supplier_invoice = input_["invoice"], input_["supplierInvoice"]
  return SetoffNoteInput(
    company_name=input_["companyName"],
    company_org_number=input_["companyOrgNumber"],
    counterparty_name=input_["counterpartyName"],
    counterparty_org_number=input_["counterpartyOrgNumber"],
    setoff_date=input_["setoffDate"],
    voucher_label=input_["voucherLabel"],
    amount=_money(input_["amount"]),
    ore_rounding=_money(input_["oreRounding"]),
    invoice=SetoffNoteInvoice(**shared(invoice), applied=_money(invoice["applied"]) if "applied" in invoice else None),
    supplier_invoice=SetoffNoteSupplierInvoice(**shared(supplier_invoice), arrival_number=supplier_invoice["arrivalNumber"]),
    net=SetoffNet(input_["net"]["direction"], _money(input_["net"]["amount"])),
    receivable_account=input_["receivableAccount"],
    payable_account=input_["payableAccount"],
    note=input_["note"],
    generated_at=input_["generatedAt"],
  )


class TestSetoffNoteParity:
  def test_the_id_matches_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(setoff_id, parity_fixture("invoicing/setoff_id.expected.json.gz"))

  def test_the_file_name_matches_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(setoff_note_filename, parity_fixture("invoicing/setoff_note_filename.expected.json.gz"))

  @pytest.mark.asyncio
  @pytest.mark.parametrize("index", range(6))
  async def test_the_rendered_pdf_says_the_same_as_the_ts_rendering(self, parity_fixture: Any, index: int) -> None:
    case = parity_fixture("invoicing/setoff_note_pdf_text.expected.json.gz").cases[index]
    pdf = pdfium.PdfDocument(await render_setoff_note(_note(case.args[0])))
    assert len(pdf) == 1
    words = " ".join(page.get_textpage().get_text_range() for page in pdf).split()
    assert sorted(word.lower() for word in words) == sorted(word.lower() for word in case.result)
