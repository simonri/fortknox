"""The split of the register's assets at the transition to K3, BFNAR 2012:1 35.18
(src/lib/bokslut/assets/transition-split-service.ts), which Accounted tests through its route
(tests/assets/test_asset_transition_split_route.py) and its RPC (tests/integrity/test_pg_k3_transition.py)."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.service import K3TransitionBlockedError
from api.closing.asset_register import AssetComponentsInvalidError, AssetNotFoundError
from api.closing.asset_transition_split import list_transition_split_candidates, split_asset_at_transition
from api.tests.assets.pg_assets import run
from api.tests.fixtures.pg import scalar
from api.tests.integrity.test_pg_k3_transition import Company, company, depreciated_building, insert_asset, post_depreciation, start_transition
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TRANSITION = "2026-01-01"


def part(name: str, carrying: int, life: int | None) -> dict[str, Any]:
  return {"name": name, "carrying_amount": Decimal(carrying), "useful_life_months": life, "salvage_value": Decimal(0)}


SPLIT = {"components": [part("Stomme", 600_000, 1200), part("Tak", 180_000, 480), part("Mark", 100_000, None)]}
UNDO: dict[str, Any] = {"components": []}


def in_order(asset: dict[str, Any]) -> list[dict[str, Any]]:
  return sorted(asset["components"], key=lambda row: row["sort_order"])


async def refusal(session: AsyncSession, seed: Company, asset_id: UUID, request: dict[str, Any] = SPLIT) -> str:
  with pytest.raises(K3TransitionBlockedError) as refused:
    await split_asset_at_transition(session, seed.company_id, str(asset_id), request)
  reason: str = refused.value.reason
  return reason


async def candidates(session: AsyncSession, seed: Company) -> dict[str, dict[str, Any]]:
  return {row["asset_id"]: row for row in await list_transition_split_candidates(session, seed.company_id, TRANSITION)}


async def test_lists_the_tangible_assets_from_before_the_transition_with_where_each_stands(session: AsyncSession) -> None:
  seed = await company(session)
  assert await list_transition_split_candidates(session, seed.company_id, TRANSITION) == []
  plain = str(await depreciated_building(session, seed))
  later = str(await insert_asset(session, seed))
  await post_depreciation(session, seed, UUID(later), 12_000, seed.fiscal_period_id, date(2026, 12, 31), opening=(0, None))
  await insert_asset(session, seed, category="land")
  await insert_asset(session, seed, acquired=date(2026, 1, 1))
  gone = await insert_asset(session, seed)
  await run(session, "UPDATE assets SET disposed_at = '2026-05-01', disposed_proceeds = 0 WHERE id = :a", a=gone)
  listed = await candidates(session, seed)
  assert listed.keys() == {plain, later}
  assert listed[later]["status"] == "later_depreciation_posted"
  assert listed[plain] == {
    "asset_id": plain,
    "name": "Kontorshus",
    "category": "building",
    "acquisition_date": "2016-01-01",
    "status": "plain",
    "cost": 1_000_000,
    # 108 000 from before Accounted and 12 000 posted in 2025.
    "accumulated": 120_000,
    "carrying_amount": 880_000,
    "months_used": 120,
    "components": [],
  }


async def test_splits_the_asset_splits_it_again_and_undoes_it(session: AsyncSession) -> None:
  seed = await company(session)
  asset_id = await depreciated_building(session, seed)
  await start_transition(session, seed)

  planned = await split_asset_at_transition(session, seed.company_id, str(asset_id), SPLIT, dry_run=True)
  assert (planned["asset_id"], planned["transition_date"]) == (str(asset_id), TRANSITION)
  assert [row["opening_accumulated_depreciation"] for row in planned["components"]] == [Decimal("92307.69"), Decimal("27692.31"), 0]
  assert await scalar(session, "SELECT count(*) FROM asset_components WHERE asset_id = :a", a=asset_id) == 0

  asset = await split_asset_at_transition(session, seed.company_id, str(asset_id), SPLIT)
  assert [(row["name"], row["cost"]) for row in in_order(asset)] == [("Stomme", Decimal("692307.69")), ("Tak", Decimal("207692.31")), ("Mark", 100_000)]
  assert (asset["acquisition_cost"], asset["opening_accumulated_depreciation"]) == (1_000_000, 120_000)
  split = (await candidates(session, seed))[str(asset_id)]
  assert (split["status"], split["cost"], split["accumulated"], split["carrying_amount"]) == ("split", 1_000_000, 120_000, 880_000)
  by_name = {component["name"]: component for component in split["components"]}
  assert [by_name[component["name"]] for component in SPLIT["components"]] == SPLIT["components"]

  again = await split_asset_at_transition(session, seed.company_id, str(asset_id), {"components": [part("Stomme", 780_000, 1200), part("Tak", 100_000, 480)]})
  assert [row["name"] for row in in_order(again)] == ["Stomme", "Tak"]
  undone = await split_asset_at_transition(session, seed.company_id, str(asset_id), UNDO)
  assert (undone["components"], undone["opening_accumulated_depreciation"]) == ([], 108_000)


async def test_refuses_before_the_transition_is_started_and_an_unknown_asset(session: AsyncSession) -> None:
  seed = await company(session)
  asset_id = await depreciated_building(session, seed)
  assert await refusal(session, seed, asset_id) == "not_started"
  await start_transition(session, seed)
  with pytest.raises(AssetNotFoundError):
    await split_asset_at_transition(session, seed.company_id, str(uuid4()), SPLIT)


async def test_refuses_what_35_18_does_not_split(session: AsyncSession) -> None:
  seed = await company(session)
  await start_transition(session, seed)
  assert await refusal(session, seed, await insert_asset(session, seed, category="land")) == "asset_not_splittable"
  assert await refusal(session, seed, await insert_asset(session, seed, acquired=date(2026, 1, 1))) == "asset_acquired_under_k3"
  later = await insert_asset(session, seed)
  await post_depreciation(session, seed, later, 12_000, seed.fiscal_period_id, date(2026, 12, 31), opening=(0, None))
  assert await refusal(session, seed, later) == "later_depreciation_posted"
  gone = await insert_asset(session, seed)
  await run(session, "UPDATE assets SET disposed_at = '2026-05-01', disposed_proceeds = 0 WHERE id = :a", a=gone)
  assert await refusal(session, seed, gone) == "asset_disposed"
  with pytest.raises(AssetComponentsInvalidError, match="minst två betydande komponenter"):
    await split_asset_at_transition(session, seed.company_id, str(await insert_asset(session, seed)), {"components": [part("Allt", 1_000_000, 600)]})


async def test_a_registered_component_asset_is_left_alone(session: AsyncSession) -> None:
  seed = await company(session)
  asset_id = await insert_asset(session, seed)
  await run(
    session,
    """
      INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, salvage_value, acquisition_date, sort_order)
      VALUES (:u, :c, :a, 'Allt', 1000000, 1000, 0, '2016-01-01', 0)
    """,
    u=seed.user_id,
    c=seed.company_id,
    a=asset_id,
  )
  await start_transition(session, seed)
  row = (await candidates(session, seed))[str(asset_id)]
  assert (row["status"], row["accumulated"], row["carrying_amount"], row["components"]) == ("components", 0, 1_000_000, [])
  assert await refusal(session, seed, asset_id) == "asset_has_components"


async def test_a_locked_transition_year_is_refused_by_the_register(session: AsyncSession) -> None:
  seed = await company(session)
  asset_id = await depreciated_building(session, seed)
  await start_transition(session, seed)
  await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=seed.fiscal_period_id)
  assert await refusal(session, seed, asset_id) == "period_locked"
  assert await refusal(session, seed, asset_id, UNDO) == "period_locked"
