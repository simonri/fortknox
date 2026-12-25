"""The asset register's reads and writes against Postgres: ports of src/lib/bokslut/__tests__/asset-service.test.ts,
assets/__tests__/asset-own-development.test.ts, asset-delete.test.ts, the createAsset / updateAsset cases of
opening-depreciation.test.ts and the writes of asset-chart-accounts.test.ts.

Where the TS mocked Supabase, the rows are real: a posted depreciation is posted through its RPC, the framework is the
company's, the database's own refusals are the kept triggers'."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.accounts.bas_reference import get_bas_reference
from api.assets import service as asset_rpc
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import AccountsNotInChartError
from api.closing import asset_service
from api.closing.asset_chart_accounts import ensure_asset_accounts_in_chart
from api.closing.asset_opening_depreciation import AssetOpeningDepreciationInvalidError
from api.closing.asset_register import (
  BAS_RANGES_BY_CATEGORY,
  DEFAULT_ACCOUNTS_BY_CATEGORY,
  AssetComponentsInvalidError,
  AssetCorrectionBlockedError,
  AssetDeleteBlockedError,
  AssetLandInvalidError,
  AssetNotFoundError,
  AssetOwnDevelopmentAccountError,
  AssetOwnDevelopmentRefusedError,
  asset_delete_block_reason,
  default_accounts_for_category,
  in_bas_range,
)
from api.closing.asset_service import create_asset, delete_never_posted_asset, get_asset, get_asset_delete_block, has_posted_depreciation, update_asset
from api.tests.assets.pg_assets import asset_exists, commit_depreciation, insert_asset, insert_building, insert_component, insert_depreciation_draft, run
from api.tests.closing.test_pg_asset_chart_accounts import LEGACY, insert_computer, set_chart
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LICENCE = {
  "name": "Programvarulicens",
  "category": "immaterial",
  "acquisition_date": "2026-03-01",
  "acquisition_cost": Decimal(60_000),
  "useful_life_months": 60,
}
LAPTOP = {**LICENCE, "name": "Laptop", "category": "computer", "acquisition_cost": Decimal(20_000), "useful_life_months": 36}
MACHINE = {**LICENCE, "name": "Maskin", "category": "equipment", "acquisition_date": "2022-01-01", "acquisition_cost": Decimal(100_000)}
OPENING = {"opening_accumulated_depreciation": Decimal(60_000), "opening_depreciation_date": "2024-12-31"}
OWN = {"bas_asset_account": "1010", "bas_accumulated_account": "1019", "bas_expense_account": "7810"}
FRAMEWORKS = ["k2", "k3"]


@pytest_asyncio.fixture
async def seed(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def set_policy(session: AsyncSession, seed: Seeded, framework: str, model: str | None = None) -> None:
  await run(
    session, "UPDATE companies SET accounting_framework = :f, development_expenditure_model = :m WHERE id = :c", f=framework, m=model, c=seed.company_id
  )
  await set_year(session, seed, framework)


async def set_year(session: AsyncSession, seed: Seeded, framework: str) -> None:
  await run(session, "UPDATE fiscal_period_frameworks SET framework = :f WHERE fiscal_period_id = :fp", f=framework, fp=seed.fiscal_period_id)


async def create(session: AsyncSession, seed: Seeded, body: dict[str, Any]) -> dict[str, Any]:
  return await create_asset(session, seed.company_id, seed.user_id, body)


async def update(session: AsyncSession, seed: Seeded, asset: dict[str, Any] | UUID, body: dict[str, Any]) -> dict[str, Any]:
  asset_id = str(asset) if isinstance(asset, UUID) else asset["id"]
  return await update_asset(session, seed.company_id, asset_id, body, user_id=seed.user_id)


async def depreciated_asset(session: AsyncSession, seed: Seeded) -> UUID:
  asset = await insert_asset(session, seed)
  await commit_depreciation(session, seed, asset, await insert_depreciation_draft(session, seed))
  return asset


def accounts(asset: dict[str, Any]) -> tuple[str, str, str]:
  return asset["bas_asset_account"], asset["bas_accumulated_account"], asset["bas_expense_account"]


async def asset_count(session: AsyncSession, seed: Seeded) -> int:
  return (await session.execute(text("SELECT count(*) FROM assets WHERE company_id = :c"), {"c": seed.company_id})).scalar_one()


class TestCategoryAccounts:
  async def test_maps_every_category_to_a_bas_aligned_account_triple(self) -> None:
    assert {category: tuple(accounts.values()) for category, accounts in DEFAULT_ACCOUNTS_BY_CATEGORY.items()} == {
      "immaterial": ("1090", "1099", "7810"),
      "building": ("1110", "1119", "7821"),
      "land": ("1130", "1118", "7820"),
      "land_improvement": ("1150", "1159", "7824"),
      "machinery": ("1210", "1219", "7831"),
      "equipment": ("1220", "1229", "7832"),
      "vehicle": ("1226", "1229", "7832"),
      "computer": ("1224", "1229", "7832"),
      "other_tangible": ("1290", "1299", "7839"),
    }

  @pytest.mark.parametrize("framework", FRAMEWORKS)
  @pytest.mark.parametrize("category", DEFAULT_ACCOUNTS_BY_CATEGORY)
  async def test_every_default_is_a_bas_account_with_a_meaning_in_its_categorys_range(self, category: str, framework: str) -> None:
    """The on-demand backfill seeds from the BAS reference, and a free account (Fritt konto) is one no reader can place."""
    defaults = default_accounts_for_category(category, framework)
    named = {part: get_bas_reference(account) for part, account in defaults.items()}
    for part, account in defaults.items():
      reference = named[part]
      assert reference is not None
      assert "ritt konto" not in reference["account_name"]
      assert in_bas_range(account, BAS_RANGES_BY_CATEGORY[category][part])
    assert defaults["asset"] != defaults["accumulated"]
    assert named["accumulated"]["account_group"] == named["asset"]["account_group"]  # type: ignore[index]
    # Mark is never depreciated: its accumulated account only ever carries a write-down (ÅRL 4:5).
    carries = "Ackumulerade nedskrivningar" if category == "land" else "Ackumulerade avskrivningar"
    assert named["accumulated"]["account_name"].startswith(carries)  # type: ignore[index]
    assert defaults["expense"].startswith("78")

  @pytest.mark.parametrize(
    ("category", "asset", "accumulated"),
    [("vehicle", "1240", "1249"), ("computer", "1250", "1259"), ("vehicle", "1216", "1219"), ("computer", "1214", "1219")],
  )
  async def test_keeps_assets_on_earlier_accounts_valid(self, category: str, asset: str, accumulated: str) -> None:
    ranges = BAS_RANGES_BY_CATEGORY[category]
    assert in_bas_range(asset, ranges["asset"])
    assert in_bas_range(accumulated, ranges["accumulated"])

  async def test_gives_the_egenupparbetade_pair_only_for_own_development_under_k3(self) -> None:
    acquired = {"asset": "1090", "accumulated": "1099", "expense": "7810"}
    assert default_accounts_for_category("immaterial", "k3") == acquired
    assert default_accounts_for_category("immaterial", "k3", internally_generated=True) == {"asset": "1010", "accumulated": "1019", "expense": "7810"}
    assert default_accounts_for_category("immaterial", "k2", internally_generated=True) == acquired

  @pytest.mark.parametrize("framework", ["k2", None])
  async def test_gives_the_acquired_pair_without_k3(self, framework: str | None) -> None:
    assert default_accounts_for_category("immaterial", framework) == {"asset": "1090", "accumulated": "1099", "expense": "7810"}

  async def test_leaves_1090_1099_unflagged_in_the_bas_chart_so_the_k2_gate_passes_them(self) -> None:
    assert [get_bas_reference(account)["k2_excluded"] for account in ("1090", "1099")] == [False, False]  # type: ignore[index]

  @pytest.mark.parametrize("category", [category for category in DEFAULT_ACCOUNTS_BY_CATEGORY if category not in ("immaterial", "land")])
  async def test_is_framework_independent_for_every_tangible_category(self, category: str) -> None:
    for framework in FRAMEWORKS:
      assert default_accounts_for_category(category, framework) == DEFAULT_ACCOUNTS_BY_CATEGORY[category]


class TestBasisCorrection:
  async def test_corrects_the_acquisition_date_while_nothing_is_disposed_or_posted(self, session: AsyncSession, seed: Seeded) -> None:
    updated = await update(session, seed, await insert_asset(session, seed), {"acquisition_date": "2026-02-15"})
    assert updated["acquisition_date"] == "2026-02-15"

  async def test_blocks_the_correction_once_depreciation_is_posted(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await depreciated_asset(session, seed)
    for patch in ({"acquisition_date": "2026-02-15"}, {"acquisition_cost": Decimal(9_000)}):
      with pytest.raises(AssetCorrectionBlockedError) as blocked:
        await update(session, seed, asset, patch)
      assert (blocked.value.code, blocked.value.reason) == ("ASSET_CORRECTION_BLOCKED", "depreciation_posted")
    assert (await get_asset(session, seed.company_id, str(asset)))["acquisition_cost"] == 100_000  # type: ignore[index]

  async def test_blocks_the_correction_on_a_disposed_asset(self, session: AsyncSession, seed: Seeded) -> None:
    with pytest.raises(AssetCorrectionBlockedError, match="disposed"):
      await update(session, seed, await insert_asset(session, seed, disposed=True), {"acquisition_cost": Decimal(5_000)})

  async def test_allows_a_name_only_edit_when_depreciation_is_posted(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await depreciated_asset(session, seed)
    assert (await update(session, seed, asset, {"name": "Machine 2"}))["name"] == "Machine 2"
    # A changed life is prospective and stays allowed too.
    assert (await update(session, seed, asset, {"useful_life_months": 48}))["useful_life_months"] == 48

  async def test_realigns_the_bas_triple_to_the_new_category(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await create(session, seed, {**LAPTOP, "bas_asset_account": "1224", "bas_accumulated_account": "1229", "bas_expense_account": "7839"})
    updated = await update(session, seed, asset, {"category": "equipment"})
    assert (updated["category"], accounts(updated)) == ("equipment", ("1220", "1229", "7832"))

  @pytest.mark.parametrize("framework", FRAMEWORKS)
  async def test_realigns_a_category_correction_to_immaterial_onto_the_acquired_pair(self, session: AsyncSession, seed: Seeded, framework: str) -> None:
    await set_policy(session, seed, framework)
    updated = await update(session, seed, await insert_asset(session, seed), {"category": "immaterial"})
    assert (accounts(updated), updated["own_development"]) == (("1090", "1099", "7810"), False)

  async def test_keeps_an_explicit_account_and_marks_own_development_on_101x(self, session: AsyncSession, seed: Seeded) -> None:
    await set_policy(session, seed, "k3", "capitalise")
    asset = await insert_asset(session, seed)
    updated = await update(session, seed, asset, {"category": "immaterial", **OWN})
    assert (accounts(updated), updated["own_development"]) == (("1010", "1019", "7810"), True)
    # Moving off 101x ends it; a rename leaves it alone.
    assert (await update(session, seed, asset, {"name": "Kundportal"}))["own_development"] is True
    moved = await update(session, seed, asset, {"bas_asset_account": "1090", "bas_accumulated_account": "1099"})
    assert (moved["bas_asset_account"], moved["own_development"]) == ("1090", False)

  async def test_refuses_moving_onto_own_development_before_the_aktiveringsmodell_is_chosen(self, session: AsyncSession, seed: Seeded) -> None:
    await set_policy(session, seed, "k3")
    with pytest.raises(AssetOwnDevelopmentRefusedError) as refused:
      await update(session, seed, await insert_asset(session, seed), {"category": "immaterial", **OWN})
    assert (refused.value.code, refused.value.reason) == ("OWN_DEVELOPMENT_NOT_CAPITALISED", "model")

  async def test_corrects_the_basis_when_the_12x9_account_carries_credits_the_engine_did_not_post(self, session: AsyncSession, seed: Seeded) -> None:
    """A migrated asset: its accumulated account holds the previous system's avskrivningar and a hand-booked rättelse, no
    engine depreciation. The cost and the opening are corrected together; the guard reads no ledger."""
    asset = await create(session, seed, {**MACHINE, "opening_accumulated_depreciation": Decimal(30_000), "opening_depreciation_date": "2025-06-30"})
    await run(session, "UPDATE journal_entries SET status = 'posted', voucher_number = 1 WHERE id = :e", e=await insert_depreciation_draft(session, seed))
    corrected = {
      "acquisition_cost": Decimal(120_000),
      "opening_accumulated_depreciation": Decimal(34_000),
      "opening_depreciation_date": "2025-08-31",
    }
    updated = await update(session, seed, asset, corrected)
    assert {key: updated[key] for key in corrected} == corrected

  async def test_refuses_accounts_outside_the_category_or_equal_to_each_other(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await insert_asset(session, seed)
    with pytest.raises(RuntimeError, match="bas_asset_account 1930 is outside 1220-1229 for equipment"):
      await update(session, seed, asset, {"bas_asset_account": "1930"})
    with pytest.raises(RuntimeError, match="must be different accounts"):
      await update(session, seed, asset, {"bas_asset_account": "1229"})

  async def test_a_missing_asset_and_another_companys_are_not_found(self, session: AsyncSession, seed: Seeded) -> None:
    other = await insert_asset(session, await seed_company(session))
    for asset in (uuid4(), other):
      assert await get_asset(session, seed.company_id, str(asset)) is None
      for patch in ({"name": "Min"}, {"acquisition_cost": Decimal(1)}):
        with pytest.raises(RuntimeError, match="Asset not found|Failed to update asset"):
          await update(session, seed, asset, patch)
    with pytest.raises(RuntimeError, match="Failed to load asset"):
      await get_asset(session, seed.company_id, "asset-1")


class TestLandAndStartDate:
  async def test_mark_is_stored_without_a_life_and_refuses_what_only_a_depreciated_asset_has(self, session: AsyncSession, seed: Seeded) -> None:
    land = {**MACHINE, "category": "land"}
    asset = await create(session, seed, land)
    assert (asset["useful_life_months"], accounts(asset)) == (0, ("1130", "1118", "7820"))
    with pytest.raises(AssetLandInvalidError):
      await create(session, seed, {**land, "salvage_value": Decimal(1)})
    with pytest.raises(AssetLandInvalidError):
      await update(session, seed, asset, {"salvage_value": Decimal(1)})
    # Leaving mark needs a life.
    with pytest.raises(AssetLandInvalidError):
      await update(session, seed, asset, {"category": "building"})
    assert (await update(session, seed, asset, {"category": "building", "useful_life_months": 600}))["useful_life_months"] == 600

  async def test_a_start_date_is_stored_only_when_it_is_after_the_acquisition(self, session: AsyncSession, seed: Seeded) -> None:
    assert (await create(session, seed, {**MACHINE, "depreciation_start_date": "2022-01-01"}))["depreciation_start_date"] is None
    asset = await create(session, seed, {**MACHINE, "depreciation_start_date": "2022-04-01"})
    assert asset["depreciation_start_date"] == "2022-04-01"
    assert (await update(session, seed, asset, {"depreciation_start_date": None}))["depreciation_start_date"] is None


class TestCreateAsset:
  async def test_a_purchase_is_the_default_acquisition_type(self, session: AsyncSession, seed: Seeded) -> None:
    assert (await create(session, seed, LICENCE))["acquisition_type"] == "purchase"
    assert (await create(session, seed, {**LICENCE, "acquisition_type": "purchase"}))["acquisition_type"] == "purchase"
    assert (await create(session, seed, {**LICENCE, "acquisition_type": "merger"}))["acquisition_type"] == "merger"

  @pytest.mark.parametrize("framework", FRAMEWORKS)
  async def test_books_a_purchased_intangible_on_the_acquired_pair(self, session: AsyncSession, seed: Seeded, framework: str) -> None:
    await set_policy(session, seed, framework)
    asset = await create(session, seed, LICENCE)
    assert (accounts(asset), asset["own_development"]) == (("1090", "1099", "7810"), False)
    assert (asset["user_id"], asset["useful_life_months"], asset["depreciation_method"], asset["salvage_value"]) == (str(seed.user_id), 60, "linear", 0)
    # The bare row, as the TS answered it.
    assert "components" not in asset

  async def test_books_and_marks_own_development_under_the_aktiveringsmodell(self, session: AsyncSession, seed: Seeded) -> None:
    await set_policy(session, seed, "k3", "capitalise")
    own = await create(session, seed, {**LICENCE, "internally_generated": True})
    assert (accounts(own), own["own_development"]) == (("1010", "1019", "7810"), True)
    explicit = await create(session, seed, {**LICENCE, "bas_asset_account": "1012", "bas_accumulated_account": "1019"})
    assert explicit["own_development"] is True

  async def test_judges_own_development_by_the_year_the_asset_is_acquired_in(self, session: AsyncSession, seed: Seeded) -> None:
    """A company that elected K3 for its next year still has a K2 current year."""
    await set_policy(session, seed, "k3", "capitalise")
    await set_year(session, seed, "k2")
    with pytest.raises(AssetOwnDevelopmentRefusedError) as refused:
      await create(session, seed, {**LICENCE, "internally_generated": True})
    assert refused.value.reason == "k2"
    assert await asset_count(session, seed) == 0

  @pytest.mark.parametrize(("framework", "model", "reason"), [("k2", None, "k2"), ("k3", "expense", "model"), ("k3", None, "model")])
  @pytest.mark.parametrize("choice", [{"internally_generated": True}, {"bas_asset_account": "1012", "bas_accumulated_account": "1019"}])
  async def test_refuses_own_development_that_may_not_be_capitalised(
    self, session: AsyncSession, seed: Seeded, framework: str, model: str | None, reason: str, choice: dict[str, Any]
  ) -> None:
    await set_policy(session, seed, framework, model)
    with pytest.raises(AssetOwnDevelopmentRefusedError) as refused:
      await create(session, seed, {**LICENCE, **choice})
    assert refused.value.reason == reason
    assert await asset_count(session, seed) == 0

  async def test_honours_an_explicit_account(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await create(session, seed, {**LICENCE, "bas_asset_account": "1030", "bas_accumulated_account": "1039"})
    assert accounts(asset) == ("1030", "1039", "7810")

  async def test_does_not_read_the_companys_policy_for_a_tangible_category(self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(*_: Any) -> None:
      raise AssertionError("the policy was read")

    monkeypatch.setattr(asset_service, "assert_own_development_allowed", unread)
    assert accounts(await create(session, seed, LAPTOP)) == ("1224", "1229", "7832")

  async def test_raises_instead_of_guessing_a_framework_when_the_company_cannot_be_read(self, session: AsyncSession, seed: Seeded) -> None:
    with pytest.raises(RuntimeError, match="Failed to load accounting framework"):
      await create_asset(session, uuid4(), seed.user_id, {**LICENCE, "internally_generated": True})

  async def test_a_component_asset_is_the_sum_of_its_components(self, session: AsyncSession, seed: Seeded) -> None:
    parts = [
      {"name": " Stomme ", "cost": Decimal("80000.40"), "useful_life_months": 600, "salvage_value": Decimal(100)},
      {"name": "Tak", "cost": Decimal(20_000), "useful_life_months": 240, "depreciation_start_date": "2023-01-01"},
    ]
    body = {**MACHINE, "category": "building", "acquisition_cost": Decimal("100000.40"), "depreciation_start_date": "2022-02-01", "k3_components": parts}
    asset = await create(session, seed, {**body, **OPENING})
    frame, roof = sorted(asset["components"], key=lambda row: row["sort_order"])
    assert (frame["name"], frame["cost"], frame["depreciation_start_date"]) == ("Stomme", Decimal("80000.40"), "2022-02-01")
    # An asset-level start date is the default of the components that state none.
    assert roof["depreciation_start_date"] == "2023-01-01"
    assert frame["opening_accumulated_depreciation"] + roof["opening_accumulated_depreciation"] == 60_000
    # The salvage values stay on the components.
    assert (asset["acquisition_cost"], asset["salvage_value"], asset["opening_accumulated_depreciation"]) == (Decimal("100000.40"), 0, 60_000)
    assert [frame["salvage_value"], roof["salvage_value"]] == [100, 0]
    assert [part["name"] for part in asset["k3_components"]] == ["Stomme", "Tak"]

  async def test_a_refused_component_leaves_no_half_registered_asset(self, session: AsyncSession, seed: Seeded) -> None:
    refused = {"name": "Stomme", "cost": Decimal(-1), "useful_life_months": 600}
    with pytest.raises(RuntimeError, match="Failed to create asset components"):
      await create(session, seed, {**MACHINE, "category": "building", "k3_components": [refused, {**refused, "cost": Decimal(100_001)}]})
    assert await asset_count(session, seed) == 0


class TestOpeningDepreciation:
  async def test_create_stores_the_ore_rounded_pair_and_writes_no_journal_entry(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await create(session, seed, {**MACHINE, **OPENING, "opening_accumulated_depreciation": Decimal("60000.004")})
    assert (asset["opening_accumulated_depreciation"], asset["opening_depreciation_date"]) == (60_000, "2024-12-31")
    assert (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": seed.company_id})).scalar_one() == 0

  async def test_create_stores_no_date_without_an_amount(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await create(session, seed, {**MACHINE, "opening_depreciation_date": "2024-12-31"})
    assert (asset["opening_accumulated_depreciation"], asset["opening_depreciation_date"]) == (0, None)

  async def test_maps_a_posting_that_won_the_update_race_to_the_same_refusal(
    self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def nothing_posted_yet(*_: Any) -> bool:
      return False

    asset = await depreciated_asset(session, seed)
    monkeypatch.setattr(asset_service, "has_posted_depreciation", nothing_posted_yet)
    with pytest.raises(AssetCorrectionBlockedError):
      await update(session, seed, asset, {"opening_accumulated_depreciation": Decimal(1_000), "opening_depreciation_date": "2026-01-01"})

  async def test_sets_the_opening_pair_while_nothing_is_posted_and_clears_it(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await create(session, seed, MACHINE)
    updated = await update(session, seed, asset, OPENING)
    assert {key: updated[key] for key in OPENING} == OPENING
    cleared = await update(session, seed, asset, {"opening_accumulated_depreciation": Decimal(0)})
    assert (cleared["opening_accumulated_depreciation"], cleared["opening_depreciation_date"]) == (0, None)

  async def test_refuses_a_change_once_depreciation_is_posted(self, session: AsyncSession, seed: Seeded) -> None:
    with pytest.raises(AssetCorrectionBlockedError):
      await update(session, seed, await depreciated_asset(session, seed), {**OPENING, "opening_depreciation_date": "2026-01-01"})

  @pytest.mark.parametrize(
    "patch",
    [
      pytest.param({**OPENING, "opening_accumulated_depreciation": Decimal("100000.01")}, id="an amount above the cost"),
      pytest.param({"salvage_value": Decimal("40000.01")}, id="a salvage value above cost less the opening"),
      pytest.param({"acquisition_cost": Decimal(50_000)}, id="a cost below the opening"),
      pytest.param({"opening_depreciation_date": None}, id="a cleared date with the amount left"),
    ],
  )
  async def test_refuses_an_opening_that_does_not_fit_the_row_as_it_ends_up(self, session: AsyncSession, seed: Seeded, patch: dict[str, Any]) -> None:
    asset = await create(session, seed, {**MACHINE, **OPENING})
    with pytest.raises(AssetOpeningDepreciationInvalidError) as refused:
      await update(session, seed, asset, patch)
    if patch.get("opening_depreciation_date", "") is None:
      assert [issue["kind"] for issue in refused.value.issues] == ["date_required"]
    assert (await get_asset(session, seed.company_id, asset["id"]))["acquisition_cost"] == 100_000  # type: ignore[index]


class TestComponents:
  async def test_splits_a_stored_opening_over_the_components_an_asset_gets(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await create(session, seed, {**MACHINE, **OPENING})
    parts = [{"name": "Stomme", "cost": Decimal(80_000), "useful_life_months": 60}, {"name": "Tak", "cost": Decimal(20_000), "useful_life_months": 60}]
    updated = await update(session, seed, asset, {"name": "Fastighet", "k3_components": parts})
    rows = sorted(updated["components"], key=lambda row: row["sort_order"])
    assert [(row["opening_accumulated_depreciation"], row["opening_depreciation_date"]) for row in rows] == [(48_000, "2024-12-31"), (12_000, "2024-12-31")]
    # The asset row's cost and opening are the components' sums, written by the database.
    assert (updated["name"], updated["acquisition_cost"], updated["opening_accumulated_depreciation"]) == ("Fastighet", 100_000, 60_000)

  async def test_refuses_components_that_do_not_cover_the_cost_on_the_books(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await create(session, seed, {**MACHINE, **OPENING})
    with pytest.raises(AssetComponentsInvalidError):
      await update(session, seed, asset, {"k3_components": [{"name": "Stomme", "cost": Decimal(90_000), "useful_life_months": 60}]})
    assert (await get_asset(session, seed.company_id, asset["id"]))["components"] == []  # type: ignore[index]

  async def test_updates_adds_and_removes_components_and_the_asset_follows(self, session: AsyncSession, seed: Seeded) -> None:
    building = await insert_building(session, seed, cost=300_000)
    roof = await insert_component(session, seed, building, "Tak", 100_000, 240)
    await insert_component(session, seed, building, "Fasad", 200_000, 480, sort=1)
    parts = [
      {"component_id": str(roof), "name": "Yttertak", "cost": Decimal(100_000), "useful_life_months": 300},
      {"name": "Hiss", "cost": Decimal(50_000), "useful_life_months": 180},
    ]
    updated = await update(session, seed, building, {"k3_components": parts})
    rows = {row["name"]: row for row in updated["components"]}
    assert rows.keys() == {"Yttertak", "Hiss"}
    assert (rows["Yttertak"]["id"], rows["Yttertak"]["useful_life_months"]) == (str(roof), 300)
    assert (rows["Hiss"]["user_id"], updated["acquisition_cost"]) == (str(seed.user_id), 150_000)
    with pytest.raises(AssetComponentsInvalidError, match="per komponent"):
      await update(session, seed, building, {"depreciation_start_date": "2026-03-01"})

  @pytest.mark.parametrize("basis", [{"acquisition_cost": Decimal(20_000)}, {"salvage_value": Decimal(90_000)}], ids=["cost", "salvage value"])
  async def test_judges_the_opening_without_the_components_the_patch_removes(self, session: AsyncSession, seed: Seeded, basis: dict[str, Any]) -> None:
    building = await self._building_with_opening(session, seed)
    with pytest.raises(AssetOpeningDepreciationInvalidError) as refused:
      await update(session, seed, building, {"k3_components": None, **basis})
    assert [issue["kind"] for issue in refused.value.issues] == ["exceeds_cost"]
    kept = await get_asset(session, seed.company_id, building["id"])
    assert kept is not None
    assert (kept["acquisition_cost"], len(kept["components"])) == (100_000, 2)

  async def test_leaves_an_opening_above_the_removed_components_to_the_database(self, session: AsyncSession, seed: Seeded) -> None:
    building = await self._building_with_opening(session, seed)
    raised = {"acquisition_cost": Decimal(200_000), "opening_accumulated_depreciation": Decimal(120_000), "opening_depreciation_date": "2024-12-31"}
    with pytest.raises(RuntimeError, match="^Failed to update asset: "):
      await update(session, seed, building, {"k3_components": None, **raised})

  async def _building_with_opening(self, session: AsyncSession, seed: Seeded) -> dict[str, Any]:
    parts = [{"name": "Stomme", "cost": Decimal(60_000), "useful_life_months": 60}, {"name": "Tak", "cost": Decimal(40_000), "useful_life_months": 60}]
    opening = {**OPENING, "opening_accumulated_depreciation": Decimal(30_000)}
    return await create(session, seed, {**MACHINE, "category": "building", **opening, "k3_components": parts})

  async def test_a_component_on_the_books_is_not_removed_and_nothing_else_of_the_patch_is_written(self, session: AsyncSession, seed: Seeded) -> None:
    building = await insert_building(session, seed, cost=100_000, life=60)
    roof = await insert_component(session, seed, building, "Tak", 100_000, 60)
    entry = await insert_depreciation_draft(session, seed)
    split = [{"component_id": str(roof), "amount": 20_000, "expected_opening_amount": 0, "expected_opening_date": None}]
    await asset_rpc.commit_asset_depreciation(session, seed.company_id, str(building), str(entry), str(seed.fiscal_period_id), 20_000, 0, None, split)
    with pytest.raises(AssetCorrectionBlockedError) as blocked:
      await update(session, seed, building, {"name": "Nytt namn", "k3_components": None})
    assert blocked.value.reason == "depreciation_posted"
    kept = await get_asset(session, seed.company_id, str(building))
    assert kept is not None
    assert (kept["name"], len(kept["components"])) == ("Fastighet", 1)


class TestOwnDevelopmentMark:
  @pytest_asyncio.fixture
  async def unmarked(self, session: AsyncSession, seed: Seeded) -> UUID:
    """An asset on 1010 from before own_development existed."""
    await set_policy(session, seed, "k3", "capitalise")
    return await insert_building(
      session, seed, category="immaterial", cost=300_000, life=60, asset_account="1010", accumulated_account="1019", expense_account="7810"
    )

  async def audited(self, session: AsyncSession, asset: UUID) -> int:
    return (await session.execute(text("SELECT count(*) FROM audit_log WHERE record_id = :a AND description ILIKE '%utveckling%'"), {"a": asset})).scalar_one()

  async def test_marks_through_the_audited_door_as_the_user_who_acts(
    self, session: AsyncSession, seed: Seeded, unmarked: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[tuple[Any, ...]] = []
    door: Callable[..., Any] = asset_rpc.set_asset_own_development

    async def recorded(*args: Any) -> bool:
      calls.append(args[1:])
      return await door(*args)

    monkeypatch.setattr(asset_rpc, "set_asset_own_development", recorded)
    assert (await update(session, seed, unmarked, {"own_development": True}))["own_development"] is True
    assert calls == [(seed.company_id, str(unmarked), True, seed.user_id, None, None)]
    # Nothing is written when the mark already stands.
    await update(session, seed, unmarked, {"own_development": True})
    assert len(calls) == 1
    assert (await update(session, seed, unmarked, {"own_development": False}))["own_development"] is False
    assert calls[1][2] is False

  async def test_refuses_to_mark_an_asset_off_101x_or_without_the_aktiveringsmodell(self, session: AsyncSession, seed: Seeded, unmarked: UUID) -> None:
    with pytest.raises(AssetOwnDevelopmentAccountError):
      await update(session, seed, await insert_asset(session, seed), {"own_development": True})
    await set_policy(session, seed, "k3", "expense")
    with pytest.raises(AssetOwnDevelopmentRefusedError):
      await update(session, seed, unmarked, {"own_development": True})

  @pytest.mark.parametrize(
    ("message", "error"),
    [
      ("OWN_DEVELOPMENT_ACCOUNT", AssetOwnDevelopmentAccountError),
      ("OWN_DEVELOPMENT_NOT_CAPITALISED", AssetOwnDevelopmentRefusedError),
      ("ASSET_NOT_FOUND", AssetNotFoundError),
      ("anything else", RuntimeError),
    ],
  )
  async def test_reads_the_databases_refusal_as_the_same_errors(
    self, session: AsyncSession, seed: Seeded, unmarked: UUID, monkeypatch: pytest.MonkeyPatch, message: str, error: type[Exception]
  ) -> None:
    async def refuse(*_: Any) -> None:
      raise RpcError(message, "23514")

    monkeypatch.setattr(asset_rpc, "set_asset_own_development", refuse)
    with pytest.raises(error):
      await update(session, seed, unmarked, {"own_development": True})


class TestDeleteBlock:
  @pytest.mark.parametrize(
    ("asset", "posted", "reason"),
    [
      ({}, False, None),
      ({"disposed_at": "2026-06-30"}, False, "disposed"),
      ({"disposal_journal_entry_id": "je-1"}, False, "disposed"),
      ({}, True, "depreciation_posted"),
      ({"disposed_at": "2026-06-30"}, True, "disposed"),
      ({"components": [{"derecognition_journal_entry_id": "je-1"}]}, False, "depreciation_posted"),
      ({"value_adjustments": [{"id": "v-1"}]}, False, "depreciation_posted"),
    ],
  )
  async def test_a_row_reached_the_books_when_it_drove_a_voucher(self, asset: dict[str, Any], posted: bool, reason: str | None) -> None:
    assert asset_delete_block_reason(asset, posted) == reason

  async def test_reads_the_posted_rows_of_the_asset_only_when_they_decide(self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    fresh, posted = await insert_asset(session, seed), await depreciated_asset(session, seed)
    rows = {asset_id: await get_asset(session, seed.company_id, str(asset_id)) for asset_id in (fresh, posted)}
    assert await get_asset_delete_block(session, seed.company_id, rows[fresh]) is None  # type: ignore[arg-type]
    assert await get_asset_delete_block(session, seed.company_id, rows[posted]) == "depreciation_posted"  # type: ignore[arg-type]
    assert await has_posted_depreciation(session, uuid4(), str(posted)) is False
    monkeypatch.setattr(asset_service, "has_posted_depreciation", None)
    assert await get_asset_delete_block(session, seed.company_id, {"id": str(fresh), "disposed_at": "2026-06-30"}) == "disposed"


class TestDeleteNeverPostedAsset:
  async def test_deletes_and_returns_the_row_as_it_was(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await insert_asset(session, seed, name="Testrad från Bokio")
    before = await get_asset(session, seed.company_id, str(asset))
    assert await delete_never_posted_asset(session, seed.company_id, str(asset)) == before
    assert not await asset_exists(session, asset)

  async def test_a_row_outside_the_company_is_not_found(self, session: AsyncSession, seed: Seeded) -> None:
    other = await insert_asset(session, await seed_company(session))
    with pytest.raises(AssetNotFoundError):
      await delete_never_posted_asset(session, seed.company_id, str(other))
    assert await asset_exists(session, other)

  async def test_refuses_a_row_that_reached_the_books(self, session: AsyncSession, seed: Seeded) -> None:
    for asset, reason in ((await insert_asset(session, seed, disposed=True), "disposed"), (await depreciated_asset(session, seed), "depreciation_posted")):
      with pytest.raises(AssetDeleteBlockedError) as blocked:
        await delete_never_posted_asset(session, seed.company_id, str(asset))
      assert (blocked.value.code, blocked.value.reason) == ("ASSET_DELETE_BLOCKED", reason)
      assert await asset_exists(session, asset)

  @pytest.mark.parametrize(
    ("answer", "error", "message"),
    [
      # The row vanished between the read and the lock.
      ("not_found", AssetNotFoundError, "^$"),
      (RpcError("permission denied", "42501"), RuntimeError, "Failed to delete asset .*: permission denied"),
      ("something_new", RuntimeError, "unexpected outcome something_new"),
    ],
  )
  async def test_only_the_rpcs_deleted_is_a_delete(
    self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch, answer: str | RpcError, error: type[Exception], message: str
  ) -> None:
    async def rpc(*_: Any) -> str:
      if isinstance(answer, RpcError):
        raise answer
      return answer

    asset = await insert_asset(session, seed)
    monkeypatch.setattr(asset_rpc, "delete_never_posted_asset", rpc)
    with pytest.raises(error, match=message):
      await delete_never_posted_asset(session, seed.company_id, str(asset))


class TestCompanyChart:
  async def active(self, session: AsyncSession, seed: Seeded) -> set[str]:
    rows = await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND is_active"), {"c": seed.company_id})
    return set(rows.scalars())

  async def test_adds_missing_standard_bas_accounts(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, ["1229", "7832"])
    await ensure_asset_accounts_in_chart(session, seed.company_id, seed.user_id, ["1224", "1229", "7832"])
    assert await self.active(session, seed) == {"1224", "1229", "7832"}

  async def test_refuses_an_inactive_account_without_reactivating_it(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, ["1299"], ["1290", "7839"])
    with pytest.raises(AccountsNotInChartError):
      await ensure_asset_accounts_in_chart(session, seed.company_id, seed.user_id, ["1290", "1299", "7839"])
    assert await self.active(session, seed) == {"1299"}

  async def test_refuses_a_missing_number_that_is_not_a_bas_account(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, ["1250", "1259"])
    with pytest.raises(AccountsNotInChartError) as refused:
      await ensure_asset_accounts_in_chart(session, seed.company_id, seed.user_id, ["1250", "1259", "7833"])
    assert refused.value.accountNumbers == ["7833"]

  async def test_registers_a_computer_on_the_companys_own_datorkonton(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_computer(session, seed, LEGACY)
    await set_chart(session, seed, ["1229", "7832", *LEGACY.values()])
    assert accounts(await create(session, seed, LAPTOP)) == tuple(LEGACY.values())
    assert "1224" not in await self.active(session, seed)

  async def test_adds_1224_to_the_chart_before_registering_the_first_computer(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, ["1229", "7832"])
    assert accounts(await create(session, seed, LAPTOP)) == ("1224", "1229", "7832")
    assert await self.active(session, seed) == {"1224", "1229", "7832"}

  @pytest.mark.parametrize("parts", [None, [("Chassi", 15_000, 60), ("Skärm", 5_000, 24)]])
  async def test_writes_no_register_row_when_an_account_cannot_be_used(
    self, session: AsyncSession, seed: Seeded, parts: list[tuple[str, int, int]] | None
  ) -> None:
    await set_chart(session, seed, ["1224", "1229", "7832", "1250", "1259"])
    components = [{"name": name, "cost": Decimal(cost), "useful_life_months": life} for name, cost, life in parts or []]
    body = {**LAPTOP, "bas_asset_account": "1250", "bas_accumulated_account": "1259", "bas_expense_account": "7833", "k3_components": components or None}
    with pytest.raises(AccountsNotInChartError):
      await create(session, seed, body)
    assert await asset_count(session, seed) == 0

  async def test_an_update_holds_the_account_the_row_moves_onto_to_the_same_chart(self, session: AsyncSession, seed: Seeded) -> None:
    asset = await insert_asset(session, seed)
    await set_chart(session, seed, [], ["1221"])
    with pytest.raises(AccountsNotInChartError):
      await update(session, seed, asset, {"bas_asset_account": "1221"})
    assert (await get_asset(session, seed.company_id, str(asset)))["bas_asset_account"] == "1220"  # type: ignore[index]
    await set_chart(session, seed, [])
    assert (await update(session, seed, asset, {"bas_asset_account": "1221"}))["bas_asset_account"] == "1221"
    assert await self.active(session, seed) == {"1221"}


async def test_a_storno_of_the_write_down_unlocks_the_basis(session: AsyncSession, seed: Seeded) -> None:
  asset = await insert_asset(session, seed)
  entry = await insert_posted_journal_entry(session, seed, voucher_number=1, entry_date=date(2026, 6, 30))
  await run(
    session,
    """
      INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, kind, adjustment_date, fiscal_period_id, amount, reason,
                                           expense_account, accumulated_account, journal_entry_id)
      VALUES (:u, :c, :a, 'impairment', '2026-06-30', :fp, 1000, 'Nedskrivning', '7730', '1218', :e)
    """,
    u=seed.user_id,
    c=seed.company_id,
    a=asset,
    fp=seed.fiscal_period_id,
    e=entry,
  )
  assert await has_posted_depreciation(session, seed.company_id, str(asset)) is True
  await run(session, "UPDATE journal_entries SET status = 'reversed' WHERE id = :e", e=entry)
  assert await has_posted_depreciation(session, seed.company_id, str(asset)) is False
