"""Nedskrivning and its reversal, ÅRL 4 kap. 5 § and K3 27 (src/lib/bokslut/assets/value-adjustment-service.ts).

Stubs (PLAN 4.10) for POST /assets/{id}/value-adjustments (assets.api.02); closing.api.11 ports the file. `input_` is
the parsed api.closing.service.ValueAdjustmentSchema.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_FILE = "src/lib/bokslut/assets/value-adjustment-service.ts:"


async def preview_value_adjustment(session: AsyncSession, company_id: UUID, asset_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  """{asset, fiscal_period, kind, adjustment_date, recoverable_amount, carrying_amount_before, amount,
  carrying_amount_after, expense_account, accumulated_account, components (a component asset only), lines}
  (ValueAdjustmentPreview)."""
  raise PortStub(_FILE + "previewValueAdjustment")


async def post_value_adjustment(session: AsyncSession, company_id: UUID, user_id: UUID, asset_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  """{asset, entry, preview} (ValueAdjustmentResult)."""
  raise PortStub(_FILE + "postValueAdjustment")
