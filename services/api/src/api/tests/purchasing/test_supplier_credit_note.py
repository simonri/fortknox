"""Port of src/lib/supplier-invoices/__tests__/credit-note.test.ts (7): where a supplier credit note row rests, and what
it mirrors from the invoice it reverses."""

from api.supplier_invoices.credit_note import SUPPLIER_CREDIT_NOTE_STATUS, build_supplier_credit_note_row, supplier_credit_note_number
from api.tests.fixtures.accounted_rows import make_supplier_invoice

CTX = {"user_id": "user-1", "company_id": "company-1", "arrival_number": 7, "date": "2026-09-04"}


class TestBuildSupplierCreditNoteRow:
  def test_rests_the_credit_note_at_credited_never_at_the_attest_entry_state(self) -> None:
    row = build_supplier_credit_note_row(make_supplier_invoice(id="si-1"), **CTX)
    assert SUPPLIER_CREDIT_NOTE_STATUS == "credited"
    assert row["status"] == "credited"
    assert row["is_credit_note"] is True
    assert row["credited_invoice_id"] == "si-1"
    assert row["remaining_amount"] == 0

  def test_mirrors_the_original_amounts_and_identity_under_the_kredit_prefix(self) -> None:
    original = make_supplier_invoice(
      id="si-1",
      supplier_id="sup-1",
      supplier_invoice_number="528285626420",
      currency="EUR",
      exchange_rate=11.2,
      vat_treatment="standard_25",
      reverse_charge=False,
      subtotal=1048,
      subtotal_sek=11737.6,
      vat_amount=262,
      vat_amount_sek=2934.4,
      total=1310,
      total_sek=14672,
    )
    row = build_supplier_credit_note_row({**original, "default_dimensions": {"cost_center": "cc-1"}}, **CTX)
    expected = {
      "user_id": "user-1",
      "company_id": "company-1",
      "supplier_id": "sup-1",
      "arrival_number": 7,
      "supplier_invoice_number": "KREDIT-528285626420",
      "invoice_date": "2026-09-04",
      "due_date": "2026-09-04",
      "currency": "EUR",
      "exchange_rate": 11.2,
      "subtotal": 1048,
      "subtotal_sek": 11737.6,
      "vat_amount": 262,
      "vat_amount_sek": 2934.4,
      "total": 1310,
      "total_sek": 14672,
      "default_dimensions": {"cost_center": "cc-1"},
    }
    assert {k: row[k] for k in expected} == expected

  def test_keeps_the_originals_goods_or_services_so_the_credit_reverses_the_same_basis_box(self) -> None:
    # crm#1323
    goods = build_supplier_credit_note_row(make_supplier_invoice(id="si-1", reverse_charge=True, reverse_charge_kind="eu_goods"), **CTX)
    assert (goods["reverse_charge"], goods["reverse_charge_kind"]) == (True, "eu_goods")
    assert build_supplier_credit_note_row(make_supplier_invoice(id="si-2"), **CTX)["reverse_charge_kind"] is None

  def test_defaults_a_missing_dimension_bag_to_an_empty_object(self) -> None:
    row = build_supplier_credit_note_row(make_supplier_invoice(id="si-1"), **CTX)
    assert row["default_dimensions"] == {}


class TestSupplierCreditNoteNumber:
  def test_takes_the_supplier_own_credit_note_number_first(self) -> None:
    assert supplier_credit_note_number("LF-1", " K-9 ") == "K-9"
    assert supplier_credit_note_number(None, "K-9") == "K-9"

  def test_falls_back_to_kredit_original_number(self) -> None:
    assert supplier_credit_note_number("LF-1", None) == "KREDIT-LF-1"

  # crm#1039: an original without a number never yields "KREDIT-null".
  def test_leaves_the_credit_note_number_less_when_the_original_has_none(self) -> None:
    assert supplier_credit_note_number(None, None) is None
    assert supplier_credit_note_number(None, "  ") is None
    row = build_supplier_credit_note_row(make_supplier_invoice(id="si-1", supplier_invoice_number=None), **CTX)
    assert row["supplier_invoice_number"] is None
    assert row["credited_invoice_id"] == "si-1"
