"""Business event categories (port of src/lib/posting/categories.ts, bookkeeping.api.18): a closed, add-only list of
neutral keys saying what the money was for without naming a BAS account. Sweden-only keys carry the se. prefix. Keys
are never renamed or removed (events are kept seven years, BFL 7 kap.).

A key has children: the inbox's purchase categories (purchase_categories.py), '<key>.<item>' such as
expense.software.saas. An event stores the finest key its producer knows, a key of this list or a known child of one
(is_business_event_category), and its key here is the child without its last segment.
"""

import re
from dataclasses import dataclass
from typing import Any

from api.supplier_invoices.purchase_categories import is_purchase_category_code, port_category_for


@dataclass(frozen=True, slots=True)
class BusinessEventCategoryDefinition:
  key: str
  # English name, for docs and agents.
  label: str
  # The transaction categories that book under this key.
  transaction_categories: tuple[str, ...] = ()
  # The booking template families filed under this key.
  template_groups: tuple[str, ...] = ()


_C = BusinessEventCategoryDefinition

BUSINESS_EVENT_CATEGORIES: tuple[BusinessEventCategoryDefinition, ...] = (
  _C("income.services", "Income from services", transaction_categories=("income_services",)),
  _C("income.products", "Income from products", transaction_categories=("income_products",)),
  _C("income.other", "Other income", transaction_categories=("income_other",)),
  _C("income.sales", "Sales, grants and other revenue", template_groups=("revenue",)),
  _C("expense.equipment", "Equipment", transaction_categories=("expense_equipment",), template_groups=("equipment",)),
  _C("expense.software", "Software and IT services", transaction_categories=("expense_software",), template_groups=("it_software",)),
  _C("expense.travel", "Travel", transaction_categories=("expense_travel",), template_groups=("travel",)),
  _C("expense.office", "Office supplies and postage", transaction_categories=("expense_office",), template_groups=("office_supplies",)),
  _C("expense.marketing", "Marketing", transaction_categories=("expense_marketing",), template_groups=("marketing",)),
  _C(
    "expense.professional_services",
    "Professional services",
    transaction_categories=("expense_professional_services",),
    template_groups=("professional_services",),
  ),
  _C("expense.education", "Education and literature", transaction_categories=("expense_education",), template_groups=("education",)),
  _C("expense.representation", "Representation", transaction_categories=("expense_representation",), template_groups=("representation",)),
  _C("expense.consumables", "Consumables", transaction_categories=("expense_consumables",)),
  _C("expense.vehicle", "Vehicle", transaction_categories=("expense_vehicle",), template_groups=("vehicle",)),
  _C("expense.telecom", "Telephone and internet", transaction_categories=("expense_telecom",), template_groups=("telecom",)),
  _C("expense.bank_fees", "Bank fees", transaction_categories=("expense_bank_fees",)),
  _C("expense.card_fees", "Card and payment fees", transaction_categories=("expense_card_fees",)),
  _C("expense.currency_exchange", "Currency exchange costs", transaction_categories=("expense_currency_exchange",)),
  _C("expense.other", "Other expenses", transaction_categories=("expense_other",)),
  _C("expense.premises", "Premises", template_groups=("premises",)),
  _C("expense.goods", "Goods and materials", template_groups=("goods",)),
  _C("expense.insurance", "Insurance", template_groups=("insurance",)),
  _C("expense.personnel", "Personnel", template_groups=("personnel",)),
  _C("finance.banking", "Bank fees, interest and currency results", template_groups=("bank_finance",)),
  _C("finance.other", "Loans, securities and balance transfers", template_groups=("financial",)),
  _C("owner.transfer", "Money between the business and its owners", transaction_categories=("private",), template_groups=("private_transfers",)),
  _C("se.tax.settlement", "Skattekonto and VAT settlement", template_groups=("tax",)),
  _C("se.closing.appropriations", "Year-end appropriations", template_groups=("closing",)),
  # No transaction category or template family of its own: the inbox's children (expense.fees.memberships and its
  # siblings) are what carry it.
  _C("expense.fees", "Fees, royalties and memberships"),
)

# The shape business_events_category_check enforces.
BUSINESS_EVENT_CATEGORY_PATTERN = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*\Z")

_KEYS = frozenset(c.key for c in BUSINESS_EVENT_CATEGORIES)
_BY_TRANSACTION_CATEGORY = {t: c.key for c in BUSINESS_EVENT_CATEGORIES for t in c.transaction_categories}
_BY_TEMPLATE_GROUP = {g: c.key for c in BUSINESS_EVENT_CATEGORIES for g in c.template_groups}


def is_business_event_category(value: Any) -> bool:
  """isBusinessEventCategory: a key of the closed list, or a purchase code of the current list whose parent is a key
  here. An unknown child, or a known item under another parent (expense.travel.saas), is refused."""
  if not isinstance(value, str):
    return False
  return value in _KEYS or (is_purchase_category_code(value) and port_category_for(value) in _KEYS)


def category_for_transaction_category(category: str | None) -> str | None:
  """categoryForTransactionCategory: the key a transaction category books under; None for 'uncategorized' (no business
  meaning yet)."""
  return _BY_TRANSACTION_CATEGORY.get(category) if category else None


def category_for_template_group(group: str | None) -> str | None:
  """categoryForTemplateGroup: the key a booking template family is filed under."""
  return _BY_TEMPLATE_GROUP.get(group) if group else None
