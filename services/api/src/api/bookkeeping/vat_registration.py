"""VAT registration and the moms a booking carries (port of lib/bookkeeping/vat-registration.ts: VatRegistration,
NO_VAT_TREATMENT, isNotVatRegistered and vatTreatmentForRegistration ported early by bookkeeping.api.03 for the booking
templates; sellerVatIsCost, foldSellerVatIntoCost and sellerVatAsCostNote by bookkeeping.api.09; isRateBearing and
readVatRegistration by bookkeeping.delta.19 for the counterparty templates).

Icke momsregistrerad verksamhet has no deduction right for input VAT (avdragsrätt, 13 kap. ML 2023:200) and charges
no output VAT, so a bank transaction booked for such a company carries no moms line: input VAT on 2641 could never be
reclaimed and output VAT on 26xx would never be declared. Reverse charge stays allowed: self-assessment is a separate
obligation from deduction.

The seam is the VAT treatment itself. Every mapping-result builder (category, static template, counterparty
template, DB mapping rule) resolves its treatment through vat_treatment_for_registration before it emits lines, so a
non-registered company books exactly the lines it would for an exempt supply. Callers pass
company_settings.vat_registered as they loaded it; only an explicit False changes anything, so a caller that does
not load the flag (None) books exactly as before.
"""

from collections.abc import Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_number
from api.money import round_ore_double

type VatRegistration = bool | None

NO_VAT_TREATMENT: Literal["exempt"] = "exempt"
"""The treatment a rate-bearing booking resolves to for a non-registered company."""

_RATE_BEARING = frozenset({"standard_25", "reduced_12", "reduced_6"})


def is_rate_bearing(treatment: Any) -> bool:
  """isRateBearing: whether a treatment carries Swedish moms at a rate of its own."""
  return isinstance(treatment, str) and treatment in _RATE_BEARING


def is_not_vat_registered(vat_registered: Any) -> bool:
  """Only an explicit False (`=== false`)."""
  return vat_registered is False


def vat_treatment_for_registration[T](treatment: T, vat_registered: Any) -> T | Literal["exempt"]:
  """The treatment a booking uses given the company's VAT registration: a rate-bearing treatment becomes exempt for a
  non-registered company; every other treatment (reverse charge, export, exempt, none) passes through, as does
  everything for a registered company."""
  if not is_not_vat_registered(vat_registered):
    return treatment
  return NO_VAT_TREATMENT if is_rate_bearing(treatment) else treatment


def seller_vat_is_cost(vat_registered: Any, reverse_charge: bool) -> bool:
  """The supplier-invoice half of the rule (the inbox tool, its commit executor, the inbox convert): the moms a seller
  charged a non-registered company can never be reclaimed, so it is part of what the purchase cost and the company
  still owes the seller all of it. True when the company is not registered and the invoice is not reverse charge. An
  exempt or export label does not change the answer."""
  return is_not_vat_registered(vat_registered) and not reverse_charge


class SellerVatLine(TypedDict):
  """The supplier-invoice line fields fold_seller_vat_into_cost reads and rewrites (TS numbers)."""

  line_total: float
  unit_price: float
  vat_rate: float
  vat_amount: float


class FoldedSellerVat(TypedDict):
  lines: list[dict[str, Any]]
  sellerVat: float


def fold_seller_vat_into_cost(lines: Sequence[dict[str, Any]]) -> FoldedSellerVat:
  """Book each line's seller moms as cost, for an invoice where seller_vat_is_cost holds: vat_amount is added to
  line_total, the unit price scales with it, and the line carries vat_rate 0 and vat_amount 0. The registration
  verifikat then debits the gross on the cost account, books nothing on 2641 and credits 2440 with the same payable a
  registered company would owe. A line with neither rate nor amount is returned as the same object. `sellerVat` is
  the moms moved, for a preview to name. The math is the TS's doubles with roundOre."""
  folded: list[dict[str, Any]] = []
  for line in lines:
    if line["vat_rate"] == 0 and line["vat_amount"] == 0:
      folded.append(line)
      continue
    gross = round_ore_double(line["line_total"] + line["vat_amount"])
    unit_price = line["unit_price"] if line["line_total"] == 0 else round_ore_double(line["unit_price"] * (gross / line["line_total"]))
    folded.append({**line, "line_total": gross, "unit_price": unit_price, "vat_rate": 0, "vat_amount": 0})
  total: float = 0
  for line in lines:
    total = total + line["vat_amount"]
  return {"lines": folded, "sellerVat": round_ore_double(total)}


def seller_vat_as_cost_note(seller_vat: float, payable: float) -> str:
  """What a preview says about a fold: the moms it moved and the payable left on 2440."""
  moved = f"the seller's VAT {js_number(seller_vat)} is added to the cost lines" if seller_vat != 0 else "the lines carry no seller VAT"
  return (
    "The company is not VAT-registered, so it has no avdragsrätt for ingående moms (13 kap. ML 2023:200): "
    + moved
    + f", nothing is booked on 2641, and 2440 is credited with {js_number(payable)}."
  )


async def read_vat_registration(session: AsyncSession, company_id: UUID | str) -> bool | None:
  """readVatRegistration: the company's company_settings.vat_registered, for a path that has no settings row of its own
  (learning from a bank link, unlearning on a storno). A failed read is None: the caller then decides as one that does
  not load the flag."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text("SELECT vat_registered FROM company_settings WHERE company_id = :c"), {"c": str(company_id)})).first()
  except SQLAlchemyError:
    return None
  return None if row is None else row[0]
