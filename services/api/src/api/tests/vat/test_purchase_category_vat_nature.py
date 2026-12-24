"""Port of src/lib/vat/__tests__/purchase-category-vat-nature.test.ts."""

from typing import Any

import pytest
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES
from api.vat.purchase_category_vat_nature import (
  CAPITALISABLE_CATEGORIES,
  DOMESTIC_REVERSE_CHARGE_CATEGORIES,
  LIMITED_DEDUCTION_CATEGORIES,
  PURCHASE_CATEGORY_VAT_NATURE,
  deduction_limited,
  purchase_vat_nature,
)


def test_names_every_purchase_category_and_nothing_else() -> None:
  assert sorted(PURCHASE_CATEGORY_VAT_NATURE) == sorted(PURCHASE_CATEGORY_CODES)
  assert set(PURCHASE_CATEGORY_CODES) >= LIMITED_DEDUCTION_CATEGORIES | DOMESTIC_REVERSE_CHARGE_CATEGORIES | CAPITALISABLE_CATEGORIES


@pytest.mark.parametrize("code", ["expense.software.saas", "expense.marketing.ads", "expense.professional_services.legal"])
def test_reads_software_advertising_and_professional_services_as_services(code: Any) -> None:
  assert purchase_vat_nature(code) == "service"


@pytest.mark.parametrize(
  "code",
  [
    "expense.travel.hotel",
    "expense.travel.flight",
    "expense.travel.car_rental",
    "expense.travel.meals",
    "expense.marketing.events",
    "expense.premises.rent",
    "expense.insurance.business",
    "expense.bank_fees.fees",
  ],
)
def test_keeps_the_place_of_supply_exceptions_and_the_exempt_out_of_reverse_charge(code: Any) -> None:
  assert purchase_vat_nature(code) == "exception"


@pytest.mark.parametrize("code", ["expense.equipment.hardware", "expense.goods.materials"])
def test_reads_hardware_and_materials_as_goods(code: Any) -> None:
  assert purchase_vat_nature(code) == "goods"


def test_a_click_does_not_settle_the_deduction_on_a_meal() -> None:
  assert deduction_limited("expense.travel.meals")
  assert not deduction_limited("expense.software.saas")
