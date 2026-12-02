"""Port of src/lib/api/__tests__/schemas.test.ts, part 3: supplier invoice schemas."""

from typing import Any

import pytest
from api.common.api_schemas.purchasing import (
  CreateSupplierInvoiceItemSchema,
  CreateSupplierInvoiceSchema,
  MarkSupplierInvoicePaidSchema,
  UpdateSupplierInvoiceSchema,
)
from api.tests.platform.api_schemas_helpers import SCHEMAS_AT_PIN, data, find, issues, ok, paths, supplier_invoice, supplier_invoice_item

TREATMENT_STUB = "api.vat.service.treatment_deducts_input_vat"


class TestCreateSupplierInvoiceSchema:
  @pytest.mark.needs_stub(TREATMENT_STUB)
  def test_accepts_valid_supplier_invoice(self) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice())

  @pytest.mark.needs_stub(TREATMENT_STUB)
  def test_accepts_invoice_with_all_optional_fields(self) -> None:
    raw = supplier_invoice(
      delivery_date="2025-03-15",
      currency="EUR",
      exchange_rate=11.35,
      vat_treatment="reverse_charge",
      reverse_charge=True,
      payment_reference="OCR-123456",
      notes="Quarterly supply",
    )
    assert ok(CreateSupplierInvoiceSchema, raw)

  def test_rejects_missing_supplier_id(self) -> None:
    rest = supplier_invoice()
    del rest["supplier_id"]
    assert not ok(CreateSupplierInvoiceSchema, rest)

  def test_rejects_empty_supplier_invoice_number(self) -> None:
    assert not ok(CreateSupplierInvoiceSchema, supplier_invoice(supplier_invoice_number=""))

  # crm#1039: the column refuses a value with no visible character (supplier_invoices_number_not_blank); registering
  # by hand still needs a number, so a blank one is a 400 here, not a database error later.
  @SCHEMAS_AT_PIN
  def test_rejects_a_whitespace_only_supplier_invoice_number_with_the_required_message(self) -> None:
    for number in ["   ", "\t\n"]:
      assert issues(CreateSupplierInvoiceSchema, supplier_invoice(supplier_invoice_number=number))[0].message == "Supplier invoice number is required"

  @pytest.mark.needs_stub(TREATMENT_STUB)
  def test_keeps_a_real_number_exactly_as_typed(self) -> None:
    assert data(CreateSupplierInvoiceSchema, supplier_invoice(supplier_invoice_number=" 4711 "))["supplier_invoice_number"] == " 4711 "

  @SCHEMAS_AT_PIN
  def test_update_supplier_invoice_schema_refuses_a_blank_number_and_accepts_an_omitted_one(self) -> None:
    assert not ok(UpdateSupplierInvoiceSchema, {"supplier_invoice_number": "  "})
    assert ok(UpdateSupplierInvoiceSchema, {"notes": "x"})
    assert ok(UpdateSupplierInvoiceSchema, {"supplier_invoice_number": "LF-2"})

  def test_rejects_empty_items_array(self) -> None:
    assert not ok(CreateSupplierInvoiceSchema, supplier_invoice(items=[]))

  def test_rejects_item_with_invalid_account_number(self) -> None:
    assert not ok(CreateSupplierInvoiceSchema, supplier_invoice(items=[supplier_invoice_item(account_number="abc")]))

  def test_rejects_zero_exchange_rate(self) -> None:
    assert not ok(CreateSupplierInvoiceSchema, supplier_invoice(exchange_rate=0))

  def test_rejects_negative_exchange_rate(self) -> None:
    assert not ok(CreateSupplierInvoiceSchema, supplier_invoice(exchange_rate=-1.5))

  def test_rejects_an_exchange_rate_at_or_above_the_db_ceiling_of_100000(self) -> None:
    # Mirrors supplier_invoices_exchange_rate_check (rate > 0 AND rate < 100000).
    issue = find(issues(CreateSupplierInvoiceSchema, supplier_invoice(exchange_rate=250000)), path="exchange_rate")
    assert issue is not None
    assert "100 000" in issue.message

  def test_rejects_exactly_100000_the_check_bound_is_exclusive(self) -> None:
    assert not ok(CreateSupplierInvoiceSchema, supplier_invoice(exchange_rate=100000))

  @pytest.mark.needs_stub(TREATMENT_STUB)
  def test_accepts_99999_99_just_inside_the_exclusive_ceiling(self) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice(exchange_rate=99999.99))

  @pytest.mark.needs_stub(TREATMENT_STUB)
  def test_accepts_item_with_legacy_quantity_unit_price_fields(self) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice(items=[supplier_invoice_item(quantity=10, unit="st", unit_price=500)]))


