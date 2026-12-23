"""Port of src/lib/posting/__tests__/category-children.test.ts: one category list, the port's keys the top level and the
inbox's purchase codes their children ('<key>.<item>'). The port accepts a key or a known child under its own parent and
refuses everything else. The build_row and port cases come with the port (posting/port.ts)."""

from typing import Any

import pytest
from api.bookkeeping.posting_categories import BUSINESS_EVENT_CATEGORIES, BUSINESS_EVENT_CATEGORY_PATTERN, is_business_event_category
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES


class TestIsBusinessEventCategory:
  def test_accepts_every_key_of_the_closed_list(self) -> None:
    for category in BUSINESS_EVENT_CATEGORIES:
      assert is_business_event_category(category.key), category.key

  def test_accepts_every_purchase_code_each_a_child_of_a_key_in_the_shape_and_length_the_database_checks(self) -> None:
    for code in PURCHASE_CATEGORY_CODES:
      assert is_business_event_category(code), code
      assert BUSINESS_EVENT_CATEGORY_PATTERN.match(code), code
      assert len(code) <= 64
    assert is_business_event_category("expense.software.saas")
    assert is_business_event_category("expense.fees.memberships")

  @pytest.mark.parametrize(
    "value",
    [
      pytest.param("expense.software.made_up", id="an unknown child of a real key"),
      pytest.param("expense.travel.saas", id="a known item under another parent"),
      pytest.param("expense.education.memberships", id="a moved item under its old parent"),
      pytest.param("expense.made_up.saas", id="a child of a key that does not exist"),
      pytest.param("expense.software.saas.annual", id="a grandchild"),
      pytest.param("expense.made_up", id="an unknown top-level key"),
      pytest.param("expense_software", id="a transaction category"),
      pytest.param("Expense.Software.SaaS", id="a key in the wrong case"),
      pytest.param("expense.software.", id="a trailing dot"),
      pytest.param("", id="an empty string"),
    ],
  )
  def test_refuses(self, value: str) -> None:
    assert is_business_event_category(value) is False

  @pytest.mark.parametrize("value", [None, 42, {}, ["expense.software"]])
  def test_refuses_what_is_not_a_string(self, value: Any) -> None:
    assert is_business_event_category(value) is False
