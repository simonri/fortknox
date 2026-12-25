"""Port of src/app/api/assets/__tests__/id.test.ts (26 cases, the it.each one parametrized over its six accounts):
GET/PATCH /assets/{id} and POST /assets through the real route context.

The asset service functions that hit Supabase (createAsset, getAsset, updateAsset) are replaced as the TS mocked
them. The K3 component cross-sum check runs the real validateComponents (closing's TS body while it is a stub), so
the regression case (a body that changes acquisition_cost and k3_components together must sum to the NEW cost) is
covered end to end; DEFAULT_ACCOUNTS_BY_CATEGORY and the K2 guard stay real too. Where the TS enqueued a companies
row and mocked frameworkOnDate, the company's accounting_framework (and entity_type) is set on the real row, which
framework_on_date reads for a company without fiscal years, or a fiscal year carries its own; a TS row without entity_type is the
default aktiebolag here, which none of those cases' assertions depend on.
"""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.closing import service as closing
from api.models.user import User
from api.tests.assets.conftest import replace, set_framework
from api.tests.bookkeeping.conftest import anonymous
from api.tests.fixtures.pg import insert_fiscal_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Route path ids are uuids: the route answers its 404 to anything else before it reads.
ASSET_1 = "050c55e7-6819-5316-bf30-fea729a331a0"
URL = f"/assets/{ASSET_1}"


class TestGetAsset:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_returns_404_when_the_asset_does_not_exist(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, closing, "get_asset", returns=None)
    response = await client.get(URL)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ASSET_NOT_FOUND"


def _create_body(**extra: object) -> dict[str, object]:
  return {"name": "Maskin", "category": "machinery", "acquisition_date": "2025-01-01", "acquisition_cost": 100_000, "useful_life_months": 60, **extra}


def _immaterial_body(asset: str, accumulated: str, *, name: str = "Utvecklingsprojekt", cost: int = 50_000) -> dict[str, object]:
  return {
    "name": name,
    "category": "immaterial",
    "acquisition_date": "2025-01-01",
    "acquisition_cost": cost,
    "useful_life_months": 60,
    "bas_asset_account": asset,
    "bas_accumulated_account": accumulated,
  }


