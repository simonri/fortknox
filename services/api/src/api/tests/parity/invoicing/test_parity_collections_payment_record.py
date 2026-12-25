"""Parity of the collections payment record with Accounted (docs/port/tools/parity/record_invoicing_collections_payment_record.py):
the file name, the rows, and the words of the rendered PDF, compared sorted since react-pdf and WeasyPrint order them differently."""

from datetime import datetime
from typing import Any

import pypdfium2 as pdfium
import pytest
from api.invoices.collections_payment_record import (
  PaymentRecordModel,
  build_payment_record_model,
  payment_record_filename,
  payment_record_rows,
  render_payment_record_pdf,
)


def _model(input_: dict[str, Any]) -> PaymentRecordModel:
  return build_payment_record_model(
    provider_name=input_["providerName"],
    company=input_["company"],
    invoice_number=input_["invoice"]["invoice_number"],
    customer_name=input_["invoice"]["customer_name"],
    case_number=input_["caseNumber"],
    payment=input_["payment"],
    currency=input_["currency"],
    clearing_account=input_["clearingAccount"],
    booked_at=datetime.fromisoformat(input_["bookedAt"]),
    booked_by=input_["bookedBy"],
    automatic=input_["automatic"],
    replaces=input_["replaces"],
  )


def _record(input_: dict[str, Any]) -> dict[str, Any]:
  model = _model(input_)
  return {"filename": payment_record_filename(model), "rows": [list(row) for row in payment_record_rows(model)]}


class TestCollectionsPaymentRecordParity:
  def test_file_name_and_rows_match_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(_record, parity_fixture("invoicing/collections_payment_record.expected.json.gz"))

  @pytest.mark.asyncio
  @pytest.mark.parametrize("index", [0, 1, 2])
  async def test_the_rendered_pdf_says_the_same_as_the_ts_rendering(self, parity_fixture: Any, index: int) -> None:
    case = parity_fixture("invoicing/collections_payment_record_pdf_text.expected.json.gz").cases[index]
    pdf = pdfium.PdfDocument(await render_payment_record_pdf(_model(case.args[0])))
    words = " ".join(page.get_textpage().get_text_range() for page in pdf).split()
    assert sorted(words) == sorted(case.result)
