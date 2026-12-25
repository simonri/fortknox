"""Port of src/lib/supplier-invoices/__tests__/reverse-charge-resolution.test.ts (16 with its tables expanded): the one place
every supplier-invoice door decides the reverse-charge flag and vat_treatment (accounted#58). An EU or non-EU supplier is
omvänd skattskyldighet unless the caller says otherwise (ML 16 kap 6 §), and the two fields never disagree.
"""

from typing import Any

import pytest
from api.supplier_invoices.create import resolve_supplier_invoice_reverse_charge, reverse_charge_kind_refusal


@pytest.mark.parametrize(
  ("supplier_type", "body", "expected"),
  [
    # supplier type, what the caller said, (reverse charge, vat treatment)
    ("swedish_business", {}, (False, "standard_25")),
    ("eu_business", {}, (True, "reverse_charge")),
    ("non_eu_business", {}, (True, "reverse_charge")),
    (None, {}, (False, "standard_25")),
    # A stated treatment alone does not lift a foreign supplier's default.
    ("eu_business", {"vat_treatment": "standard_25"}, (True, "reverse_charge")),
    ("swedish_business", {"vat_treatment": "reduced_12"}, (False, "reduced_12")),
    # The explicit flag is the caller's word.
    ("eu_business", {"reverse_charge": False, "vat_treatment": "exempt"}, (False, "exempt")),
    ("non_eu_business", {"reverse_charge": False}, (False, "standard_25")),
    ("swedish_business", {"reverse_charge": True}, (True, "reverse_charge")),
    # A treatment of reverse_charge without the flag is reverse charge: it used to book neither 2641 nor the fiktiv moms.
    ("swedish_business", {"vat_treatment": "reverse_charge"}, (True, "reverse_charge")),
  ],
)
def test_resolve_supplier_invoice_reverse_charge(supplier_type: str | None, body: dict[str, Any], expected: tuple[bool, str]) -> None:
  assert resolve_supplier_invoice_reverse_charge(supplier_type, body) == expected


class TestReverseChargeKind:
  """crm#1323: goods (ruta 20) or services (ruta 21) is a choice only an EU supplier's reverse charge has; anywhere else the
  field is refused, never silently dropped. No refusal keeps the kind as stated."""

  @pytest.mark.parametrize("kind", ["eu_goods", "eu_services"])
  def test_keeps_an_eu_suppliers_word_under_reverse_charge(self, kind: str) -> None:
    assert reverse_charge_kind_refusal("eu_business", True, kind) is None

  def test_refuses_nothing_when_nothing_is_said_whatever_the_supplier(self) -> None:
    assert reverse_charge_kind_refusal("eu_business", True, None) is None
    assert reverse_charge_kind_refusal("swedish_business", False, None) is None

  @pytest.mark.parametrize(("supplier_type", "reverse_charge"), [("eu_business", False), ("non_eu_business", True), ("swedish_business", True), (None, True)])
  def test_refuses_a_kind_anywhere_else(self, supplier_type: str | None, reverse_charge: bool) -> None:
    refusal = reverse_charge_kind_refusal(supplier_type, reverse_charge, "eu_goods")
    assert refusal is not None and (refusal.ok, refusal.code) == (False, "SI_CREATE_INVALID_INPUT")