class TestCreateAsset:
  async def test_rejects_legacy_per_asset_tax_depreciation_methods_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/assets", json=_create_body(depreciation_method="declining_balance_30"))
    assert response.status_code == 400

  async def test_creates_a_valid_asset_with_ordinary_linear_depreciation(
    self, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    create = replace(monkeypatch, closing, "create_asset", returns={"id": "asset-new", "depreciation_method": "linear"})
    response = await client.post("/assets", json=_create_body(depreciation_method="linear"))
    assert response.status_code == 200
    assert len(create.args) == 1
    _session, company_id, user_id, body = create.args[0]
    assert (company_id, user_id) == (company, user.id)
    assert body["depreciation_method"] == "linear"

  # K2 forbids only EGENUPPARBETADE immateriella tillgångar; an ACQUIRED one is lawful, so the category defaults
  # resolve to the acquired pair 1090/1099 for a non-K3 company and the gate lets the create through.
  async def test_lets_a_k2_company_create_an_immaterial_asset_on_the_category_defaults(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    create = replace(monkeypatch, closing, "create_asset", returns={"id": "asset-licence"})
    response = await client.post(
      "/assets",
      json={"name": "Programvarulicens", "category": "immaterial", "acquisition_date": "2025-01-01", "acquisition_cost": 100_000, "useful_life_months": 60},
    )
    assert response.status_code == 200
    # No accounts in the body: the service resolves 1090/1099 itself.
    body = create.args[0][3]
    assert body["category"] == "immaterial"
    assert "bas_asset_account" not in body
    assert "bas_accumulated_account" not in body

  # Only a deliberate override onto an Ej K2 account is still unlawful.
  @pytest.mark.parametrize("asset_account", ["1010", "1011", "1012", "1018", "1019", "1081"])
  async def test_rejects_a_k2_company_explicitly_overriding_onto_an_ej_k2_account_with_422(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch, asset_account: str
  ) -> None:
    await set_framework(session, company, "k2", "aktiebolag")
    create = replace(monkeypatch, closing, "create_asset")
    response = await client.post("/assets", json=_immaterial_body(asset_account, "1039"))
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "K2_EXCLUDED_ACCOUNT"
    assert asset_account in error["message"]
    # All six are kontogrupp 10 and the company is an AB preparing an årsredovisning: punkt 10.4 applies.
    assert "BFNAR 2016:10 punkt 10.4" in error["message"]
    assert not create.called

  # An enskild firma prepares no årsredovisning under BFNAR 2016:10: the block stands, the citation and "use K3"
  # go, the actionable 1090 remedy stays.
  async def test_rejects_an_enskild_firma_on_1010_without_citing_bfnar_2016_10_or_k3(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2", "enskild_firma")
    create = replace(monkeypatch, closing, "create_asset")
    response = await client.post("/assets", json=_immaterial_body("1010", "1039"))
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "K2_EXCLUDED_ACCOUNT"
    assert "1010" in error["message"]
    assert "BFNAR 2016:10" not in error["message"]
    assert "10.4" not in error["message"]
    assert "K3" not in error["message"]
    assert "BFNAR 2016:10" not in error["message_en"]
    assert "K3" not in error["message_en"]
    assert "1090" in error["message"]
    assert "anläggningsregistret" in error["message"]
    assert not create.called

  async def test_rejects_a_k2_company_overriding_the_accumulated_account_onto_1019_with_422(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    create = replace(monkeypatch, closing, "create_asset")
    response = await client.post("/assets", json=_immaterial_body("1030", "1019", name="Patent"))
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "K2_EXCLUDED_ACCOUNT"
    assert "1019" in error["message"]
    assert not create.called

  async def test_does_not_tell_the_user_to_switch_accounting_framework_in_the_rejection(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    replace(monkeypatch, closing, "create_asset")
    error = (await client.post("/assets", json=_immaterial_body("1010", "1039"))).json()["error"]
    assert "Byt regelverk" not in error["message"]
    assert "Inställningar" not in error["message"]
    assert "företaget tillämpar" not in error["message"]
    assert "Switch the accounting framework" not in error["message_en"]
    assert "Settings" not in error["message_en"]
    assert "1090" in error["message"]
    assert "1090" in error["message_en"]

  async def test_accepts_a_k2_company_creating_an_immaterial_asset_on_a_purchased_pair(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    create = replace(monkeypatch, closing, "create_asset", returns={"id": "asset-patent"})
    response = await client.post("/assets", json=_immaterial_body("1030", "1039", name="Patent", cost=80_000))
    assert response.status_code == 200
    assert create.args[0][3]["bas_asset_account"] == "1030"

  async def test_accepts_a_k3_company_creating_an_immaterial_asset_on_the_1010_1019_defaults(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k3")
    create = replace(monkeypatch, closing, "create_asset", returns={"id": "asset-dev"})
    response = await client.post(
      "/assets",
      json={
        "name": "Utvecklingsutgifter plattform",
        "category": "immaterial",
        "acquisition_date": "2025-01-01",
        "acquisition_cost": 100_000,
        "useful_life_months": 60,
      },
    )
    assert response.status_code == 200
    assert create.called


def _existing(category: str, asset: str, accumulated: str, expense: str) -> dict[str, str]:
  return {"id": ASSET_1, "category": category, "bas_asset_account": asset, "bas_accumulated_account": accumulated, "bas_expense_account": expense}


class TestUpdateAsset:
  async def test_rejects_legacy_per_asset_tax_depreciation_methods_with_400(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"depreciation_method": "declining_balance_30"})
    assert response.status_code == 400
    assert not update.called

  async def test_rejects_an_invalid_body_non_positive_acquisition_cost_with_400(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"acquisition_cost": -5})
    assert response.status_code == 400
    assert not update.called

  async def test_rejects_k3_components_for_a_k2_company_with_422(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    replace(monkeypatch, closing, "get_asset", returns={"id": ASSET_1, "acquisition_date": "2024-01-01", "acquisition_cost": 100000})
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"k3_components": [{"name": "Stomme", "cost": 100000, "useful_life_months": 600}]})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "K3_REQUIRED_FOR_COMPONENTS"
    assert not update.called

  # companies.accounting_framework holds the LATEST year's. With the next year elected K3, an asset acquired in the
  # current K2 year may not take components (BFNAR 2016:10 10.2): the acquisition year decides.
  async def test_judges_components_by_the_year_the_asset_was_acquired_in_not_the_companys_latest_framework(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for year, framework in ((2026, "k2"), (2027, "k3")):
      period = await insert_fiscal_period(session, user.id, company, name=str(year), period_start=date(year, 1, 1), period_end=date(year, 12, 31))
      await session.execute(
        text("UPDATE fiscal_period_frameworks SET framework = :f, source = 'election', decided_at = now() WHERE fiscal_period_id = :id"),
        {"f": framework, "id": period},
      )
    assert await session.scalar(text("SELECT count(*) FROM fiscal_period_frameworks WHERE company_id = :c AND source = 'election'"), {"c": company}) == 2
    await set_framework(session, company, "k3")
    replace(monkeypatch, closing, "get_asset", returns={"id": ASSET_1, "acquisition_cost": 100000, "acquisition_date": date(2026, 3, 1)})
    update = replace(monkeypatch, closing, "update_asset", returns={"id": ASSET_1})
    components = [{"name": "Stomme", "cost": 100000, "useful_life_months": 600}]
    response = await client.patch(URL, json={"k3_components": components})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "K3_REQUIRED_FOR_COMPONENTS"
    assert not update.called

    create = replace(monkeypatch, closing, "create_asset", returns={"id": "asset-new"})
    building: dict[str, Any] = {
      "name": "Kontorshus",
      "category": "building",
      "acquisition_date": "2026-03-01",
      "acquisition_cost": 100_000,
      "useful_life_months": 600,
      "k3_components": components,
    }
    assert (await client.post("/assets", json=building)).status_code == 422
    assert not create.called

    # Moved into the K3 year, the same components are lawful.
    assert (await client.patch(URL, json={"acquisition_date": "2027-03-01", "k3_components": components})).status_code == 200
    assert (await client.post("/assets", json={**building, "acquisition_date": "2027-03-01"})).status_code == 200

  async def test_validates_the_component_sum_against_the_new_acquisition_cost_when_both_change(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Regression: stored cost is 100 000 but the PATCH raises it to 120 000; components summing to 120 000 pass.
    await set_framework(session, company, "k3")
    replace(monkeypatch, closing, "get_asset", returns={"id": ASSET_1, "acquisition_date": "2024-01-01", "acquisition_cost": 100000})
    update = replace(monkeypatch, closing, "update_asset", returns={"id": ASSET_1, "acquisition_cost": 120000})
    response = await client.patch(
      URL,
      json={
        "acquisition_cost": 120000,
        "k3_components": [{"name": "Stomme", "cost": 90000, "useful_life_months": 600}, {"name": "Tak", "cost": 30000, "useful_life_months": 240}],
      },
    )
    assert response.status_code == 200
    assert update.called

  async def test_rejects_components_that_sum_to_the_old_cost_when_the_patch_changes_the_cost(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k3")
    replace(monkeypatch, closing, "get_asset", returns={"id": ASSET_1, "acquisition_date": "2024-01-01", "acquisition_cost": 100000})
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"acquisition_cost": 120000, "k3_components": [{"name": "Stomme", "cost": 100000, "useful_life_months": 600}]})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_K3_COMPONENTS"
    assert not update.called

  async def test_rejects_a_k2_company_patching_the_asset_account_onto_1010_with_422(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2", "aktiebolag")
    replace(monkeypatch, closing, "get_asset", returns=_existing("immaterial", "1030", "1039", "7813"))
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"bas_asset_account": "1010"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "K2_EXCLUDED_ACCOUNT"
    assert "1010" in error["message"]
    assert "BFNAR 2016:10 punkt 10.4" in error["message"]
    assert not update.called

  async def test_rejects_a_k2_company_recategorizing_and_overriding_onto_1010_with_422(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Explicit accounts suppress the realign in updateAsset(), so the gate evaluates the override rather than the
    # (now lawful) category defaults.
    await set_framework(session, company, "k2")
    replace(monkeypatch, closing, "get_asset", returns=_existing("equipment", "1220", "1229", "7832"))
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"category": "immaterial", "bas_asset_account": "1010", "bas_accumulated_account": "1019"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "K2_EXCLUDED_ACCOUNT"
    assert "1010" in error["message"]
    assert not update.called

  # The Ej K2 flag also covers accounts unrelated to intangibles (uppskjuten skatt, ...); PATCH can reach them since
  # UpdateAssetSchema has no BAS range refinement. Those rejections must not claim punkt 10.4.
  async def test_rejects_a_k2_company_patching_onto_1370_without_citing_the_intangible_rule(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2", "aktiebolag")
    replace(monkeypatch, closing, "get_asset", returns=_existing("immaterial", "1030", "1039", "7813"))
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"bas_asset_account": "1370"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "K2_EXCLUDED_ACCOUNT"
    assert "1370" in error["message"]
    assert "Ej K2" in error["message"]
    assert "K3" in error["message"]
    assert "10.4" not in error["message"]
    assert "egenupparbetade" not in error["message"]
    assert "Ej K2" in error["message_en"]
    assert "10.4" not in error["message_en"]
    assert "intangible" not in error["message_en"]
    assert not update.called

  # A K2 aktiebolag recategorizes a bought licence from "Inventarier" to "Immateriell tillgång" with only the changed
  # field: lawful, and the defaults land on the acquired pair.
  async def test_lets_a_k2_company_recategorize_to_immaterial(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    replace(monkeypatch, closing, "get_asset", returns=_existing("equipment", "1220", "1229", "7832"))
    update = replace(
      monkeypatch, closing, "update_asset", returns={"id": ASSET_1, "category": "immaterial", "bas_asset_account": "1090", "bas_accumulated_account": "1099"}
    )
    response = await client.patch(URL, json={"category": "immaterial"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["bas_asset_account"] == "1090"
    assert data["bas_accumulated_account"] == "1099"
    # The route forwards the bare category patch: updateAsset realigns the triple itself.
    assert [args[1:] for args in update.args] == [(company, ASSET_1, {"category": "immaterial"})]
    assert update.kwargs == [{"user_id": user.id}]

  async def test_allows_a_k2_company_moving_a_legacy_1010_asset_onto_a_purchased_pair(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    replace(monkeypatch, closing, "get_asset", returns=_existing("immaterial", "1010", "1019", "7811"))
    update = replace(monkeypatch, closing, "update_asset", returns={"id": ASSET_1, "bas_asset_account": "1030"})
    response = await client.patch(URL, json={"bas_asset_account": "1030", "bas_accumulated_account": "1039"})
    assert response.status_code == 200
    assert update.called

  async def test_allows_a_k3_company_patching_the_asset_account_onto_1010(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k3")
    replace(monkeypatch, closing, "get_asset", returns=_existing("immaterial", "1030", "1039", "7813"))
    update = replace(monkeypatch, closing, "update_asset", returns={"id": ASSET_1, "bas_asset_account": "1010"})
    response = await client.patch(URL, json={"bas_asset_account": "1010", "bas_accumulated_account": "1019"})
    assert response.status_code == 200
    assert update.called

  async def test_skips_the_framework_gate_for_patches_that_touch_neither_category_nor_accounts(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # getAsset unmocked in the TS: if the gate ran it would 404 on the missing asset. Here getAsset records its
    # calls, and the name-only patch must never reach it.
    get_asset = replace(monkeypatch, closing, "get_asset", returns=None)
    update = replace(monkeypatch, closing, "update_asset", returns={"id": ASSET_1, "name": "Nytt namn"})
    response = await client.patch(URL, json={"name": "Nytt namn"})
    assert response.status_code == 200
    assert update.called
    assert not get_asset.called

  # An asset already on 1010 is marked as own development from the edit form; the service writes it through the
  # audited door.
  async def test_passes_the_own_development_mark_to_the_service_and_400_for_a_non_boolean(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    update = replace(monkeypatch, closing, "update_asset", returns={"id": ASSET_1, "own_development": True})
    assert (await client.patch(URL, json={"own_development": True})).status_code == 200
    assert update.args[0][3] == {"own_development": True}
    assert (await client.patch(URL, json={"own_development": "ja"})).status_code == 400

  async def test_answers_400_with_the_reason_when_the_asset_is_not_on_1010_1019(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "update_asset", raises=closing.AssetOwnDevelopmentAccountError())
    response = await client.patch(URL, json={"own_development": True})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "OWN_DEVELOPMENT_ACCOUNT"


class TestMalformedAssetId:
  @pytest.mark.parametrize("method", ["GET", "PATCH", "DELETE"])
  async def test_answers_404_to_an_id_that_is_not_a_uuid_before_it_reads(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, method: str
  ) -> None:
    touched = [replace(monkeypatch, closing, name) for name in ("get_asset", "update_asset", "delete_never_posted_asset")]
    response = await client.request(method, "/assets/new", json={"name": "x"} if method == "PATCH" else None)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ASSET_NOT_FOUND"
    assert not any(calls.called for calls in touched)
