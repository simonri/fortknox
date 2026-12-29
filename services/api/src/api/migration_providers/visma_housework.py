"""eAccounting's ROT, RUT and grön teknik fields as the DTO's `householdDeduction` and `householdWork` (port of
src/lib/providers/visma/housework.ts, ported early by import_export.api.15 for the Visma mapper).

The fields come from Visma's published OpenAPI only: no live payload with a deduction has been seen, so every reader
degrades to "absent" rather than guessing."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final, Literal

from api.common.js_error import UNDEFINED, js_str
from api.migration_providers.amounts import read_number
from api.migration_providers.provider_dto import Dto, Raw, non_empty_string, stated
from api.money import Number, round_ore, to_double

type DeductionKind = Literal["rot", "rut", "gron_teknik"]

VISMA_WORK_COST_TYPES: Final[dict[int, str | None]] = {
  1: "BYGG",  # RotConstructionWork
  2: "EL",  # RotElectricalWork
  3: "GLAS_PLAT",  # RotGlassSheetMetalWork
  4: "MARK_DRAN",  # RotGroundWork
  5: "MURNING",  # RotBrickWork
  6: "MALNING",  # RotPaintDecorateWork
  7: "VVS",  # RotPlumbWork
  9: "STAD",  # RutCleanJobWork
  10: "KLAD",  # RutCareClothTextile
  12: "SNOSKOTTNING",  # RutSnowRemove
  13: "TRADGARD",  # RutGarden
  14: "BARNPASS",  # RutBabySitting
  # 15, 22 and 28 are matched on Visma's English enum names alone: confirm against the Swedish labels in Visma's UI before
  # relying on them.
  15: "PERSONLIG_OMS",  # RutOtherCare
  18: "FLYTT",  # RutRemovalServices
  19: "IT",  # RutITServices
  20: None,  # RotHeatPump
  21: None,  # RotHeatPump2
  22: "REPARATION",  # RutHomeAppliances
  23: None,  # RotSolarHeatingSystem
  24: None,  # RotWoodBoiler
  25: None,  # RotFuelBoiler
  26: "TVATT",  # RutLaundry
  27: "MOBLERING",  # RutFurnishing
  28: "TRANSPORT",  # RutGoodsTransport
  29: "TILLSYN",  # RutHomeSupervision
}
"""CustomerInvoiceRowApi.WorkCostType to Skatteverket's arbetstypskod: every value of Visma's enum except None (0). A null
is a work type the begäran schema (Begaran.xsd) has no element for, so the review list must ask which it belongs under."""

VISMA_GREEN_TECHNOLOGY_TYPES: Final[dict[int, str | None]] = {
  1: "INSTALLATION_SOLCELLER",  # SolarCellInstallation
  2: "INSTALLATION_LAGRING",  # ElectricEnergyStorageInstallation
  3: "INSTALLATION_LADDPUNKT",  # ElectricVehicleChargingPointInstallation
}
"""CustomerInvoiceRowApi.GreenTechnologyType to Skatteverket's installation type."""

_TAX_DEDUCTION_STATES: Final = {
  0: "open",  # None
  1: "open",  # ApplicableForDeductionExport
  2: "requested",  # ExportedToTaxAuthority
  3: "rejected",  # RejectedByTaxAuthority
}
"""CustomerInvoiceApi.TaxDeductionStatus to where the claim stands."""


def _lookup(table: Mapping[int, str | None], value: Number | None) -> Any:
  """UNDEFINED when the value is absent or None (0), so the row is not deduction work; None when the table does not know
  the value."""
  return table.get(value) if value else UNDEFINED  # type: ignore[call-overload]  # a Decimal hashes as its int


def visma_work_type(work_cost_type: Number | None) -> Any:
  """vismaWorkType: Skatteverket's arbetstypskod for a WorkCostType; None and UNDEFINED as _lookup answers them."""
  return _lookup(VISMA_WORK_COST_TYPES, work_cost_type)


def visma_green_technology_type(green_technology_type: Number | None) -> Any:
  """vismaGreenTechnologyType: Skatteverket's installation type for a GreenTechnologyType."""
  return _lookup(VISMA_GREEN_TECHNOLOGY_TYPES, green_technology_type)


def visma_deduction_kind(raw: Raw) -> DeductionKind | None:
  """vismaDeductionKind: RotReducedInvoicingType (0 Normal, 1 Rot, 2 Rut), else grön teknik when UsesGreenTechnology is set.
  None for an ordinary invoice."""
  invoicing_type = read_number(raw, ["RotReducedInvoicingType"])
  if invoicing_type == 1:
    return "rot"
  if invoicing_type == 2:
    return "rut"
  return "gron_teknik" if raw.get("UsesGreenTechnology") is True else None


def visma_household_deduction(raw: Raw) -> Dto | None:
  """vismaHouseholdDeduction: the invoice's deduction. The amount is RotReducedInvoicingAmount, or the buyers' shares summed
  when the header leaves it out; a deduction of nothing is no deduction."""
  kind = visma_deduction_kind(raw)
  if not kind:
    return None
  persons = raw.get("Persons")
  buyers = [
    stated(personnummer=non_empty_string(person.get("Ssn")), amount=read_number(person, ["Amount"]))
    for person in (persons if isinstance(persons, list) else [])
    if isinstance(person, dict)
  ]
  amount = read_number(raw, ["RotReducedInvoicingAmount"])
  amount = round_ore(sum(to_double(buyer.get("amount", Decimal(0))) for buyer in buyers) if amount is None else amount)
  if not amount > 0:
    return None
  property_type = read_number(raw, ["RotPropertyType"])
  property_ = stated(
    designation=non_empty_string(raw.get("RotReducedInvoicingPropertyName")),
    brfOrgNumber=non_empty_string(raw.get("RotReducedInvoicingOrgNumber")),
    type="apartment" if property_type == 1 else "property" if property_type == 2 else None,
  )
  status = read_number(raw, ["TaxDeductionStatus"])
  return {
    "kind": kind,
    "amount": amount,
    "buyers": buyers,
    **stated(property=property_ or None, providerState=None if status is None else _TAX_DEDUCTION_STATES.get(status)),  # type: ignore[call-overload]
  }


def visma_household_work(row: Raw, green_technology: bool) -> Dto | None:
  """vismaHouseholdWork: the deduction data of one invoice row, None when it is not deduction work. ROT and RUT rows are the
  ones Visma flags IsWorkCost with a WorkCostType; on a grön teknik invoice they are the rows with a GreenTechnologyType. A
  text row never is."""
  if row.get("IsTextRow") is True:
    return None
  provider_type = read_number(row, ["WorkCostType"])
  work_type = visma_work_type(provider_type) if row.get("IsWorkCost") is True else UNDEFINED
  if work_type is UNDEFINED and green_technology:
    provider_type = read_number(row, ["GreenTechnologyType"])
    work_type = visma_green_technology_type(provider_type)
  if work_type is UNDEFINED:
    return None
  return {
    "workType": work_type,
    "providerWorkType": js_str(provider_type),
    **stated(hours=read_number(row, ["WorkHours"]), materialCost=read_number(row, ["MaterialCosts"])),
  }
