"""What a purchase was for, as the Inkorg's one click asks it (lib/categories/purchase-categories.ts,
purchasing.api.07).

Typed stub: the codes lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv), and the two readers of a code the posting port's categories need (bookkeeping.api.18,
stubs/bookkeeping.csv).
"""

from typing import Any, Literal, TypeGuard, get_args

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

# PURCHASE_CATEGORY_VERSION: bumped when codes are added or deprecated.
PURCHASE_CATEGORY_VERSION = "pc-2026-10"

PURCHASE_CATEGORY_CODES: tuple[PurchaseCategoryCode, ...] = get_args(PurchaseCategoryCode.__value__)


def port_category_for(code: PurchaseCategoryCode) -> str:
  """portCategoryFor: the port key a code is a child of, its first two segments (expense.software.saas ->
  expense.software)."""
  return code[: code.rindex(".")]


def is_purchase_category_code(value: Any) -> TypeGuard[PurchaseCategoryCode]:
  """isPurchaseCategoryCode: a code of the current version."""
  return isinstance(value, str) and value in PURCHASE_CATEGORY_CODES
