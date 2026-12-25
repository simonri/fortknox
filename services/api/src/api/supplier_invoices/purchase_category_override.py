"""A person's purchase category for an inbox item is final (port of src/lib/categories/purchase-category-override.ts,
ported early by purchasing.delta.06): it is stored on the reading (invoice_inbox_items.extracted_data.purchaseCategory)
and must survive every write that replaces the reading wholesale, an agent's own extraction, a "Tolka om" retry and the
deferred first extraction alike. Merging writes keep it by spreading the reading; replacing writes pass their new reading
through keep_person_purchase_category (with a person's corrected fields: api.documents.person_corrections).
"""

from typing import Any

from api.supplier_invoices.purchase_categories import PurchaseCategoryCode, is_purchase_category_code


def _is_person_choice(value: Any) -> bool:
  return isinstance(value, dict) and value.get("source") == "person" and isinstance(value.get("code"), str)


def read_purchase_category_override(extracted: Any) -> PurchaseCategoryCode | None:
  """The person's choice stored on a reading, when it names a code of the taxonomy."""
  stored = extracted.get("purchaseCategory") if isinstance(extracted, dict) else None
  if not _is_person_choice(stored):
    return None
  code = stored["code"]
  return code if is_purchase_category_code(code) else None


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
