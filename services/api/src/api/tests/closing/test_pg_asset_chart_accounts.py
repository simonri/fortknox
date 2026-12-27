"""A register row may not point at an account the company's chart lacks, and the category default follows the company's
own chart (src/lib/bokslut/assets/__tests__/asset-chart-accounts.test.ts: chartAwareDefaultAccounts,
unusableAssetAccounts, ensureCompanyImpairmentAccount and the gate; the register's writes are in test_pg_asset_service.py)."""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping.service import AccountsNotInChartError
from api.closing.asset_api import (
  AssetGateError,
  check_create_asset_gates,
  check_update_asset_gates,
  load_posted_depreciation_asset_ids,
  resolve_create_accounts,
)
from api.closing.asset_chart_accounts import chart_aware_default_accounts, ensure_company_impairment_account, unusable_asset_accounts
from api.closing.asset_register import DEFAULT_ACCOUNTS_BY_CATEGORY, AssetCorrectionBlockedError
from api.closing.service import list_assets
from api.tests.assets.pg_assets import commit_depreciation, insert_asset, insert_building, insert_component, insert_depreciation_draft, run
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPUTER = DEFAULT_ACCOUNTS_BY_CATEGORY["computer"]  # 1224 / 1229 / 7832
LEGACY = {"asset": "1250", "accumulated": "1259", "expense": "7835"}
LAPTOP = {"name": "Laptop", "category": "computer", "acquisition_date": "2026-10-01", "acquisition_cost": 20000, "useful_life_months": 36}


