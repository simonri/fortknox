"""What identifies a building or a vehicle in the register, BFNAR 2013:2 punkt 4.5 (src/lib/bokslut/assets/identification.ts).

Stubs (PLAN 4.10) for PATCH /assets/{id}/identification and GET /assets/car-benefits (assets.api.02); closing.api.11
ports the file. The schema is a value stub (RULINGS ruling 1), pinned by
tests/parity/assets/test_parity_asset_values.py. Both functions answer an OperationOutcome
(api.bookkeeping.fiscal_year_service): COMMITMENTS_UNAVAILABLE outside the Bolaget rollout.
"""

from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import ZMoney, ZodModel, ZString, gte, lte, max_len, trim, uuid

_FILE = "src/lib/bokslut/assets/identification.ts:"


class AssetIdentificationSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  fastighetsbeteckning: Annotated[ZString, trim(), max_len(120)] | None = None
  taxeringsvarde: Annotated[ZMoney, gte(0), lte(100_000_000_000)] | None = None
  registration_number: Annotated[ZString, trim(), max_len(20)] | None = None
  employee_benefit_id: Annotated[ZString, uuid()] | None = None


async def update_asset_identification(session: AsyncSession, company_id: UUID, asset_id: str, input_: dict[str, Any]) -> Any:
  """Data: {asset_id, fastighetsbeteckning, taxeringsvarde, registration_number, employee_benefit_id}. A key absent
  from `input_` leaves its column alone."""
  raise PortStub(_FILE + "updateAssetIdentification")


async def list_car_benefits(session: AsyncSession, company_id: UUID) -> Any:
  """Data: {benefits: [{employee_benefit_id, description, employee_name, valid_from, valid_to}]}."""
  raise PortStub(_FILE + "listCarBenefits")
