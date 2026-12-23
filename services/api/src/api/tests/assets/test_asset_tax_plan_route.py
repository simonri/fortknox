"""Port of src/app/api/assets/__tests__/tax-plan.test.ts (5 cases): PUT /assets/{id}/tax-plan through the real route
context, setAssetTaxPlan replaced as the TS mocked it."""

from uuid import UUID

import httpx
import pytest
from api.closing import asset_building_tax
from api.tests.assets.conftest import coded_error, replace
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

URL = "/assets/asset-1/tax-plan"
BODY = {"tax_depreciation_rate": 2, "tax_depreciation_from": "2020-01-01", "tax_primary_allowance": False}


async def test_returns_401_when_not_authenticated(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
  save = replace(monkeypatch, asset_building_tax, "set_asset_tax_plan")
  assert (await anonymous(app, "PUT", URL, json=BODY)).status_code == 401
  assert not save.called


async def test_returns_400_for_a_rate_above_100_or_an_unknown_field(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  save = replace(monkeypatch, asset_building_tax, "set_asset_tax_plan")
  assert (await client.put(URL, json={**BODY, "tax_depreciation_rate": 120})).status_code == 400
  assert (await client.put(URL, json={**BODY, "extra": True})).status_code == 400
  assert not save.called


async def test_returns_404_for_an_asset_outside_the_company_400_with_the_rule_for_a_plan_it_cannot_carry(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  replace(monkeypatch, asset_building_tax, "set_asset_tax_plan", raises=coded_error("ASSET_NOT_FOUND"))
  assert (await client.put(URL, json=BODY)).status_code == 404
  invalid = asset_building_tax.AssetTaxPlanInvalidError("Primäravdrag görs bara för hyreshus.")
  replace(monkeypatch, asset_building_tax, "set_asset_tax_plan", raises=invalid)
  response = await client.put(URL, json=BODY)
  assert response.status_code == 400
  assert response.json()["error"]["code"] == "INVALID_TAX_PLAN"


async def test_returns_409_for_a_plan_a_closed_or_locked_year_was_declared_with(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  replace(monkeypatch, asset_building_tax, "set_asset_tax_plan", raises=asset_building_tax.AssetTaxPlanLockedError())
  response = await client.put(URL, json=BODY)
  assert response.status_code == 409
  assert response.json()["error"]["code"] == "TAX_PLAN_USED_BY_CLOSED_YEAR"


async def test_saves_the_plan(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  save = replace(monkeypatch, asset_building_tax, "set_asset_tax_plan", returns={"id": "asset-1"})
  response = await client.put(URL, json=BODY)
  assert response.status_code == 200
  assert response.json() == {"data": {"id": "asset-1"}}
  assert save.args[0][1:] == (company, "asset-1", BODY)
