"""An asset's carrying amount at the end of a day, from the register: what the balance sheet holds for it, for the comparison
with its tax value (K3 29.14). src/lib/bokslut/assets/carrying-amount.ts and register-carrying-amounts.ts.

A plain asset: cost less its opening accumulated depreciation, the planenlig avskrivning posted for years ending on or before
the day, and its net write-down through the day.

A component asset: the sum over the components on the books that day (acquired on or before it, not derecognised by it) of
cost less opening, the component's own posted charges and its net write-down. The asset-level schedule totals are not read for
it: what was charged per component is in the splits, a replaced component took its accumulated depreciation off the books when
it was derecognised, and a K3 transition split carries the history before it in the components' openings (K3 35.18).
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.closing.asset_component_history import load_component_splits, posted_by_component
from api.closing.asset_write_downs import written_down_by_key
from api.closing.component_depreciation import components_of, has_components
from api.money import round_ore

_ZERO = Decimal(0)


def carrying_amount_at(asset: Mapping[str, Any], day: str, *, posted: Decimal, by_component: Mapping[str, Decimal]) -> Decimal:
  """`posted`: the planenlig avskrivning posted on the asset for years ending on or before the day; `by_component`:
  the same schedules' split per component (depreciation_schedule_components)."""
  written_down = written_down_by_key(asset, through=day)
  if not has_components(asset):
    cost, opening = round_ore(asset["acquisition_cost"] or 0), round_ore(asset["opening_accumulated_depreciation"] or 0)
    return round_ore(cost - opening - posted - written_down.get(asset["id"], _ZERO))
  carrying = _ZERO
  for component in components_of(asset):
    if component.acquisition_date > day or (component.derecognised_at is not None and component.derecognised_at <= day):
      continue
    opening = component.opening.amount if component.opening else _ZERO
    charged = by_component.get(component.id, _ZERO)
    carrying = round_ore(carrying + component.cost - opening - charged - written_down.get(component.id, _ZERO))
  return carrying


async def load_carrying_amounts_at(session: AsyncSession, company_id: UUID, assets: Sequence[Mapping[str, Any]], day: str) -> dict[str, Decimal]:
  """carrying_amount_at of each asset given, by asset id. One read of their posted history, none when there are none."""
  if not assets:
    return {}
  schedules = [
    row for row in await repository.posted_schedules_of_assets(session, company_id, [UUID(asset["id"]) for asset in assets]) if row["period_end"] <= day
  ]
  posted: dict[str, Decimal] = {}
  for row in schedules:
    posted[row["asset_id"]] = round_ore(posted.get(row["asset_id"], _ZERO) + row["planned_depreciation"])
  per_component = {asset["id"] for asset in assets if has_components(asset)}
  split_ids = {row["id"] for row in schedules if row["asset_id"] in per_component}
  by_component = posted_by_component(await load_component_splits(session, company_id, split_ids), split_ids) if split_ids else {}
  return {asset["id"]: carrying_amount_at(asset, day, posted=posted.get(asset["id"], _ZERO), by_component=by_component) for asset in assets}
