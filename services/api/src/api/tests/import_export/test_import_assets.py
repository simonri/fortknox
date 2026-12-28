"""Port of src/extensions/general/arcim-migration/lib/__tests__/import-assets.test.ts.

The register is read through the real Fortnox client over a stand-in transport and compared with real asset rows; the
consent and create_asset are stand-ins, as in the TS."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.auth import rate_limit_http
from api.closing import service as closing_service
from api.closing.asset_service import create_asset
from api.common import fetch as fetch_module
from api.migration_providers import import_assets, provider_client
from api.migration_providers.fortnox_client import FortnoxClient
from api.migration_providers.import_assets import (
  FALLBACK_USEFUL_LIFE_MONTHS,
  FortnoxAssetScopesRequiredError,
  MappedAsset,
  category_for_asset_account,
  fetch_fortnox_asset_preview,
  fortnox_asset_marker,
  fortnox_number_from_notes,
  import_provider_assets,
  is_importable_status,
  map_fortnox_asset,
  months_between,
  resolve_asset_type,
)
from api.migration_providers.provider_errors import FortnoxApiError
from api.models.user import User
from api.tests.import_export.arcim import Fakes, insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

EQUIPMENT_TYPE = {"Id": 1, "Number": "INV", "Description": "Inventarier", "AccountAsset": 1220, "AccountDepreciation": 1229, "AccountValueLoss": 7832}
LAPTOP = {
  "Number": "A-1",
  "Description": "MacBook Pro",
  "AcquisitionDate": "2024-03-01",
  "AcquisitionStart": "2024-03-01",
  "AcquisitionValue": 30000,
  "DepreciationFinal": "2027-03-01",
  "DepreciatedTo": "2026-06-30",
  "Status": "ACTIVE",
  "TypeId": 1,
}
DEVELOPMENT = {"Id": 7, "Number": "1300", "Description": "Utveckling", "AccountAsset": 1010, "AccountDepreciation": 1019, "AccountValueLoss": 7811}
PROJECT = {
  "Number": "6",
  "Description": "Utvecklingsprojekt",
  "AcquisitionDate": "2026-05-28",
  "AcquisitionStart": "2026-05-01",
  "AcquisitionValue": 3_500_000,
  "DepreciationFinal": "2031-04-30",
}


def mapped(asset: dict[str, Any], asset_type: Any) -> MappedAsset:
  result = map_fortnox_asset(asset, asset_type)
  assert result is not None
  return result


class TestCategoryForAssetAccount:
  @pytest.mark.parametrize(
    ("account", "category"),
    [
      ("1030", "immaterial"),
      ("1110", "building"),
      ("1150", "land_improvement"),
      ("1210", "machinery"),
      ("1220", "equipment"),
      ("1240", "vehicle"),
      ("1250", "computer"),
      ("1280", "other_tangible"),
    ],
  )
  def test_maps_bas_classes_to_categories_per_the_assets_table_ranges(self, account: str, category: str) -> None:
    assert category_for_asset_account(account) == category

  @pytest.mark.parametrize("account", ["1930", "12", None])
  def test_rejects_non_asset_accounts_and_malformed_strings(self, account: str | None) -> None:
    assert category_for_asset_account(account) is None


class TestMonthsBetween:
  def test_computes_whole_months_and_never_returns_less_than_1(self) -> None:
    assert months_between("2024-03-01", "2027-03-01") == 36
    assert months_between("2024-01-01", "2024-01-15") == 1

  def test_counts_a_mid_month_plan_as_the_whole_60_months(self) -> None:
    assert months_between("2026-05-01", "2031-04-30") == 60
    assert months_between("2026-05-28", "2031-04-30") == 60
    assert months_between("2026-05-28", "2031-05-01") == 60

  def test_reads_both_end_date_conventions_the_same_way(self) -> None:
    assert months_between("2026-05-01", "2031-04-30") == months_between("2026-05-01", "2031-05-01")

  def test_keeps_a_whole_month_plan_unchanged(self) -> None:
    assert months_between("2024-03-01", "2027-03-01") == 36

  def test_never_returns_less_than_a_month(self) -> None:
    assert months_between("2026-05-01", "2026-05-01") == 1


class TestIsImportableStatus:
  @pytest.mark.parametrize("status", ["ACTIVE", "FULLY_DEPRECIATED", None])
  def test_keeps_active_and_fully_depreciated_assets(self, status: str | None) -> None:
    assert is_importable_status(status) is True

  @pytest.mark.parametrize("status", ["SOLD", "SCRAPPED", "DELETED", "VOIDED", "CANCELLED", "CANCELED", "NOT_ACTIVE", "SÅLD"])
  def test_drops_sold_scrapped_deleted_voided_and_not_yet_active_assets(self, status: str) -> None:
    assert is_importable_status(status) is False


class TestMapFortnoxAsset:
  def test_maps_a_fortnox_asset_with_its_type_accounts(self) -> None:
    result = mapped(LAPTOP, EQUIPMENT_TYPE)
    notes = result["notes"]
    assert result == {
      "name": "MacBook Pro",
      "category": "equipment",
      "acquisition_date": "2024-03-01",
      "acquisition_cost": Decimal(30000),
      "useful_life_months": 36,
      "bas_asset_account": "1220",
      "bas_accumulated_account": "1229",
      "bas_expense_account": "7832",
      "notes": notes,
    }
    assert isinstance(result["acquisition_cost"], Decimal)
    assert "A-1" in notes
    assert "2026-06-30" in notes

  def test_falls_back_to_the_k2_schablon_when_no_depreciation_window_exists(self) -> None:
    assert mapped({**LAPTOP, "DepreciationFinal": None}, EQUIPMENT_TYPE)["useful_life_months"] == FALLBACK_USEFUL_LIFE_MONTHS

  def test_drops_account_overrides_that_are_not_shaped_like_the_expected_bas_class(self) -> None:
    result = mapped(LAPTOP, {**EQUIPMENT_TYPE, "AccountDepreciation": 7832, "AccountValueLoss": 1229})
    assert "bas_accumulated_account" not in result
    assert "bas_expense_account" not in result

  @pytest.mark.parametrize("missing", [{"AcquisitionValue": 0}, {"AcquisitionDate": None, "AcquisitionStart": None}])
  def test_reports_assets_without_value_or_date_as_unsupported(self, missing: dict[str, Any]) -> None:
    assert map_fortnox_asset({**LAPTOP, **missing}, EQUIPMENT_TYPE) is None


class TestFortnoxNumberFromNotes:
  def test_round_trips_the_marker_and_tolerates_surrounding_text(self) -> None:
    assert fortnox_number_from_notes(fortnox_asset_marker("A-1")) == "A-1"
    assert fortnox_number_from_notes(f"{fortnox_asset_marker('7')} Avskriven t.o.m. 2026-06-30.") == "7"
    assert fortnox_number_from_notes("Egen anteckning utan markör") is None
    assert fortnox_number_from_notes(None) is None


class TestResolveAssetType:
  TYPES = (DEVELOPMENT,)
  BY_ID = {7: DEVELOPMENT}

  def test_finds_the_type_by_id_when_the_payload_carries_one(self) -> None:
    assert resolve_asset_type({"TypeId": 7}, self.BY_ID, self.TYPES) is DEVELOPMENT

  def test_finds_the_type_by_its_label_when_no_id_is_given(self) -> None:
    assert resolve_asset_type({"Type": "1300 - Utveckling"}, self.BY_ID, self.TYPES) is DEVELOPMENT

  @pytest.mark.parametrize("label", ["1300", "Utveckling"])
  def test_accepts_the_number_or_the_description_alone(self, label: str) -> None:
    assert resolve_asset_type({"Type": label}, self.BY_ID, self.TYPES) is DEVELOPMENT

  def test_ignores_case_and_surrounding_space(self) -> None:
    assert resolve_asset_type({"Type": "  utveckling "}, self.BY_ID, self.TYPES) is DEVELOPMENT

  @pytest.mark.parametrize("asset", [{"Type": "Något annat"}, {}])
  def test_returns_nothing_when_neither_id_nor_label_matches(self, asset: dict[str, Any]) -> None:
    assert resolve_asset_type(asset, self.BY_ID, self.TYPES) is None

  def test_puts_the_asset_on_the_type_accounts_once_the_type_is_found(self) -> None:
    """Rather than on the category default: a register whose ledger sits on 1010 arrived on 1290."""
    label = {"Type": "1300 - Utveckling"}
    result = mapped({**PROJECT, **label}, resolve_asset_type(label, self.BY_ID, self.TYPES))
    assert (result.get("bas_asset_account"), result["category"], result["useful_life_months"]) == ("1010", "immaterial", 60)

  @pytest.mark.parametrize("label", ["1300 - Utveckling", "1300- Utveckling", "1300 -Utveckling", "1300-Utveckling", "  1300  -  Utveckling  "])
  def test_ignores_how_the_label_is_spaced(self, label: str) -> None:
    assert resolve_asset_type({"Type": label}, {}, self.TYPES) is DEVELOPMENT

  def test_keeps_the_type_accounts_once_resolved_from_an_oddly_spaced_label(self) -> None:
    label = {"Type": "1300-Utveckling"}
    result = mapped({**PROJECT, **label}, resolve_asset_type(label, {}, self.TYPES))
    accounts = (result.get("bas_asset_account"), result.get("bas_accumulated_account"), result.get("bas_expense_account"))
    assert accounts == ("1010", "1019", "7811")


class TestResolveAssetTypeRefusesToGuess:
  def test_returns_nothing_when_two_types_share_the_number_the_label_names(self) -> None:
    types = [DEVELOPMENT, {**DEVELOPMENT, "Id": 2, "Description": "Programvara"}]
    assert resolve_asset_type({"Type": "1300"}, {}, types) is None

  def test_returns_nothing_when_two_types_share_the_description_the_label_names(self) -> None:
    types = [{**DEVELOPMENT, "Number": "1220", "Description": "Inventarier"}, {**DEVELOPMENT, "Number": "1230", "Description": "Inventarier"}]
    assert resolve_asset_type({"Type": "Inventarier"}, {}, types) is None

  def test_still_resolves_on_the_combined_form_when_only_the_number_is_shared(self) -> None:
    types = [DEVELOPMENT, {**DEVELOPMENT, "Id": 2, "Description": "Programvara"}]
    assert resolve_asset_type({"Type": "1300 - Programvara"}, {}, types) is types[1]


def refused() -> httpx.Response:
  message = "Det finns ingen aktiv licens för önskat scope."
  return httpx.Response(400, json={"ErrorInformation": {"error": 1, "message": message, "code": 2001101}})


@pytest.fixture
def fortnox(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[httpx.Request]]:
  """`fortnox(assets, types)` serves the two registers; a callable answers every request. Returns the requests seen."""
  monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)
  monkeypatch.setattr(import_assets, "_fortnox_client", FortnoxClient())
  requests: list[httpx.Request] = []

  def install(assets: list[dict[str, Any]] | Callable[[], httpx.Response], types: list[dict[str, Any]] | None = None) -> list[httpx.Request]:
    def handler(request: httpx.Request) -> httpx.Response:
      requests.append(request)
      if callable(assets):
        return assets()
      is_types = request.url.path == "/3/assets/types"
      return httpx.Response(200, json={"Types": [EQUIPMENT_TYPE] if types is None else types} if is_types else {"Assets": assets})

    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None))
    return requests

  return install


@pytest.mark.asyncio
class TestImportProviderAssets:
  @pytest_asyncio.fixture(autouse=True)
  async def _seed(self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user_id, self.company_id = session, user.id, company
    self.fakes = Fakes(monkeypatch)
    self.fakes.patch(provider_client, "resolve_consent", {"consent": {"provider": "fortnox"}, "accessToken": "token-1"})
    self.create_asset = self.fakes.patch(closing_service, "create_asset", {"id": "asset-1"})

  async def run(self) -> Any:
    return await import_provider_assets(self.session, company_id=self.company_id, user_id=self.user_id, consent_id="consent-1")

  async def existing(self, name: str, notes: str | None) -> None:
    await insert_row(
      self.session,
      "assets",
      user_id=self.user_id,
      company_id=self.company_id,
      name=name,
      category="equipment",
      acquisition_date=date(2024, 3, 1),
      acquisition_cost=30000,
      useful_life_months=36,
      bas_asset_account="1220",
      bas_accumulated_account="1229",
      bas_expense_account="7832",
      notes=notes,
    )

  async def journal_entries(self) -> int:
    return (await self.session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": self.company_id})).scalar_one()

  async def test_imports_active_assets_and_never_touches_the_journal(self, fortnox: Any) -> None:
    requests = fortnox([LAPTOP, {**LAPTOP, "Number": "A-2", "Description": "Skrivbord", "Status": "SOLD"}])
    assert await self.run() == {"total": 2, "imported": 1, "skipped": 1, "skipReasons": {"inactive": 1}}
    assert self.create_asset.args == [(self.company_id, self.user_id, map_fortnox_asset(LAPTOP, EQUIPMENT_TYPE))]
    assert {request.headers["Authorization"] for request in requests} == {"Bearer token-1"}
    assert await self.journal_entries() == 0

  async def test_skips_an_already_imported_asset_by_its_fortnox_number_even_after_a_rename(self, fortnox: Any) -> None:
    await self.existing("Bärbar dator (byt namn)", fortnox_asset_marker("A-1"))
    fortnox([LAPTOP])
    assert await self.run() == {"total": 1, "imported": 0, "skipped": 1, "skipReasons": {"duplicate": 1}}
    assert self.create_asset.calls == []

  async def test_falls_back_to_name_and_acquisition_date_for_rows_without_a_marker(self, fortnox: Any) -> None:
    await self.existing("MacBook Pro", None)
    fortnox([{**LAPTOP, "Number": None}])
    assert await self.run() == {"total": 1, "imported": 0, "skipped": 1, "skipReasons": {"duplicate": 1}}
    assert self.create_asset.calls == []

  async def test_skips_a_numbered_asset_colliding_with_a_markerless_existing_row_on_name_and_date(self, fortnox: Any) -> None:
    await self.existing("MacBook Pro", None)
    fortnox([LAPTOP])
    assert await self.run() == {"total": 1, "imported": 0, "skipped": 1, "skipReasons": {"duplicate": 1}}
    assert self.create_asset.calls == []

  async def test_imports_two_assets_sharing_name_and_date_when_their_fortnox_numbers_differ(self, fortnox: Any) -> None:
    fortnox([LAPTOP, {**LAPTOP, "Number": "A-9"}])
    assert await self.run() == {"total": 2, "imported": 2, "skipped": 0, "skipReasons": {}}
    assert len(self.create_asset.calls) == 2

  async def test_raises_the_scopes_error_on_a_scope_or_licence_refusal(self, fortnox: Any) -> None:
    fortnox(refused)
    with pytest.raises(FortnoxAssetScopesRequiredError):
      await self.run()
    assert self.create_asset.calls == []

  async def test_returns_none_for_providers_without_an_asset_register_api(self, fortnox: Any) -> None:
    requests = fortnox([LAPTOP])
    self.fakes.resolve_consent.answer = {"consent": {"provider": "visma"}, "accessToken": "token-2"}
    assert await self.run() is None
    assert requests == []

  async def test_counts_a_per_asset_insert_failure_without_aborting_the_step(self, fortnox: Any) -> None:
    fortnox([LAPTOP, {**LAPTOP, "Number": "A-3", "Description": "Server"}])
    self.create_asset.once = [RuntimeError("insert failed")]
    with capture_logs() as logs:
      result = await self.run()
    assert result == {"total": 2, "imported": 1, "skipped": 1, "skipReasons": {"failed": 1}, "errorSample": "insert failed"}
    assert [(entry["event"], entry["entityId"]) for entry in logs] == [("failed to import an asset", "A-1")]

  async def test_a_statement_the_database_refuses_leaves_the_rest_of_the_step_working(self, fortnox: Any) -> None:
    async def refuse(*_args: Any) -> None:
      await self.session.execute(text("INSERT INTO assets (name) VALUES (NULL)"))

    fortnox([LAPTOP, {**LAPTOP, "Number": "A-3"}])
    self.create_asset.answer = refuse
    result = await self.run()
    assert (result["skipReasons"], result["skipped"]) == ({"failed": 2}, 2)
    assert await self.journal_entries() == 0

  async def test_says_when_an_asset_landed_on_its_category_default_accounts(self, fortnox: Any) -> None:
    fortnox([LAPTOP, {**LAPTOP, "Number": "A-4", "AcquisitionValue": 0}], types=[])
    assert await self.run() == {"total": 2, "imported": 1, "skipped": 1, "skipReasons": {"typeUnresolved": 1, "unsupported": 1}}

  async def test_the_imported_asset_is_a_register_row(self, fortnox: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(closing_service, "create_asset", create_asset)
    fortnox([LAPTOP])
    assert await self.run() == {"total": 1, "imported": 1, "skipped": 0, "skipReasons": {}}
    assert await self.run() == {"total": 1, "imported": 0, "skipped": 1, "skipReasons": {"duplicate": 1}}
    row = (await self.session.execute(text("SELECT name, acquisition_cost, bas_asset_account FROM assets WHERE company_id = :c"), {"c": self.company_id})).one()
    assert tuple(row) == ("MacBook Pro", Decimal(30000), "1220")


@pytest.mark.asyncio
class TestFetchFortnoxAssetPreview:
  async def test_counts_the_register_and_what_the_migration_would_import(self, fortnox: Any) -> None:
    fortnox([LAPTOP, {**LAPTOP, "Status": None, "StatusId": "SOLD"}])
    assert await fetch_fortnox_asset_preview("token") == {"total": 2, "importable": 1}

  async def test_is_none_without_the_scope_and_raises_any_other_failure(self, fortnox: Any) -> None:
    fortnox(refused)
    assert await fetch_fortnox_asset_preview("token") is None
    fortnox(lambda: httpx.Response(404, text="missing"))
    with pytest.raises(FortnoxApiError):
      await fetch_fortnox_asset_preview("token")
