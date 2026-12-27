"""The K3 component register's service: port of src/lib/bokslut/assets/__tests__/component-service.test.ts (7 cases), and
the refusals and the way back of a replacement and of a nedskrivning (component-reversal.ts).

The TS mocked Supabase and the engine; here the building's years are posted through commit_asset_depreciation, the
replacement through the real engine, and the refusals of the kept triggers are their own."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.closing import asset_components, repository
from api.closing.asset_component_replacement import AssetComponentNotFoundError, AssetComponentReplacementBlockedError, component_replacement_business_event
from api.closing.asset_component_reversal import (
  AssetComponentReversalBlockedError,
  AssetValueAdjustmentReversalBlockedError,
  assert_component_replacement_reversible,
  assert_value_adjustment_reversible,
)
from api.closing.asset_disposal import AssetAlreadyDisposedError
from api.closing.asset_register import AssetComponentsInvalidError, AssetCorrectionBlockedError, AssetNotFoundError
from api.closing.asset_service import get_asset
from api.tests.assets.pg_assets import building_depreciation_draft, commit_building_depreciation, insert_component, run
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NEW_ROOF = {"name": "Nytt tak", "cost": Decimal(250_000), "useful_life_months": 360}
LIFT = {"name": "Hiss", "cost": Decimal(50_000), "useful_life_months": 300}


@dataclass(frozen=True)
class Building:
  session: AsyncSession
  seed: Seeded
  years: Mapping[int, UUID]
  id: str
  roof: str
  frame: str

  @property
  def company(self) -> UUID:
    return self.seed.company_id

  async def depreciate(self, year: int) -> UUID:
    """8 000 kr a year on each component."""
    day, period = date(year, 12, 31), self.years[year]
    entry = await building_depreciation_draft(self.session, self.seed, 16_000, entry_date=day, fiscal_period_id=period)
    split = [{"component_id": c, "amount": 8000, "expected_opening_amount": 0, "expected_opening_date": None} for c in (self.roof, self.frame)]
    await commit_building_depreciation(self.session, self.seed, UUID(self.id), entry, 16_000, split, fiscal_period_id=period)
    return entry

  def replacing(self, **overrides: Any) -> dict[str, Any]:
    return {"replaced_at": "2026-06-30", "fiscal_period_id": str(self.years[2026]), **overrides}

  async def preview(self, **overrides: Any) -> dict[str, Any]:
    return await asset_components.preview_component_replacement(self.session, self.company, self.id, self.roof, self.replacing(**overrides))

  async def replace(self, **overrides: Any) -> dict[str, Any]:
    return await asset_components.replace_asset_component(self.session, self.company, self.seed.user_id, self.id, self.roof, self.replacing(**overrides))

  async def update(self, patch: dict[str, Any]) -> dict[str, Any]:
    return await asset_components.update_asset_component(self.session, self.company, self.id, self.roof, patch)

  async def add(self, component: dict[str, Any]) -> dict[str, Any]:
    return await asset_components.add_asset_component(self.session, self.company, self.seed.user_id, self.id, component)

  async def register(self) -> dict[str, dict[str, Any]]:
    asset = await get_asset(self.session, self.company, self.id)
    assert asset is not None
    return {component["name"]: component for component in asset["components"]}


async def insert_whole_building(session: AsyncSession, seed: Seeded) -> UUID:
  asset_id = uuid4()
  await run(
    session,
    """
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months,
                          depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account)
      VALUES (:id, :u, :c, 'Fastighet', 'building', '2024-01-01', 1000000, 0, 600, 'linear', '1110', '1119', '7821')
    """,
    id=asset_id,
    u=seed.user_id,
    c=seed.company_id,
  )
  return asset_id


@pytest_asyncio.fixture
async def building(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Building:
  """A building of two components from 2024: tak 200 000 over 25 years, stomme 800 000 over 100."""
  fake_engine_owner_stubs(monkeypatch)
  seed = await seed_company(session)
  await insert_accounts(session, seed.company_id, seed.user_id, "1110", "1119", "7821", "7972")
  years = {2026: seed.fiscal_period_id}
  for year in (2025, 2024, 2027):
    start, end = date(year, 1, 1), date(year, 12, 31)
    years[year] = await insert_fiscal_period(session, seed.user_id, seed.company_id, name=str(year), period_start=start, period_end=end)
  asset_id = await insert_whole_building(session, seed)
  acquired = date(2024, 1, 1)
  roof = await insert_component(session, seed, asset_id, "Tak", 200_000, 300, acquired=acquired, sort=0)
  frame = await insert_component(session, seed, asset_id, "Stomme", 800_000, 1200, acquired=acquired, sort=1)
  return Building(session, seed, years, str(asset_id), str(roof), str(frame))


@pytest_asyncio.fixture
async def depreciated(building: Building) -> Building:
  """The building with 2024 and 2025 depreciated."""
  await building.depreciate(2024)
  await building.depreciate(2025)
  return building


class TestPreview:
  async def test_charges_the_component_to_the_date_clears_it_and_books_the_carrying_amount_as_a_loss(self, depreciated: Building) -> None:
    plan = (await depreciated.preview(new_component=NEW_ROOF))["plan"]
    # 181 of 365 days of the 8 000 kr year.
    assert (plan["depreciation_to_date"], plan["accumulated_cleared"], plan["carrying_amount"]) == (3_967, 19_967, 180_033)
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in plan["lines"]] == [
      ("7821", 3_967, 0),
      ("1119", 0, 3_967),
      ("1119", 19_967, 0),
      ("1110", 0, 200_000),
      ("7972", 180_033, 0),
    ]
    assert sum(line["debit_amount"] - line["credit_amount"] for line in plan["lines"]) == 0

  async def test_refuses_while_an_earlier_year_is_still_to_be_depreciated(self, building: Building) -> None:
    await building.depreciate(2024)
    with pytest.raises(AssetComponentReplacementBlockedError) as refused:
      await building.preview()
    assert refused.value.reason == "earlier_year_unposted"

  async def test_refuses_a_mid_year_replacement_once_the_year_is_depreciated(self, depreciated: Building) -> None:
    await depreciated.depreciate(2026)
    with pytest.raises(AssetComponentReplacementBlockedError) as refused:
      await depreciated.preview()
    assert refused.value.reason == "year_depreciated"

  async def test_refuses_taking_off_the_last_component_without_a_replacement(self, building: Building) -> None:
    await asset_components.delete_asset_component(building.session, building.company, building.id, building.frame)
    with pytest.raises(AssetComponentReplacementBlockedError) as refused:
      await building.preview()
    assert refused.value.reason == "last_component"

  async def test_an_asset_or_a_component_that_is_not_there(self, building: Building) -> None:
    session, company, given = building.session, building.company, building.replacing()
    with pytest.raises(AssetNotFoundError):
      await asset_components.preview_component_replacement(session, company, str(uuid4()), building.roof, given)
    with pytest.raises(AssetNotFoundError):
      await asset_components.preview_component_replacement(session, (await seed_company(session)).company_id, building.id, building.roof, given)
    with pytest.raises(AssetComponentNotFoundError):
      await asset_components.preview_component_replacement(session, company, building.id, str(uuid4()), given)


class TestReplace:
  async def test_drafts_a_system_entry_and_commits_it_with_the_register_change_in_one_rpc(self, depreciated: Building, monkeypatch: pytest.MonkeyPatch) -> None:
    drafts: list[tuple[Any, ...]] = []
    commits: list[tuple[Any, ...]] = []

    async def draft(*args: Any, **_: Any) -> dict[str, Any]:
      drafts.append(args)
      return {"id": "je-new", "fiscal_period_id": args[3]["fiscal_period_id"]}

    async def commit(*args: Any, **_: Any) -> dict[str, Any]:
      commits.append(args)
      return {"entry": {"id": "je-new"}, "newComponentId": "comp-new"}

    monkeypatch.setattr(engine, "create_draft_entry", draft)
    monkeypatch.setattr(engine, "commit_asset_component_replacement", commit)
    result = await depreciated.replace(new_component={**NEW_ROOF, "name": " Nytt tak "})
    drafted = drafts[0][3]
    assert (drafted["fiscal_period_id"], drafted["entry_date"], drafted["source_type"]) == (str(depreciated.years[2026]), "2026-06-30", "system")
    assert drafted["description"] == "Utbyte av komponent: Fastighet, Tak"
    assert commits[0][4] == {
      "asset_id": depreciated.id,
      "component_id": depreciated.roof,
      "derecognised_at": "2026-06-30",
      "depreciation_to_date": 3_967,
      "accumulated_cleared": 19_967,
      "new_component": {
        "name": "Nytt tak",
        "cost": 250_000,
        "useful_life_months": 360,
        "salvage_value": 0,
        "acquisition_date": None,
        "depreciation_start_date": None,
      },
    }
    assert result["new_component_id"] == "comp-new"

  async def test_posts_the_voucher_and_the_register_follows(self, depreciated: Building) -> None:
    result = await depreciated.replace(new_component=NEW_ROOF)
    assert result["entry"]["status"] == "posted"
    assert result["asset"]["acquisition_cost"] == 1_050_000
    register = {component["name"]: component for component in result["asset"]["components"]}
    assert (register["Tak"]["derecognised_at"], register["Tak"]["derecognition_journal_entry_id"]) == ("2026-06-30", result["entry"]["id"])
    new = register["Nytt tak"]
    assert (new["id"], new["replaces_component_id"], new["acquisition_date"]) == (result["new_component_id"], depreciated.roof, "2026-06-30")
    with pytest.raises(AssetComponentReplacementBlockedError) as refused:
      await depreciated.replace(new_component=NEW_ROOF)
    assert refused.value.reason == "not_active"

  async def test_scraps_a_component_without_a_replacement(self, depreciated: Building) -> None:
    result = await depreciated.replace()
    assert (result["new_component_id"], result["asset"]["acquisition_cost"]) == (None, 800_000)

  async def test_the_event_is_an_asset_leaving_the_books_in_part_for_nothing(self) -> None:
    basis = {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": "op-1"}}
    event = component_replacement_business_event("a-1", "2026-06-30", basis)  # type: ignore[arg-type]
    assert event["mappingVersion"].startswith("se.asset-component-replacement@")
    assert {key: event[key] for key in ("kind", "category", "occurredOn", "subject", "amount", "amountSek", "pendingOperationId")} == {  # type: ignore[literal-required]
      "kind": "asset.disposed",
      "category": None,
      "occurredOn": "2026-06-30",
      "subject": {"type": "asset", "id": "a-1"},
      "amount": 0,
      "amountSek": 0,
      "pendingOperationId": "op-1",
    }
    assert event["evidence"] == basis


class TestTheRegister:
  async def test_adds_a_tillkommande_component_after_the_last_one(self, building: Building) -> None:
    asset = await building.add(LIFT)
    assert asset["acquisition_cost"] == 1_050_000
    lift = (await building.register())["Hiss"]
    assert (lift["cost"], lift["sort_order"], lift["acquisition_date"], lift["user_id"]) == (50_000, 2, "2024-01-01", str(building.seed.user_id))

  async def test_refuses_a_component_on_an_asset_without_components_and_one_that_is_invalid(self, building: Building) -> None:
    whole = str(await insert_whole_building(building.session, building.seed))
    with pytest.raises(AssetComponentsInvalidError, match="Dela upp hela anskaffningsvärdet"):
      await asset_components.add_asset_component(building.session, building.company, building.seed.user_id, whole, LIFT)
    with pytest.raises(AssetComponentsInvalidError):
      await building.add({**LIFT, "salvage_value": Decimal(60_000)})

  async def test_writes_only_the_fields_that_changed_so_a_re_estimate_passes_a_posted_basis(
    self, depreciated: Building, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    written: list[dict[str, Any]] = []
    update = repository.update_asset_component

    async def recorded(*args: Any) -> None:
      written.append(args[-1])
      await update(*args)

    monkeypatch.setattr(repository, "update_asset_component", recorded)
    before = (await depreciated.register())["Tak"]
    await depreciated.update({"useful_life_months": 240, "cost": Decimal(200_000)})
    assert written == [{"useful_life_months": 240}]
    after = (await depreciated.register())["Tak"]
    assert {key for key in after if after[key] != before[key]} <= {"useful_life_months", "updated_at"}
    assert after["useful_life_months"] == 240
    await depreciated.update({"useful_life_months": None})
    assert (await depreciated.register())["Tak"]["useful_life_months"] is None
    # None leaves a field that cannot be cleared.
    await depreciated.update({"name": None, "cost": None})
    assert (await depreciated.register())["Tak"]["cost"] == 200_000

  async def test_a_component_on_the_books_keeps_its_basis_and_its_row(self, depreciated: Building) -> None:
    session, company = depreciated.session, depreciated.company
    with pytest.raises(AssetCorrectionBlockedError) as refused:
      await depreciated.update({"cost": Decimal(210_000)})
    assert refused.value.reason == "depreciation_posted"
    with pytest.raises(AssetCorrectionBlockedError):
      await asset_components.delete_asset_component(session, company, depreciated.id, depreciated.roof)
    # The refused writes left the request's transaction usable.
    assert set(await depreciated.register()) == {"Tak", "Stomme"}

  async def test_corrects_and_removes_a_component_that_never_reached_the_books(self, building: Building) -> None:
    corrected = await building.update({"cost": Decimal(210_000), "name": " Yttertak "})
    assert corrected["acquisition_cost"] == 1_010_000
    assert set(await building.register()) == {"Yttertak", "Stomme"}
    left = await asset_components.delete_asset_component(building.session, building.company, building.id, building.roof)
    assert left["acquisition_cost"] == 800_000

  async def test_a_disposed_asset_is_left_alone(self, building: Building) -> None:
    await run(building.session, "UPDATE assets SET disposed_at = '2026-05-01', disposed_proceeds = 0 WHERE id = :a", a=UUID(building.id))
    with pytest.raises(AssetAlreadyDisposedError):
      await building.add(LIFT)


class TestReversal:
  async def test_the_storno_of_a_replacement_puts_the_component_back(self, depreciated: Building) -> None:
    entry = (await depreciated.replace(new_component=NEW_ROOF))["entry"]
    await engine.reverse_entry(depreciated.session, depreciated.company, depreciated.seed.user_id, entry["id"])
    register = await depreciated.register()
    roof = register["Tak"]
    assert (roof["derecognised_at"], roof["derecognition_journal_entry_id"], roof["derecognition_depreciation"]) == (None, None, 0)
    # The component that replaced it stays: its expenditure is still on the asset account.
    assert register["Nytt tak"]["derecognised_at"] is None

  @pytest.mark.parametrize("year", [2026, 2027])
  async def test_is_refused_once_that_year_or_a_later_one_is_depreciated(self, depreciated: Building, year: int) -> None:
    entry = (await depreciated.replace())["entry"]
    await insert_schedule(depreciated, year)
    with pytest.raises(AssetComponentReversalBlockedError):
      await engine.reverse_entry(depreciated.session, depreciated.company, depreciated.seed.user_id, entry["id"])
    assert await scalar(depreciated.session, "SELECT status FROM journal_entries WHERE id = CAST(:e AS uuid)", e=entry["id"]) == "posted"

  async def test_a_voucher_that_replaced_nothing_passes(self, depreciated: Building) -> None:
    entry = await scalar(depreciated.session, "SELECT journal_entry_id FROM depreciation_schedules WHERE asset_id = :a LIMIT 1", a=UUID(depreciated.id))
    await assert_component_replacement_reversible(depreciated.session, depreciated.company, entry)
    await assert_value_adjustment_reversible(depreciated.session, depreciated.company, entry)


async def insert_schedule(building: Building, year: int) -> None:
  """The asset's depreciation of a year, posted by a voucher."""
  session, seed = building.session, building.seed
  period = building.years[year]
  in_year = Seeded(seed.user_id, seed.company_id, period)
  entry = await insert_posted_journal_entry(session, in_year, voucher_number=900 + year % 100, entry_date=date(year, 12, 31))
  await run(session, "SET LOCAL session_replication_role = replica")
  await run(
    session,
    """
      INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
      VALUES (:u, :c, :a, :fp, 8000, :e, now())
    """,
    u=seed.user_id,
    c=seed.company_id,
    a=UUID(building.id),
    fp=period,
    e=entry,
  )
  await run(session, "SET LOCAL session_replication_role = origin")


