"""What identifies a building or a vehicle in the register (BFNAR 2013:2 punkt 4.5, identifieringsuppgifter;
src/lib/bokslut/assets/identification.ts): a building's fastighetsbeteckning and its latest taxeringsvärde, a vehicle's
registration number and the bilförmån (employee_benefits) it is used for.

Registered beside the depreciation basis and never part of it, so it stays editable after depreciation and disposal.
Behind the Bolaget rollout (BOLAGET_COMPANY_IDS)."""

from collections.abc import Mapping
from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE
from api.closing import repository
from api.common.switches.commitments_switch import commitments_enabled_for
from api.common.zod import ZMoney, ZodModel, ZString, gte, lte, max_len, trim, uuid
from api.money import round_ore


class AssetIdentificationSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  fastighetsbeteckning: Annotated[ZString, trim(), max_len(120)] | None = None
  taxeringsvarde: Annotated[ZMoney, gte(0), lte(100_000_000_000)] | None = None
  registration_number: Annotated[ZString, trim(), max_len(20)] | None = None
  employee_benefit_id: Annotated[ZString, uuid()] | None = None


def identification_fields_for(category: str) -> tuple[str, ...]:
  """The fields a category may carry; the others may only be cleared."""
  match category:
    case "building":
      return "fastighetsbeteckning", "taxeringsvarde"
    case "vehicle":
      return "registration_number", "employee_benefit_id"
    case _:
      return ()


def _refused(code: str, details: dict[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


def _column(field: str, value: Any) -> Any:
  """The value as it is stored: a blank text clears the column."""
  if value is None or value == "":
    return None
  match field:
    case "taxeringsvarde":
      return round_ore(value)
    case "registration_number":
      return value.upper()
    case "employee_benefit_id":
      return UUID(value)
    case _:
      return value


async def update_asset_identification(session: AsyncSession, company_id: UUID, asset_id: str, input_: Mapping[str, Any]) -> OperationOutcome:
  """Data: {asset_id, fastighetsbeteckning, taxeringsvarde, registration_number, employee_benefit_id}. A key absent
  from `input_` (AssetIdentificationSchema's parse output) leaves its column alone."""
  if not commitments_enabled_for(str(company_id)):
    return _refused("COMMITMENTS_UNAVAILABLE")
  asset = await repository.asset_identification(session, company_id, UUID(asset_id))
  if asset is None:
    return _refused("ASSET_NOT_FOUND")
  allowed = identification_fields_for(asset["category"])
  offending = [field for field, value in input_.items() if value not in (None, "") and field not in allowed]
  if offending:
    return _refused("ASSET_IDENTIFICATION_INVALID", {"fields": offending})

  benefit_id = input_.get("employee_benefit_id")
  if benefit_id and not await repository.is_car_benefit(session, company_id, UUID(benefit_id)):
    return _refused("COMMITMENTS_REFERENCE_NOT_FOUND", {"field": "employee_benefit_id"})

  if not await repository.update_asset(session, company_id, UUID(asset_id), {field: _column(field, value) for field, value in input_.items()}):
    raise RuntimeError(SINGLE_ROW_MESSAGE)
  saved = await repository.asset_identification(session, company_id, UUID(asset_id))
  assert saved is not None
  del saved["category"]
  return OperationOutcome(ok=True, data=saved)


async def list_car_benefits(session: AsyncSession, company_id: UUID) -> OperationOutcome:
  """The company's bilförmåner a vehicle can be linked to. Data: {benefits: [{employee_benefit_id, description,
  employee_name, valid_from, valid_to}]}."""
  if not commitments_enabled_for(str(company_id)):
    return _refused("COMMITMENTS_UNAVAILABLE")
  return OperationOutcome(ok=True, data={"benefits": await repository.car_benefits(session, company_id)})
