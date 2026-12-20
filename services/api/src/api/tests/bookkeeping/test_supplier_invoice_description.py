"""lib/bookkeeping/__tests__/supplier-invoice-description.test.ts (new at f55bc8614): the verifikation text of a
supplier invoice, with and without the supplier's own number (crm#1039)."""

import importlib
from typing import Any

import pytest
from api.bookkeeping.supplier_invoice_description import build_supplier_description
from api.tests.port_manifest import behind_pin

HEAD: Any = importlib.import_module("api.bookkeeping.supplier_invoice_description")
NUMBER_LESS = behind_pin("files", "src/lib/bookkeeping/supplier-invoice-description.ts", "a missing number is left out, and supplierInvoiceReference is new")


class TestBuildSupplierDescription:
  def test_prints_a_numbered_invoice_exactly_as_before(self) -> None:
    assert build_supplier_description("Leverantörsfaktura", "LF-1", "Leverantör AB", "(ankomstnr 3)") == "Leverantörsfaktura LF-1, Leverantör AB (ankomstnr 3)"
    assert build_supplier_description("Leverantörsfaktura", "LF-1") == "Leverantörsfaktura LF-1"

  def test_keeps_a_stored_number_byte_for_byte(self) -> None:
    assert build_supplier_description("Leverantörsfaktura", " 4711", "Leverantör AB") == "Leverantörsfaktura  4711, Leverantör AB"

  @NUMBER_LESS
  @pytest.mark.parametrize("missing", [None, "", "   "])
  def test_leaves_a_missing_number_out_instead_of_printing_a_placeholder(self, missing: str | None) -> None:
    build = HEAD.build_supplier_description
    assert build("Leverantörsfaktura", missing, "Leverantör AB", "(ankomstnr 3)") == "Leverantörsfaktura, Leverantör AB (ankomstnr 3)"
    assert build("Leverantörsfaktura", missing) == "Leverantörsfaktura"


@NUMBER_LESS
class TestSupplierInvoiceReference:
  @pytest.mark.parametrize(
    ("invoice_number", "arrival_number", "expected"),
    [
      pytest.param("LF-1", 3, "LF-1", id="the supplier number when there is one"),
      pytest.param(None, 3, "ankomstnr 3", id="a number-less invoice by its ankomstnummer"),
      pytest.param("  ", 3, "ankomstnr 3", id="a blank number by its ankomstnummer"),
      pytest.param(None, None, "", id="empty only when neither is known"),
    ],
  )
  def test_names_the_invoice(self, invoice_number: str | None, arrival_number: int | None, expected: str) -> None:
    assert HEAD.supplier_invoice_reference(invoice_number, arrival_number) == expected
