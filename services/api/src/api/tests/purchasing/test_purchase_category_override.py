"""Port of src/lib/categories/__tests__/purchase-category-override.test.ts (5 cases)."""

from typing import Any

from api.supplier_invoices.purchase_category_override import keep_person_purchase_category, read_purchase_category_override

CHOICE = {"code": "expense.equipment.hardware", "source": "person", "set_at": "2026-10-15T09:00:00.000Z", "set_via": "dashboard"}
NEW_READING: dict[str, Any] = {"supplier": {"name": "Ny läsning"}, "totals": {"total": 10}}


class TestReadPurchaseCategoryOverride:
  def test_reads_a_persons_choice_of_a_known_code_and_nothing_else(self) -> None:
    assert read_purchase_category_override({"purchaseCategory": CHOICE}) == "expense.equipment.hardware"
    assert read_purchase_category_override({"purchaseCategory": {**CHOICE, "source": "model"}}) is None
    assert read_purchase_category_override({"purchaseCategory": {**CHOICE, "code": "nope"}}) is None
    assert read_purchase_category_override({"purchaseCategory": None}) is None
    assert read_purchase_category_override(None) is None


class TestKeepPersonPurchaseCategory:
  def test_carries_a_persons_choice_onto_a_replacement_reading_untouched(self) -> None:
    kept = keep_person_purchase_category({"supplier": {"name": "Gammal"}, "purchaseCategory": CHOICE}, NEW_READING)
    assert kept == {**NEW_READING, "purchaseCategory": CHOICE}

  def test_lets_a_replacement_that_names_purchase_category_win_a_clear_included(self) -> None:
    own = {**NEW_READING, "purchaseCategory": {**CHOICE, "code": "expense.equipment.furniture"}}
    assert keep_person_purchase_category({"purchaseCategory": CHOICE}, own) is own
    cleared = {**NEW_READING, "purchaseCategory": None}
    assert keep_person_purchase_category({"purchaseCategory": CHOICE}, cleared) is cleared

  def test_carries_nothing_that_is_not_a_persons_choice(self) -> None:
    model = {"code": "expense.equipment.hardware", "source": "model"}
    for previous in ({"purchaseCategory": model}, {"purchaseCategory": "expense.equipment.hardware"}, None, {}):
      assert keep_person_purchase_category(previous, NEW_READING) is NEW_READING

  def test_keeps_a_persons_choice_of_a_code_a_later_taxonomy_version_may_not_list(self) -> None:
    future = {"code": "software.ai_models", "source": "person", "set_at": "x"}
    assert keep_person_purchase_category({"purchaseCategory": future}, NEW_READING) == {**NEW_READING, "purchaseCategory": future}