@pytest.mark.needs_stub(TREATMENT_STUB)
class TestVatTreatmentCrossFieldRules:
  """Issue #2553: only the parent sees the vat_treatment that decides the rate of a line without vat_rate."""

  @pytest.mark.parametrize("treatment", ["exempt", "export"])
  def test_rejects_a_non_zero_vat_rate(self, treatment: str) -> None:
    raw = supplier_invoice(vat_treatment=treatment, items=[supplier_invoice_item(vat_rate=0.25)])
    assert find(issues(CreateSupplierInvoiceSchema, raw), path="items.0.vat_rate") is not None

  @pytest.mark.parametrize("treatment", ["exempt", "export"])
  def test_rejects_a_non_zero_vat_amount(self, treatment: str) -> None:
    raw = supplier_invoice(vat_treatment=treatment, items=[supplier_invoice_item(vat_amount=1250)])
    assert find(issues(CreateSupplierInvoiceSchema, raw), path="items.0.vat_amount") is not None

  @pytest.mark.parametrize("treatment", ["exempt", "export"])
  def test_accepts_an_invoice_whose_lines_carry_no_vat_at_all(self, treatment: str) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice(vat_treatment=treatment))

  def test_caps_a_manual_vat_amount_at_the_reduced_12_rate_when_the_line_omits_vat_rate(self) -> None:
    # 5000 x 0.12 = 600; the item-level check alone would allow up to 1250.
    assert not ok(CreateSupplierInvoiceSchema, supplier_invoice(vat_treatment="reduced_12", items=[supplier_invoice_item(vat_amount=1250)]))
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice(vat_treatment="reduced_12", items=[supplier_invoice_item(vat_amount=600)]))

  def test_leaves_standard_25_alone(self) -> None:
    raw = supplier_invoice(vat_treatment="standard_25", items=[supplier_invoice_item(vat_rate=0.25, vat_amount=1250)])
    assert ok(CreateSupplierInvoiceSchema, raw)


class TestCreateSupplierInvoiceSchemaTheDocumentsVat:
  """crm#1367: a received document's VAT, per rate and per line."""

  @SCHEMAS_AT_PIN
  @pytest.mark.needs_stub(TREATMENT_STUB)
  def test_accepts_a_vat_breakdown_with_one_entry_per_rate(self) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice(vat_breakdown=[{"vat_rate": 0.25, "vat_amount": 1250}]))

  @SCHEMAS_AT_PIN
  def test_refuses_a_rate_stated_twice_and_a_percent_rate(self) -> None:
    twice = [{"vat_rate": 0.25, "vat_amount": 1250}, {"vat_rate": 0.25, "vat_amount": 1}]
    assert "vat_breakdown" in ".".join(paths(CreateSupplierInvoiceSchema, supplier_invoice(vat_breakdown=twice)))
    assert "vat_breakdown" in ".".join(paths(CreateSupplierInvoiceSchema, supplier_invoice(vat_breakdown=[{"vat_rate": 25, "vat_amount": 1250}])))

  @SCHEMAS_AT_PIN
  @pytest.mark.parametrize(
    "overrides", [{"reverse_charge": True}, {"vat_treatment": "exempt"}, {"vat_treatment": "export"}], ids=["reverse charge", "exempt", "export"]
  )
  def test_refuses_a_vat_breakdown(self, overrides: dict[str, Any]) -> None:
    raw = supplier_invoice(**overrides, items=[supplier_invoice_item(vat_rate=0)], vat_breakdown=[{"vat_rate": 0.25, "vat_amount": 1250}])
    assert "vat_breakdown" in paths(CreateSupplierInvoiceSchema, raw)

  @SCHEMAS_AT_PIN
  def test_lets_a_negative_line_carry_its_negative_vat_never_the_opposite_sign(self) -> None:
    negative = supplier_invoice_item(amount=-2107.7, vat_rate=0.25)
    # -2 107,70 x 25 % = -526,925, -526,92 rounded; an öre of rounding either way.
    assert ok(CreateSupplierInvoiceItemSchema, {**negative, "vat_amount": -526.93})
    assert not ok(CreateSupplierInvoiceItemSchema, {**negative, "vat_amount": -526.94})
    assert not ok(CreateSupplierInvoiceItemSchema, {**negative, "vat_amount": 526.92})
    assert not ok(CreateSupplierInvoiceItemSchema, {**supplier_invoice_item(), "vat_amount": -1})
    assert ok(CreateSupplierInvoiceItemSchema, {**supplier_invoice_item(), "vat_amount": 0})


