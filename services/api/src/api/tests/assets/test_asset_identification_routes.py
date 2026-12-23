"""Port of src/app/api/assets/[id]/identification/__tests__/route.test.ts (7 cases): PATCH /assets/{id}/identification
and GET /assets/car-benefits through the real route context, identification.ts' functions replaced as the TS mocked
them."""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.closing import asset_identification
from api.tests.assets.conftest import replace
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

URL = "/assets/a-1/identification"
CAR_BENEFITS = "/assets/car-benefits"


class TestUpdateIdentification:
  async def test_returns_401_without_a_session(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    update = replace(monkeypatch, asset_identification, "update_asset_identification")
    assert (await anonymous(app, "PATCH", URL, json={"registration_number": "ABC123"})).status_code == 401
    assert not update.called

  async def test_returns_400_for_a_field_outside_identification(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    update = replace(monkeypatch, asset_identification, "update_asset_identification")
    assert (await client.patch(URL, json={"acquisition_cost": 1})).status_code == 400
    assert not update.called

  async def test_answers_404_for_an_asset_the_company_does_not_have(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, asset_identification, "update_asset_identification", returns=OperationOutcome(ok=False, code="ASSET_NOT_FOUND"))
    assert (await client.patch("/assets/nope/identification", json={"registration_number": "ABC123"})).status_code == 404

  async def test_saves_the_fields_for_the_asset(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    data = {"asset_id": "a-1", "fastighetsbeteckning": None, "taxeringsvarde": None, "registration_number": "ABC123", "employee_benefit_id": None}
    update = replace(monkeypatch, asset_identification, "update_asset_identification", returns=OperationOutcome(ok=True, data=data))
    response = await client.patch(URL, json={"registration_number": "ABC123"})
    assert response.status_code == 200
    assert response.json()["data"] == data
    assert update.args[0][1:] == (company, "a-1", {"registration_number": "ABC123"})


class TestCarBenefits:
  async def test_returns_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", CAR_BENEFITS)).status_code == 401

  async def test_answers_404_outside_the_rollout_so_the_dialogs_hide_the_fields(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, asset_identification, "list_car_benefits", returns=OperationOutcome(ok=False, code="COMMITMENTS_UNAVAILABLE"))
    response = await client.get(CAR_BENEFITS)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "COMMITMENTS_UNAVAILABLE"

  async def test_lists_the_car_benefits(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    benefits = replace(monkeypatch, asset_identification, "list_car_benefits", returns=OperationOutcome(ok=True, data={"benefits": []}))
    response = await client.get(CAR_BENEFITS)
    assert response.status_code == 200
    assert response.json()["data"] == {"benefits": []}
    assert benefits.args[0][1:] == (company,)
