"""Port of src/app/api/assets/__tests__/transition-split.test.ts (4 cases): PUT /assets/{id}/transition-split through the
real route context, splitAssetAtTransition replaced as the TS mocked it."""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import K3TransitionBlockedError
from api.closing import asset_transition_split
from api.closing.service import AssetComponentsInvalidError
from api.tests.assets.conftest import coded_error, replace
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

URL = "/assets/asset-1/transition-split"
BODY = {
  "components": [
    {"name": "Stomme", "carrying_amount": 600_000, "useful_life_months": 1200, "salvage_value": 0},
    {"name": "Tak", "carrying_amount": 280_000, "useful_life_months": 480, "salvage_value": 0},
  ]
}


async def test_returns_401_when_not_authenticated(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
  split = replace(monkeypatch, asset_transition_split, "split_asset_at_transition")
  assert (await anonymous(app, "PUT", URL, json=BODY)).status_code == 401
  assert not split.called


async def test_returns_400_for_a_malformed_component_or_an_unknown_field(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  split = replace(monkeypatch, asset_transition_split, "split_asset_at_transition")
  malformed = {"components": [{"name": "", "carrying_amount": 1, "useful_life_months": 12}]}
  assert (await client.put(URL, json=malformed)).status_code == 400
  assert (await client.put(URL, json={**BODY, "extra": True})).status_code == 400
  assert not split.called


async def test_returns_404_for_an_asset_outside_the_company_400_for_a_split_that_does_not_add_up_409_when_refused(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  replace(monkeypatch, asset_transition_split, "split_asset_at_transition", raises=coded_error("ASSET_NOT_FOUND"))
  assert (await client.put(URL, json=BODY)).status_code == 404
  invalid = AssetComponentsInvalidError(["Komponenternas redovisade värden ..."])
  replace(monkeypatch, asset_transition_split, "split_asset_at_transition", raises=invalid)
  assert (await client.put(URL, json=BODY)).status_code == 400
  replace(monkeypatch, asset_transition_split, "split_asset_at_transition", raises=K3TransitionBlockedError("later_depreciation_posted"))
  refused = await client.put(URL, json=BODY)
  assert refused.status_code == 409
  assert refused.json()["error"]["code"] == "K3_TRANSITION_BLOCKED"


async def test_splits_the_asset_and_undoes_the_split_with_an_empty_list(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  split = replace(monkeypatch, asset_transition_split, "split_asset_at_transition", returns={"id": "asset-1"})
  assert (await client.put(URL, json=BODY)).status_code == 200
  assert split.args[-1][1:] == (company, "asset-1", BODY)
  assert (await client.put(URL, json={"components": []})).status_code == 200
  assert split.args[-1][1:] == (company, "asset-1", {"components": []})