class TestCreateSupplierInvoiceItemSchema:
  def test_accepts_valid_item(self) -> None:
    assert ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item())

  def test_rejects_item_with_3_digit_account_number(self) -> None:
    assert not ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(account_number="401"))

  def test_rejects_item_with_5_digit_account_number(self) -> None:
    assert not ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(account_number="40100"))

  def test_accepts_vat_rate_within_valid_range(self) -> None:
    for rate in [0, 0.06, 0.12, 0.25]:
      assert ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(vat_rate=rate))

  def test_rejects_percent_shaped_or_non_statutory_vat_rate(self) -> None:
    # Decimal convention, issue #310: 25/12/6 are percent-shaped, 0.19 is foreign, 100 the old max() boundary.
    for rate in [25, 12, 6, 0.19, 100]:
      assert not ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(vat_rate=rate))

  def test_rejects_percent_shaped_vat_rate_with_a_unit_hint_in_the_message(self) -> None:
    assert "decimal fraction" in issues(CreateSupplierInvoiceItemSchema, supplier_invoice_item(vat_rate=25))[0].message

  def test_accepts_vat_amount_up_to_line_total_times_vat_rate(self) -> None:
    assert ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(amount=5000, vat_rate=0.25, vat_amount=1250))

  def test_accepts_partial_deduction_vat_amount(self) -> None:
    # bilförmån 50%
    assert ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(amount=5000, vat_rate=0.25, vat_amount=625))

  def test_rejects_vat_amount_above_line_total_times_vat_rate(self) -> None:
    assert not ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(amount=5000, vat_rate=0.25, vat_amount=2000))

  def test_accepts_vat_amount_with_1_ore_rounding_tolerance(self) -> None:
    assert ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(amount=100.04, vat_rate=0.25, vat_amount=25.02))

  def test_accepts_apply_slp_as_an_optional_boolean(self) -> None:
    # särskild löneskatt opt-in
    assert ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(account_number="7412", vat_rate=0, apply_slp=True))
    assert ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item())

  def test_rejects_non_boolean_apply_slp(self) -> None:
    assert not ok(CreateSupplierInvoiceItemSchema, supplier_invoice_item(apply_slp="yes"))

  def test_works_with_quantity_times_unit_price_line_total(self) -> None:
    over = supplier_invoice_item(quantity=4, unit_price=100, vat_rate=0.25, vat_amount=200)
    del over["amount"]
    assert not ok(CreateSupplierInvoiceItemSchema, over)
    exact = supplier_invoice_item(quantity=4, unit_price=100, vat_rate=0.25, vat_amount=100)
    del exact["amount"]
    assert ok(CreateSupplierInvoiceItemSchema, exact)


class TestMarkSupplierInvoicePaidSchema:
  def test_accepts_empty_object(self) -> None:
    assert ok(MarkSupplierInvoicePaidSchema, {})

  def test_accepts_full_payment_details(self) -> None:
    raw = {"amount": 5000, "payment_date": "2025-03-31", "exchange_rate_difference": -12.50, "notes": "Paid via bank transfer"}
    assert ok(MarkSupplierInvoicePaidSchema, raw)

  def test_rejects_zero_amount(self) -> None:
    assert not ok(MarkSupplierInvoicePaidSchema, {"amount": 0})

  def test_rejects_negative_amount(self) -> None:
    assert not ok(MarkSupplierInvoicePaidSchema, {"amount": -100})

  def test_rejects_invalid_payment_date_format(self) -> None:
    assert not ok(MarkSupplierInvoicePaidSchema, {"payment_date": "2025/03/31"})

  def test_allows_negative_exchange_rate_difference(self) -> None:
    assert ok(MarkSupplierInvoicePaidSchema, {"exchange_rate_difference": -50.25})
