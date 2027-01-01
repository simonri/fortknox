"""Approved work in the anläggningsregister, on real tables. Ports of src/lib/pending-operations/__tests__/asset-executors.test.ts and the
post_annual_depreciation part of executors.test.ts."""

from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.tests.agent.commit_world import CommitWorld

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
ASSET = {
  "name": "Svarv",
  "category": "machinery",
  "acquisition_date": "2026-01-01",
  "acquisition_cost": 60000,
  "useful_life_months": 60,
  "bas_asset_account": "1210",
  "bas_accumulated_account": "1219",
  "bas_expense_account": "7831",
}
SCRAP = {"disposed_at": "2026-01-01", "disposal_type": "scrap", "disposed_proceeds": 0}


@pytest_asyncio.fixture(autouse=True)
async def chart(world: CommitWorld) -> None:
  await world.chart("1210", "1219", "7831", "1930", "3973", "7973", "2611")


async def created(world: CommitWorld, **params: Any) -> str:
  return str((await world.done("create_asset", {**ASSET, **params}))["asset_id"])


async def depreciate(world: CommitWorld) -> Any:
  return await world.done("post_annual_depreciation", {"fiscal_period_id": str(world.tenant.fiscal_period_id)})


class TestCreate:
  async def test_answers_the_register_row(self, world: CommitWorld) -> None:
    data = await world.done("create_asset", ASSET)
    row = await world.row("assets", data["asset_id"])
    assert (row["name"], row["acquisition_cost"], data["name"]) == ("Svarv", Decimal(60000), "Svarv")

  async def test_validates_the_staged_params_again(self, world: CommitWorld) -> None:
    approved = await world.approve("create_asset", {**ASSET, "acquisition_cost": -1})
    assert (approved.refusal, approved.result["error"].startswith("Invalid acquisition_cost: ")) == ((400, None, "rejected"), True)
    assert await world.count("assets") == 0

  async def test_a_framework_gate_answers_its_code(self, world: CommitWorld) -> None:
    own = {"category": "immaterial", "bas_asset_account": "1010", "bas_accumulated_account": "1019", "bas_expense_account": "7811"}
    approved = await world.approve("create_asset", {**ASSET, **own})
    assert (approved.result["http_status"], bool(approved.result["code"]), approved.row["status"]) == (422, True, "rejected")


class TestUpdate:
  async def test_answers_the_row(self, world: CommitWorld) -> None:
    asset = await created(world)
    data = await world.done("update_asset", {"asset_id": asset, "changes": {"name": "Fräs"}})
    assert (str(data["asset_id"]), data["name"]) == (asset, "Fräs")
    assert (await world.row("assets", asset))["name"] == "Fräs"

  async def test_refuses_an_unknown_asset_and_empty_or_tampered_changes(self, world: CommitWorld) -> None:
    assert (await world.approve("update_asset", {"asset_id": MISSING, "changes": {"name": "x"}})).refusal == (404, "ASSET_NOT_FOUND", "rejected")
    asset = await created(world)
    for changes in (None, {}, {"acquisition_cost": "x"}):
      assert (await world.approve("update_asset", {"asset_id": asset, "changes": changes})).refusal == (400, None, "rejected")
    empty = await world.approve("update_asset", {"asset_id": asset, "changes": {}})
    assert empty.result["error"] == "changes must contain at least one field"
    assert (await world.approve("update_asset", {"changes": {"name": "x"}})).refusal == (400, None, "rejected")

  async def test_a_depreciated_assets_cost_is_locked(self, world: CommitWorld) -> None:
    asset = await created(world)
    await depreciate(world)
    approved = await world.approve("update_asset", {"asset_id": asset, "changes": {"acquisition_cost": 1}})
    assert approved.refusal == (409, "ASSET_CORRECTION_BLOCKED", "rejected")


class TestDelete:
  async def test_removes_a_row_that_never_reached_the_books(self, world: CommitWorld) -> None:
    asset = await created(world)
    data = await world.done("delete_asset", {"asset_id": asset})
    assert (str(data["asset_id"]), data["name"], data["deleted"], await world.count("assets")) == (asset, "Svarv", True, 0)
    assert (await world.approve("delete_asset", {"asset_id": asset})).refusal == (404, "ASSET_NOT_FOUND", "rejected")
    assert (await world.approve("delete_asset", {})).refusal == (400, None, "rejected")

  async def test_a_depreciation_posted_since_the_staging_refuses_it(self, world: CommitWorld) -> None:
    asset = await created(world)
    await depreciate(world)
    assert (await world.approve("delete_asset", {"asset_id": asset})).refusal == (409, "ASSET_DELETE_BLOCKED", "rejected")


class TestDispose:
  async def test_answers_the_verifikat_and_the_result_once(self, world: CommitWorld) -> None:
    asset = await created(world)
    params = {"asset_id": asset, **SCRAP, "fiscal_period_id": str(world.tenant.fiscal_period_id)}
    data = await world.done("dispose_asset", params)
    assert (data["disposal_type"], float(data["gain_or_loss"]), bool(data["voucher_number"])) == ("scrap", -59967, True)
    assert (await world.lines(data["disposal_journal_entry_id"]))["1210"] == -60000
    again = await world.approve("dispose_asset", params)
    assert (again.result["http_status"], again.result["code"][:6], again.row["status"]) == (409, "ASSET_", "rejected")

  async def test_validates_again_and_names_an_unknown_asset(self, world: CommitWorld) -> None:
    asset = await created(world)
    scrap = {**SCRAP, "fiscal_period_id": str(world.tenant.fiscal_period_id)}
    approved = await world.approve("dispose_asset", {"asset_id": asset, **scrap, "disposed_proceeds": 100})
    assert (approved.refusal, await world.count("journal_entries")) == ((400, None, "rejected"), 0)
    assert (await world.approve("dispose_asset", {"asset_id": MISSING, **scrap})).refusal == (404, "ASSET_NOT_FOUND", "rejected")
    assert (await world.approve("dispose_asset", scrap)).refusal == (400, None, "rejected")


class TestAnnualDepreciation:
  async def test_posts_each_asset_once(self, world: CommitWorld) -> None:
    asset = await created(world)
    data = await depreciate(world)
    ((posted,), skipped) = data["posted"], data["skipped"]
    assert (data["posted_count"], data["skipped_count"], skipped, str(posted["asset_id"])) == (1, 0, [], asset)
    assert await world.lines(posted["journal_entry_id"]) == {"1219": -12000, "7831": 12000}
    assert (await depreciate(world))["posted_count"] == 0

  async def test_only_the_staged_assets(self, world: CommitWorld) -> None:
    first, _ = await created(world), await created(world, name="Fräs")
    data = await world.done("post_annual_depreciation", {"fiscal_period_id": str(world.tenant.fiscal_period_id), "asset_ids": [first]})
    assert [str(posted["asset_id"]) for posted in data["posted"]] == [first]

  async def test_refuses_without_a_year_or_one_it_cannot_post_in(self, world: CommitWorld) -> None:
    assert (await world.approve("post_annual_depreciation", {})).refusal == (400, None, "rejected")
    assert (await world.approve("post_annual_depreciation", {"fiscal_period_id": MISSING})).row["status"] == "rejected"
