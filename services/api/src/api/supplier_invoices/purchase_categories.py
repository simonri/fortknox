"""Purchase categories (port of src/lib/categories/purchase-categories.ts): WHAT was bought ("software subscription",
"office furniture"), as opposed to the account, which says how it was booked. The two differ: a subscription can sit on
5420 or 6540, and 5410 holds computers, furniture and tools alike.

One list with the posting port's business-event categories (api.bookkeeping.posting_categories): the port's keys are the
top level, and these codes are their children. A code is '<port key>.<item>' (expense.software.saas under
expense.software), so its parent is always its first two segments (port_category_for). A business event stores the finest
key it knows: the purchase code when the inbox has one, else the port key (the port accepts both,
is_business_event_category), and a reader of either gets the port key back by dropping the item.

Codes are stable, dotted, English identifiers that never change meaning and are never reused, since events are kept seven
years. A code that has to go is deprecated, not deleted, and a change of meaning is a new code under a new
PURCHASE_CATEGORY_VERSION. A parent is always an existing port key; this module never invents one. It is country-neutral:
which accounts a category is typically booked on is jurisdiction knowledge and lives in the country pack (Sweden:
api.accounts.bas_data.purchase_category_accounts), never here.

Display names are i18n keys under the purchaseCategories namespace of apps/web/src/messages/{sv,en}.json: groups.<port
key> and categories.<code> (nested on the dots); server code reads them from purchase_category_names.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard, cast, get_args

type PurchaseCategoryGroup = Literal[
  "expense.software",
  "expense.telecom",
  "expense.office",
  "expense.premises",
  "expense.equipment",
  "expense.consumables",
  "expense.vehicle",
  "expense.travel",
  "expense.representation",
  "expense.marketing",
  "expense.professional_services",
  "expense.goods",
  "expense.personnel",
  "expense.education",
  "expense.insurance",
  "expense.bank_fees",
  "expense.card_fees",
  "expense.fees",
]

type PurchaseCategoryCode = Literal[
  "expense.software.saas",
  "expense.software.licence",
  "expense.software.cloud_hosting",
  "expense.software.domains",
  "expense.software.services",
  "expense.telecom.mobile",
  "expense.telecom.landline",
  "expense.telecom.internet",
  "expense.office.supplies",
  "expense.office.printing",
  "expense.office.postage",
  "expense.premises.rent",
  "expense.premises.electricity",
  "expense.premises.heating",
  "expense.premises.water",
  "expense.premises.cleaning",
  "expense.premises.repairs",
  "expense.premises.alarm",
  "expense.equipment.hardware",
  "expense.equipment.furniture",
  "expense.equipment.tools",
  "expense.equipment.machinery",
  "expense.equipment.rental",
  "expense.equipment.repairs",
  "expense.consumables.operating_supplies",
  "expense.vehicle.fuel",
  "expense.vehicle.parking",
  "expense.vehicle.repairs",
  "expense.vehicle.leasing",
  "expense.vehicle.insurance_tax",
  "expense.vehicle.congestion_tax",
  "expense.vehicle.accessories",
  "expense.travel.flight",
  "expense.travel.train",
  "expense.travel.taxi",
  "expense.travel.hotel",
  "expense.travel.car_rental",
  "expense.travel.meals",
  "expense.travel.other",
  "expense.representation.client",
  "expense.representation.staff",
  "expense.marketing.ads",
  "expense.marketing.print",
  "expense.marketing.events",
  "expense.marketing.gifts",
  "expense.marketing.sponsorship",
  "expense.marketing.agency",
  "expense.professional_services.accounting",
  "expense.professional_services.audit",
  "expense.professional_services.legal",
  "expense.professional_services.tax_advice",
  "expense.professional_services.consulting",
  "expense.professional_services.technical",
  "expense.professional_services.staffing",
  "expense.goods.resale",
  "expense.goods.materials",
  "expense.goods.subcontracting",
  "expense.goods.packaging",
  "expense.goods.freight",
  "expense.goods.customs",
  "expense.personnel.health",
  "expense.personnel.wellness",
  "expense.personnel.recruitment",
  "expense.personnel.workwear",
  "expense.personnel.gifts",
  "expense.personnel.refreshments",
  "expense.education.training",
  "expense.education.literature",
  "expense.insurance.business",
  "expense.insurance.credit",
  "expense.insurance.deductible",
  "expense.bank_fees.fees",
  "expense.bank_fees.factoring",
  "expense.card_fees.payment_fees",
  "expense.fees.authorities",
  "expense.fees.memberships",
  "expense.fees.collection",
  "expense.fees.royalties",
  "expense.fees.patents_trademarks",
]

PURCHASE_CATEGORY_VERSION = "pc-2026-10"
"""Version of the code list. Bump when codes are added or deprecated."""

PURCHASE_CATEGORY_I18N_NAMESPACE = "purchaseCategories"
"""The i18n namespace holding group and category names."""

PURCHASE_CATEGORY_GROUPS: tuple[PurchaseCategoryGroup, ...] = get_args(PurchaseCategoryGroup.__value__)
"""The port keys the categories are children of, in display order: the inbox's groups."""

PURCHASE_CATEGORY_CODES: tuple[PurchaseCategoryCode, ...] = get_args(PurchaseCategoryCode.__value__)
"""Every code of the version, parent by parent in display order."""


@dataclass(frozen=True, slots=True)
class PurchaseCategory:
  code: PurchaseCategoryCode
  # The parent port key (port_category_for).
  group: PurchaseCategoryGroup
  # Key under the purchaseCategories namespace.
  name_key: str


def purchase_category_group_name_key(group: PurchaseCategoryGroup) -> str:
  """The i18n key of a group's name under the purchaseCategories namespace."""
  return f"groups.{group}"


def purchase_category_name_key(code: PurchaseCategoryCode) -> str:
  """The i18n key of a category's name under the purchaseCategories namespace."""
  return f"categories.{code}"


def port_category_for(code: PurchaseCategoryCode) -> PurchaseCategoryGroup:
  """The port key a code is a child of, its first two segments (expense.software.saas -> expense.software): what a
  business event carrying the code reads as its top-level category."""
  return cast(PurchaseCategoryGroup, code[: code.rindex(".")])


PURCHASE_CATEGORIES: tuple[PurchaseCategory, ...] = tuple(
  PurchaseCategory(code, port_category_for(code), purchase_category_name_key(code)) for code in PURCHASE_CATEGORY_CODES
)
"""The categories in display order, with their group and name key."""

_BY_CODE: dict[str, PurchaseCategory] = {category.code: category for category in PURCHASE_CATEGORIES}


def is_purchase_category_code(value: Any) -> TypeGuard[PurchaseCategoryCode]:
  """A code of the current version."""
  return isinstance(value, str) and value in _BY_CODE


def get_purchase_category(code: str) -> PurchaseCategory | None:
  """The category of a code, or None for anything that is not one."""
  return _BY_CODE.get(code)


@dataclass(frozen=True, slots=True)
class PurchaseCategoryAccountPack:
  """A country pack's view of the taxonomy: which accounts a category is typically booked on, and the reverse. The
  reverse is a candidate list, not an answer: an account shared by several categories (5410 holds computers, furniture
  and tools) says only that it is one of them."""

  # ISO 3166-1 alpha-2 of the jurisdiction whose chart the accounts belong to.
  country: str
  # Typical accounts for a category, the usual one first. Empty when the chart has none.
  accounts_for: Callable[[PurchaseCategoryCode], Sequence[str]]
  # Every category typically booked on this account, in display order.
  categories_for: Callable[[str], Sequence[PurchaseCategoryCode]]
