"""Transaction categories by description keyword, and their display names (port of src/lib/tax/expense-warnings.ts)."""

import re
from collections.abc import Callable

# The TS regexes are `/.../i` without `/u`, which folds a character only onto one with the same upper case and never a
# non-ASCII one onto an ASCII one. IGNORECASE also takes these for s, k, å and i; blanked, they match nothing.
_FOLDED_BY_PYTHON_ONLY = str.maketrans(dict.fromkeys("\u017f\u212a\u212b\u0130\u0131", "\0"))


def keyword_test(source: str) -> Callable[[str], bool]:
  """`/source/i.test` for an alternation of plain words."""
  pattern = re.compile(source, re.IGNORECASE)
  return lambda text: pattern.search(text.translate(_FOLDED_BY_PYTHON_ONLY)) is not None


MEAL_PATTERN = "restaurang|lunch|middag|dinner|café|fika"
"""Meal/representation keyword pattern (the source keyword_test takes): the base heuristic of channel intake's
representation question (the WhatsApp trigger extends it with venue words)."""

_CATEGORY_TESTS = tuple(
  (keyword_test(source), category)
  for source, category in (
    ("spotify|netflix|adobe|software|app store", "expense_software"),
    ("kamera|camera|ljud|mikrofon|ring light|studio", "expense_equipment"),
    ("flyg|tåg|hotel|taxi|uber", "expense_travel"),
    ("facebook ads|google ads|instagram|marknadsföring|marketing", "expense_marketing"),
    ("revisor|advokat|konsult|accountant|lawyer", "expense_professional_services"),
    ("kurs|utbildning|course|workshop", "expense_education"),
    ("kontor|office|skriv|hyra", "expense_office"),
    ("bankavgift|bankfee|monthly fee|kontoavgift|serviceavgift", "expense_bank_fees"),
    ("kortavgift|card fee|annual fee", "expense_card_fees"),
    ("valutaväxling|currency|exchange|FX fee", "expense_currency_exchange"),
  )
)


def suggest_category(description: str) -> str | None:
  """The category the description's keywords point at: the first test that passes."""
  return next((category for matches, category in _CATEGORY_TESTS if matches(description)), None)


_DISPLAY_NAMES = {
  "income_services": "Tjänster",
  "income_products": "Produkter",
  "income_other": "Övriga intäkter",
  "expense_equipment": "Utrustning",
  "expense_software": "Programvara",
  "expense_travel": "Resor",
  "expense_office": "Kontor",
  "expense_marketing": "Marknadsföring",
  "expense_professional_services": "Konsulter",
  "expense_education": "Utbildning",
  "expense_bank_fees": "Bankavgift",
  "expense_card_fees": "Kortavgift",
  "expense_currency_exchange": "Valutaväxling",
  "expense_other": "Övriga kostnader",
  "private": "Privat",
  "uncategorized": "Ej bokförd",
}


def get_category_display_name(category: str) -> str:
  return _DISPLAY_NAMES.get(category, category)
