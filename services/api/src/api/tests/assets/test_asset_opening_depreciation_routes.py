"""Port of src/app/api/assets/__tests__/opening-depreciation.test.ts (10 cases, the it.each one parametrized over its
five bodies): POST /assets and PATCH /assets/{id} with an opening accumulated depreciation ("Redan avskrivet per
<datum>"), an asset that arrives partly depreciated from a previous system.

Runs through the real route context and the real CreateAssetSchema / UpdateAssetSchema (closing's value stubs; their
opening-depreciation and component rules are closing's TS bodies while those are stubs); only the Supabase-bound
service functions are replaced. Where the TS enqueued `{accounting_framework: 'k2'}` the company row is K2.
"""

from uuid import UUID

import httpx
import pytest
from api.closing import service as closing
from api.models.user import User
from api.tests.assets.conftest import replace, set_framework
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE_BODY = {
  "name": "Maskin från Bokio",
  "category": "machinery",
  "acquisition_date": "2022-01-01",
  "acquisition_cost": 100_000,
  "useful_life_months": 60,
}
# Route path ids are uuids: the route answers its 404 to anything else before it reads.
ASSET_1 = "050c55e7-6819-5316-bf30-fea729a331a0"
URL = f"/assets/{ASSET_1}"


class TestCreateOpeningDepreciation:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    create = replace(monkeypatch, closing, "create_asset")
    response = await anonymous(
      app, "POST", "/assets", json={**BASE_BODY, "opening_accumulated_depreciation": 60_000, "opening_depreciation_date": "2024-12-31"}
    )
    assert response.status_code == 401
    assert not create.called

  async def test_forwards_a_valid_opening_amount_and_date_to_create_asset(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    create = replace(monkeypatch, closing, "create_asset", returns={"id": "asset-new"})
    response = await client.post("/assets", json={**BASE_BODY, "opening_accumulated_depreciation": 60_000.5, "opening_depreciation_date": "2024-12-31"})
    assert response.status_code == 200
    assert len(create.args) == 1
    _session, company_id, _user, body = create.args[0]
    assert company_id == company
    assert body["opening_accumulated_depreciation"] == 60_000.5
    assert body["opening_depreciation_date"] == "2024-12-31"

  @pytest.mark.parametrize(
    ("extra", "field"),
    [
      pytest.param(
        {"opening_accumulated_depreciation": 100_000.01, "opening_depreciation_date": "2024-12-31"},
        "opening_accumulated_depreciation",
        id="above the acquisition cost",
      ),
      pytest.param({"opening_accumulated_depreciation": -1, "opening_depreciation_date": "2024-12-31"}, "opening_accumulated_depreciation", id="negative"),
      pytest.param({"opening_accumulated_depreciation": 10_000}, "opening_depreciation_date", id="without a date"),
      pytest.param(
        {"opening_accumulated_depreciation": 10_000, "opening_depreciation_date": "2999-12-31"}, "opening_depreciation_date", id="dated in the future"
      ),
      pytest.param(
        {"opening_accumulated_depreciation": 10_000, "opening_depreciation_date": "2021-12-31"}, "opening_depreciation_date", id="dated before the acquisition"
      ),
    ],
  )
  async def test_rejects_an_invalid_opening_amount_with_400(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, extra: dict[str, object], field: str
  ) -> None:
    create = replace(monkeypatch, closing, "create_asset")
    response = await client.post("/assets", json={**BASE_BODY, **extra})
    assert response.status_code == 400
    assert field in response.text
    assert not create.called

  async def test_accepts_an_opening_amount_equal_to_the_acquisition_cost(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k2")
    replace(monkeypatch, closing, "create_asset", returns={"id": "asset-new"})
    response = await client.post("/assets", json={**BASE_BODY, "opening_accumulated_depreciation": 100_000, "opening_depreciation_date": "2024-12-31"})
    assert response.status_code == 200

  # The service splits it over the components.
  async def test_accepts_an_opening_amount_on_a_k3_component_asset(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_framework(session, company, "k3")
    create = replace(monkeypatch, closing, "create_asset", returns={"id": "asset-new"})
    response = await client.post(
      "/assets",
      json={
        **BASE_BODY,
        "opening_accumulated_depreciation": 10_000,
        "opening_depreciation_date": "2024-12-31",
        "k3_components": [{"name": "Stomme", "cost": 100_000, "useful_life_months": 60}],
      },
    )
    assert response.status_code == 200
    assert create.called

  async def test_rejects_an_opening_amount_above_the_components_depreciable_bases_with_400(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    create = replace(monkeypatch, closing, "create_asset")
    response = await client.post(
      "/assets",
      json={
        **BASE_BODY,
        "opening_accumulated_depreciation": 90_000.01,
        "opening_depreciation_date": "2024-12-31",
        "k3_components": [{"name": "Stomme", "cost": 100_000, "useful_life_months": 60, "salvage_value": 10_000}],
      },
    )
    assert response.status_code == 400
    assert not create.called


class TestUpdateOpeningDepreciation:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "PATCH", URL, json={"opening_accumulated_depreciation": 1_000, "opening_depreciation_date": "2024-12-31"})
    assert response.status_code == 401

  async def test_rejects_a_negative_amount_at_the_schema_with_400(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    update = replace(monkeypatch, closing, "update_asset")
    response = await client.patch(URL, json={"opening_accumulated_depreciation": -5})
    assert response.status_code == 400
    assert not update.called

  async def test_maps_the_service_cross_field_refusal_to_400_invalid_opening_depreciation(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(
      monkeypatch,
      closing,
      "update_asset",
      raises=closing.AssetOpeningDepreciationInvalidError(
        [{"kind": "exceeds_cost", "path": "opening_accumulated_depreciation", "message": "Redan avskrivet belopp får inte överstiga anskaffningsvärdet."}]
      ),
    )
    response = await client.patch(URL, json={"opening_accumulated_depreciation": 999_999, "opening_depreciation_date": "2024-12-31"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_OPENING_DEPRECIATION"

  async def test_passes_a_valid_opening_patch_through_to_update_asset(
    self, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    update = replace(monkeypatch, closing, "update_asset", returns={"id": ASSET_1})
    response = await client.patch(URL, json={"opening_accumulated_depreciation": 40_000, "opening_depreciation_date": "2024-12-31"})
    assert response.status_code == 200
    assert len(update.args) == 1
    _session, company_id, asset_id, body = update.args[0]
    assert (company_id, asset_id) == (company, ASSET_1)
    assert update.kwargs == [{"user_id": user.id}]
    assert body["opening_accumulated_depreciation"] == 40_000
    assert body["opening_depreciation_date"] == "2024-12-31"