@pytest_asyncio.fixture
async def seed(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def set_chart(session: AsyncSession, seed: Seeded, active: list[str], inactive: list[str] | None = None) -> None:
  """The company's whole chart."""
  await run(session, "DELETE FROM chart_of_accounts WHERE company_id = :c", c=seed.company_id)
  for number in [*active, *(inactive or [])]:
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, :n, 'Konto', :class, 'asset', 'debit', :active)
      """),
      {"u": seed.user_id, "c": seed.company_id, "n": number, "class": int(number[0]), "active": number in active},
    )


async def insert_computer(session: AsyncSession, seed: Seeded, accounts: dict[str, str], *, created: str = "2025-01-01", disposed: bool = False) -> None:
  asset = await insert_building(
    session, seed, category="computer", asset_account=accounts["asset"], accumulated_account=accounts["accumulated"], expense_account=accounts["expense"]
  )
  await session.execute(
    text("UPDATE assets SET created_at = :at, disposed_at = :gone, disposed_proceeds = :proceeds WHERE id = :id"),
    {"id": asset, "at": date.fromisoformat(created), "gone": date(2026, 6, 30) if disposed else None, "proceeds": 0 if disposed else None},
  )


class TestChartAwareDefaultAccounts:
  async def default(self, session: AsyncSession, seed: Seeded) -> dict[str, str]:
    return await chart_aware_default_accounts(session, seed.company_id, "computer", COMPUTER)

  async def test_keeps_the_bas_2026_default_when_the_chart_has_all_three_accounts(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_computer(session, seed, LEGACY)
    await set_chart(session, seed, [*COMPUTER.values(), *LEGACY.values()])
    assert await self.default(session, seed) == COMPUTER

  async def test_follows_an_earlier_asset_of_the_category_when_the_default_is_not_in_the_chart(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_computer(session, seed, LEGACY)
    await set_chart(session, seed, ["1229", "7832", *LEGACY.values()])
    assert await self.default(session, seed) == LEGACY

  async def test_falls_back_to_the_default_when_no_earlier_asset_sits_on_active_accounts(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_computer(session, seed, LEGACY)
    await set_chart(session, seed, ["1229", "7832", "1250", "1259"], ["7835"])
    assert await self.default(session, seed) == COMPUTER

  async def test_leaves_the_framework_driven_intangible_default_alone(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, [])
    defaults = {"asset": "1090", "accumulated": "1099", "expense": "7810"}
    assert await chart_aware_default_accounts(session, seed.company_id, "immaterial", defaults) is defaults

  async def test_the_newest_asset_still_on_the_books_wins(self, session: AsyncSession, seed: Seeded) -> None:
    newer = {"asset": "1240", "accumulated": "1249", "expense": "7834"}
    gone = {"asset": "1216", "accumulated": "1219", "expense": "7831"}
    await insert_computer(session, seed, LEGACY, created="2024-01-01")
    await insert_computer(session, seed, newer, created="2025-01-01")
    await insert_computer(session, seed, gone, created="2025-06-01", disposed=True)
    other = await seed_company(session)
    await insert_computer(session, other, gone, created="2025-07-01")
    await set_chart(session, seed, [*LEGACY.values(), *newer.values(), *gone.values()])
    assert await self.default(session, seed) == newer


async def test_unusable_accounts_are_the_inactive_and_the_missing_that_are_not_in_bas(session: AsyncSession, seed: Seeded) -> None:
  await set_chart(session, seed, ["1229"], ["7839"])
  assert await unusable_asset_accounts(session, seed.company_id, ["1224", "1229", "7839", "7833", "7839"]) == ["7839", "7833"]


class TestEnsureCompanyImpairmentAccount:
  async def chart(self, session: AsyncSession, seed: Seeded) -> list[dict[str, Any]]:
    rows = await session.execute(text("SELECT * FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"), {"c": seed.company_id})
    return [dict(row) for row in rows.mappings()]

  async def test_adds_1128_beside_1129_in_the_post_forbattringsutgifter_pa_annans_fastighet(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, [])
    await ensure_company_impairment_account(session, seed.company_id, seed.user_id, "1128", "1129")
    (account,) = await self.chart(session, seed)
    name = "Ackumulerade nedskrivningar på förbättringsutgifter på annans fastighet"
    expected = {
      "user_id": seed.user_id,
      "company_id": seed.company_id,
      "account_number": "1128",
      "account_name": name,
      "account_class": 1,
      "account_group": "11",
      "account_type": "asset",
      "normal_balance": "credit",
      "sru_code": "7216",
      "k2_excluded": False,
      "plan_type": "full_bas",
      "is_active": True,
      "is_system_account": False,
      "description": name,
      "sort_order": 1128,
    }
    assert {key: account[key] for key in expected} == expected

  async def test_an_account_without_a_bas_sibling_is_named_by_its_number(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, [])
    await ensure_company_impairment_account(session, seed.company_id, seed.user_id, "1238", "1237")
    (account,) = await self.chart(session, seed)
    assert (account["account_name"], account["k2_excluded"]) == ("Ackumulerade nedskrivningar 1238", False)

  async def test_leaves_a_standard_bas_account_to_the_engine_and_an_active_account_alone(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, ["1128"])
    before = await self.chart(session, seed)
    await ensure_company_impairment_account(session, seed.company_id, seed.user_id, "1118", "1119")
    await ensure_company_impairment_account(session, seed.company_id, seed.user_id, "1128", "1129")
    assert await self.chart(session, seed) == before

  async def test_refuses_an_inactive_account_without_reactivating_it(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, [], ["1128"])
    before = await self.chart(session, seed)
    with pytest.raises(AccountsNotInChartError) as refused:
      await ensure_company_impairment_account(session, seed.company_id, seed.user_id, "1128", "1129")
    assert refused.value.accountNumbers == ["1128"]
    assert await self.chart(session, seed) == before


class TestCheckCreateAssetGates:
  async def test_refuses_at_staging_an_account_the_commit_would_refuse(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, ["1224", "1229"], ["7832"])
    gate = await check_create_asset_gates(session, seed.company_id, LAPTOP)
    assert gate
    assert (gate.code, gate.status, gate.details) == ("ACCOUNTS_NOT_IN_CHART", 422, {"account_numbers": ["7832"]})
    error = AssetGateError(gate)
    assert (str(error), error.code, error.status, error.message_en, error.details) == (gate.message_sv, gate.code, 422, gate.message_en, gate.details)
    assert str(error) == (
      "Konto 7832 är inaktiverat eller saknas i kontoplanen och kan inte läggas till automatiskt. Aktivera kontot i kontoplanen eller välj ett annat konto."
    )

  async def test_judges_the_framework_of_the_year_the_asset_is_acquired_in(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
    await run(
      session,
      "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id IN (SELECT id FROM fiscal_periods WHERE company_id = :c AND name = '2027')",
      c=seed.company_id,
    )
    body = {**LAPTOP, "k3_components": [{"name": "Skärm", "cost": 20000, "useful_life_months": 36}]}
    gate = await check_create_asset_gates(session, seed.company_id, body)
    assert gate
    assert (gate.code, gate.status) == ("K3_REQUIRED_FOR_COMPONENTS", 422)
    assert await check_create_asset_gates(session, seed.company_id, {**body, "acquisition_date": "2027-02-01"}) is None

  async def test_passes_when_the_missing_default_is_a_bas_account_the_create_will_add(self, session: AsyncSession, seed: Seeded) -> None:
    await set_chart(session, seed, ["1229", "7832"])
    assert await check_create_asset_gates(session, seed.company_id, LAPTOP) is None

  async def test_a_k2_company_may_not_choose_an_ej_k2_account(self, session: AsyncSession, seed: Seeded) -> None:
    licence = {**LAPTOP, "category": "immaterial"}
    assert await check_create_asset_gates(session, seed.company_id, licence) is None
    gate = await check_create_asset_gates(session, seed.company_id, {**licence, "bas_accumulated_account": "1019"})
    assert gate
    assert (gate.code, gate.status, gate.details) == ("K2_EXCLUDED_ACCOUNT", 422, {"account": "1019"})
    assert "BFNAR 2016:10 punkt 10.4" in gate.message_sv
    await run(session, "UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c", c=seed.company_id)
    neutral = await check_create_asset_gates(session, seed.company_id, {**licence, "bas_asset_account": "1010"})
    assert neutral
    assert "BFNAR" not in neutral.message_sv


async def test_a_preview_shows_the_overrides_and_the_companys_own_defaults(session: AsyncSession, seed: Seeded) -> None:
  await insert_computer(session, seed, LEGACY)
  await set_chart(session, seed, [*LEGACY.values()])
  accounts = await resolve_create_accounts(session, seed.company_id, {"category": "computer", "bas_asset_account": "1224"})
  assert accounts == {**LEGACY, "asset": "1224"}


class TestCheckUpdateAssetGates:
  async def existing(self, session: AsyncSession, seed: Seeded) -> dict[str, Any]:
    (asset,) = await list_assets(session, seed.company_id)
    return asset

  async def gate(self, session: AsyncSession, seed: Seeded, body: dict[str, Any]) -> tuple[str, int, dict[str, Any] | None] | None:
    failure = await check_update_asset_gates(session, seed.company_id, body, await self.existing(session, seed))
    return (failure.code, failure.status, failure.details) if failure else None

  async def test_a_legacy_asset_on_an_ej_k2_account_stays_editable(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_building(session, seed, category="immaterial", asset_account="1010", accumulated_account="1019", expense_account="7810")
    assert await self.gate(session, seed, {"name": "Nytt namn", "useful_life_months": 24, "k3_components": None}) is None
    refused = ("K2_EXCLUDED_ACCOUNT", 422, {"account": "1010"})
    # The row is judged as it ends up: one lawful account beside the excluded one is not enough.
    assert await self.gate(session, seed, {"bas_accumulated_account": "1099"}) == refused
    assert await self.gate(session, seed, {"bas_asset_account": "1090"}) == ("K2_EXCLUDED_ACCOUNT", 422, {"account": "1019"})
    # The category it already has realigns nothing.
    assert await self.gate(session, seed, {"category": "immaterial"}) == refused
    assert await self.gate(session, seed, {"category": "machinery"}) is None
    assert await self.gate(session, seed, {"category": "machinery", "bas_expense_account": "7831"}) == refused

  async def test_recategorising_to_an_intangible_lands_a_k2_company_on_the_acquired_pair(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_asset(session, seed)
    assert await self.gate(session, seed, {"category": "immaterial"}) is None

  async def test_components_need_k3_in_the_year_the_asset_is_acquired_in(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_asset(session, seed)
    body = {"k3_components": [{"name": "Motor", "cost": 60000, "useful_life_months": 60}, {"name": "Kaross", "cost": 40000, "useful_life_months": 120}]}
    assert await self.gate(session, seed, body) == ("K3_REQUIRED_FOR_COMPONENTS", 422, None)
    await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p", p=seed.fiscal_period_id)
    assert await self.gate(session, seed, body) is None
    # The sum is held against the cost the asset will have.
    failure = await check_update_asset_gates(session, seed.company_id, {**body, "acquisition_cost": 90000}, await self.existing(session, seed))
    assert failure
    assert (failure.code, failure.status, failure.details) == ("INVALID_K3_COMPONENTS", 400, {"field": "k3_components"})
    assert failure.message_sv == (
      "Komponenterna summerar till 100000 kr men tillgångens anskaffningsvärde är 90000 kr. Fördela hela anskaffningsvärdet på komponenterna."
    )

  async def test_a_disposed_assets_components_are_not_a_gate_failure(self, session: AsyncSession, seed: Seeded) -> None:
    await insert_asset(session, seed, disposed=True)
    await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p", p=seed.fiscal_period_id)
    with pytest.raises(AssetCorrectionBlockedError):
      await self.gate(session, seed, {"k3_components": [{"name": "Motor", "cost": 100000, "useful_life_months": 60}]})

  async def test_a_stored_component_is_known_by_its_id(self, session: AsyncSession, seed: Seeded) -> None:
    building = await insert_building(session, seed)
    await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p", p=seed.fiscal_period_id)
    roof = await insert_component(session, seed, building, "Tak", 1_000_000, 600)
    element = {"component_id": str(roof), "name": "Yttertak", "cost": 1_000_000, "useful_life_months": 480}
    assert await self.gate(session, seed, {"k3_components": [element]}) is None
    gate = await self.gate(session, seed, {"k3_components": [{**element, "component_id": str(building)}]})
    assert gate
    assert gate[0] == "INVALID_K3_COMPONENTS"


async def test_only_an_asset_with_a_posted_schedule_row_counts_as_depreciated(session: AsyncSession, seed: Seeded) -> None:
  posted, untouched = await insert_asset(session, seed), await insert_asset(session, seed, name="Truck")
  await commit_depreciation(session, seed, posted, await insert_depreciation_draft(session, seed))
  assert await load_posted_depreciation_asset_ids(session, seed.company_id, [str(posted), str(untouched)]) == {str(posted)}
  other = await seed_company(session)
  assert await load_posted_depreciation_asset_ids(session, other.company_id, [str(posted)]) == set()
