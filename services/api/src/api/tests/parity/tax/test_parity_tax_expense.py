"""The keyword categories and category names against Accounted, recorded by docs/port/tools/parity/record_tax_expense.py:
every keyword, pairs of them, and every character Python's IGNORECASE takes for one of their letters."""

from typing import Any

from api.tax.expense_warnings import MEAL_PATTERN, get_category_display_name, keyword_test
from api.tax.service import suggest_category


def test_the_keywords(parity_fixture: Any) -> None:
  is_meal = keyword_test(MEAL_PATTERN)
  cases = parity_fixture("tax/expense_keywords.expected.json.gz").cases
  assert [[suggest_category(*case.args), is_meal(*case.args)] for case in cases] == [case.result for case in cases]
  assert len({case.result[0] for case in cases}) == 11


def test_the_display_names(parity_fixture: Any) -> None:
  cases = parity_fixture("tax/expense_display_names.expected.json.gz").cases
  assert len(cases) == 18
  for case in cases:
    assert get_category_display_name(*case.args) == case.result
