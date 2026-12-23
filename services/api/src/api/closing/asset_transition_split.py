"""A plain asset split on components at the transition to K3, 35.18 (src/lib/bokslut/assets/transition-split-service.ts).

Stub (PLAN 4.10) for PUT /assets/{id}/transition-split (assets.api.02); closing.api.11 ports the file. The schema is a
value stub (RULINGS ruling 1), pinned by tests/parity/assets/test_parity_asset_values.py.
"""

from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import ZInt, ZMoney, ZodModel, ZString, gt, gte, lte, max_len, min_len, trim


class TransitionSplitComponentSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  carrying_amount: Annotated[ZMoney, gte(0), lte(1_000_000_000_000)]
  useful_life_months: Annotated[ZInt, gt(0), lte(1200)] | None
  salvage_value: Annotated[ZMoney, gte(0), lte(1_000_000_000_000)] = 0


class TransitionSplitSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  components: Annotated[list[TransitionSplitComponentSchema], max_len(20)]


async def split_asset_at_transition(
  session: AsyncSession, company_id: UUID, asset_id: str, request: dict[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
  """Answers the asset (a TransitionSplitPlan on dry_run); an empty component list undoes the split."""
  raise PortStub("src/lib/bokslut/assets/transition-split-service.ts:splitAssetAtTransition")
