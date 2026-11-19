"""Tax services. Stubs for the parts other modules need before tax is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub


def suggest_category(description: str) -> str | None:
  """src/lib/tax/expense-warnings.ts suggestCategory: the transaction category a description's keywords point at (the
  first of its case-insensitive patterns that matches: software, equipment, travel, marketing, professional services,
  education, office, bank fees, card fees, currency exchange), else None. Stub (PLAN 4.10) for banking.api.02
  (category-suggestions.ts getSuggestedCategories)."""
  raise PortStub("src/lib/tax/expense-warnings.ts:suggestCategory")
