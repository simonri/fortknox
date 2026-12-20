"""A person's purchase category for an inbox item is final (src/lib/categories/purchase-category-override.ts,
purchasing.api.07).

Stub for documents.api.05 (person-corrections.ts keepPersonChoices, stubs/documents.csv). A behaving stub, the TS body
of keepPersonPurchaseCategory: it is pure, and every write that replaces a reading carries the person's choice through
it, so a raise would fail the extraction where the TS kept the choice. purchasing.api.07 ports the module whole
(StoredPurchaseCategory, readPurchaseCategoryOverride) and replaces this file.
"""

from typing import Any


def _is_person_choice(value: Any) -> bool:
  return isinstance(value, dict) and value.get("source") == "person" and isinstance(value.get("code"), str)


def keep_person_purchase_category(previous: Any, next_: dict[str, Any]) -> dict[str, Any]:
  """The replacement reading with the previous reading's person choice carried over. A replacement that names
  purchaseCategory itself (set, or null to clear) is the caller's explicit word and wins; a choice that is not a
  person's is not carried. Pure."""
  if "purchaseCategory" in next_:
    return next_
  stored = previous.get("purchaseCategory") if isinstance(previous, dict) else None
  if not _is_person_choice(stored):
    return next_
  return {**next_, "purchaseCategory": stored}