class TestWriteDownReversal:
  async def write_down(self, building: Building, year: int, number: int, status: str = "posted") -> UUID:
    session, seed = building.session, building.seed
    in_year = Seeded(seed.user_id, seed.company_id, building.years[year])
    entry = await insert_posted_journal_entry(session, in_year, voucher_number=number, entry_date=date(year, 12, 31))
    await run(
      session,
      """
        INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, component_id, kind, adjustment_date, fiscal_period_id, amount, reason,
                                             expense_account, accumulated_account, journal_entry_id)
        VALUES (:u, :c, :a, :k, 'impairment', :day, :fp, 1000, 'Nedskrivning', '7720', '1118', :e)
      """,
      u=seed.user_id,
      c=seed.company_id,
      a=UUID(building.id),
      k=UUID(building.roof),
      day=date(year, 12, 31),
      fp=in_year.fiscal_period_id,
      e=entry,
    )
    if status != "posted":
      await run(session, "UPDATE journal_entries SET status = :s WHERE id = :e", s=status, e=entry)
    return entry

  async def refused(self, building: Building, entry: UUID) -> bool:
    try:
      await assert_value_adjustment_reversible(building.session, building.company, entry)
    except AssetValueAdjustmentReversalBlockedError:
      return True
    return False

  async def test_only_depreciation_of_a_later_year_stands_in_the_way(self, building: Building) -> None:
    entry = await self.write_down(building, 2025, 1)
    await insert_schedule(building, 2025)
    assert not await self.refused(building, entry)
    await insert_schedule(building, 2026)
    assert await self.refused(building, entry)

  async def test_a_later_write_down_must_be_undone_first(self, building: Building) -> None:
    first = await self.write_down(building, 2025, 1)
    await self.write_down(building, 2026, 1, status="reversed")
    assert not await self.refused(building, first)
    last = await self.write_down(building, 2027, 1)
    assert await self.refused(building, first)
    assert not await self.refused(building, last)

  async def test_a_disposal_must_be_undone_first(self, building: Building) -> None:
    entry = await self.write_down(building, 2025, 1)
    await run(building.session, "UPDATE assets SET disposed_at = '2026-05-01', disposed_proceeds = 0 WHERE id = :a", a=UUID(building.id))
    assert await self.refused(building, entry)
