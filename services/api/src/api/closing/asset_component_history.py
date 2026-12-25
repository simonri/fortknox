"""The posted per-component history of the asset register: what each component was charged in each posted planenlig
avskrivning (depreciation_schedule_components, written by commit_asset_depreciation and commit_asset_disposal in the
voucher transaction). src/lib/bokslut/assets/component-history.ts."""

from collections.abc import Iterable, Set
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.money import round_ore


@dataclass(frozen=True)
class ComponentSplit:
  schedule_id: str
  component_id: str
  amount: Decimal


async def load_component_splits(session: AsyncSession, company_id: UUID, schedule_ids: Iterable[str]) -> list[ComponentSplit]:
  """The split rows of the given (posted) schedules."""
  try:
    rows = await repository.depreciation_schedule_splits(session, company_id, [UUID(schedule_id) for schedule_id in schedule_ids])
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load the component split: {error}") from error
  return [ComponentSplit(str(schedule_id), str(component_id), amount) for schedule_id, component_id, amount in rows]


def posted_by_component(splits: Iterable[ComponentSplit], schedule_ids: Set[str]) -> dict[str, Decimal]:
  """Sum per component of the split rows of the given schedules."""
  sums: dict[str, Decimal] = {}
  for row in splits:
    if row.schedule_id in schedule_ids:
      sums[row.component_id] = round_ore(sums.get(row.component_id, Decimal(0)) + row.amount)
  return sums
