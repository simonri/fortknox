"""Port of src/app/api/assets/__tests__/components.test.ts (16 cases): the component register routes through the real
route context, component-service's functions replaced as the TS mocked them."""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import asset_components
from api.models.user import User
from api.tests.assets.conftest import coded_error, replace
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

ASSET_1 = "050c55e7-6819-5316-bf30-fea729a331a0"
COMP_1 = "f0bfa90b-a5fa-58e1-8eb7-6def5a235447"
PERIOD = "11111111-1111-4111-8111-111111111111"
COMPONENTS = f"/assets/{ASSET_1}/components"
COMPONENT = f"{COMPONENTS}/{COMP_1}"
REPLACE = f"{COMPONENT}/replace"


class TestAddComponent:
  BODY = {"name": "Hiss", "cost": 50_000, "useful_life_months": 300}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    add = replace(monkeypatch, asset_components, "add_asset_component")
    assert (await anonymous(app, "POST", COMPONENTS, json=self.BODY)).status_code == 401
    assert not add.called

  async def test_returns_400_for_a_component_without_a_cost(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    add = replace(monkeypatch, asset_components, "add_asset_component")
    assert (await client.post(COMPONENTS, json={"name": "Hiss", "useful_life_months": 300})).status_code == 400
    assert not add.called

  async def test_returns_404_when_the_asset_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, asset_components, "add_asset_component", raises=coded_error("ASSET_NOT_FOUND"))
    assert (await client.post(COMPONENTS, json=self.BODY)).status_code == 404

  async def test_registers_the_component_for_the_signed_in_user(
    self, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    add = replace(monkeypatch, asset_components, "add_asset_component", returns={"id": ASSET_1})
    response = await client.post(COMPONENTS, json=self.BODY)
    assert response.status_code == 200
    assert response.json() == {"data": {"id": ASSET_1}}
    assert add.args[0][1:] == (company, user.id, ASSET_1, self.BODY)


class TestUpdateAndDeleteComponent:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", COMPONENT, json={"useful_life_months": 240})).status_code == 401

  async def test_returns_400_for_a_non_integer_life(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    update = replace(monkeypatch, asset_components, "update_asset_component")
    assert (await client.patch(COMPONENT, json={"useful_life_months": 2.5})).status_code == 400
    assert not update.called

  async def test_maps_a_posted_basis_to_409_asset_correction_blocked(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, asset_components, "update_asset_component", raises=coded_error("ASSET_CORRECTION_BLOCKED", "blocked"))
    response = await client.patch(COMPONENT, json={"cost": 1})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ASSET_CORRECTION_BLOCKED"

  async def test_changes_the_component(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    update = replace(monkeypatch, asset_components, "update_asset_component", returns={"id": ASSET_1})
    assert (await client.patch(COMPONENT, json={"useful_life_months": 240})).status_code == 200
    assert update.args[0][1:] == (company, ASSET_1, COMP_1, {"useful_life_months": 240})

  async def test_removes_a_component_404_when_it_is_unknown(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    remove = replace(monkeypatch, asset_components, "delete_asset_component", returns={"id": ASSET_1})
    assert (await client.delete(COMPONENT)).status_code == 200
    assert remove.args[0][1:] == (company, ASSET_1, COMP_1)
    replace(monkeypatch, asset_components, "delete_asset_component", raises=asset_components.AssetComponentNotFoundError())
    assert (await client.delete(COMPONENT)).status_code == 404

  async def test_answers_404_for_an_id_that_is_not_a_uuid_before_the_service_reads(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    remove = replace(monkeypatch, asset_components, "delete_asset_component")
    update = replace(monkeypatch, asset_components, "update_asset_component")
    bad_asset = await client.delete(f"/assets/new/components/{COMP_1}")
    bad_component = await client.patch(f"{COMPONENTS}/new", json={"useful_life_months": 240})
    assert (bad_asset.status_code, bad_asset.json()["error"]["code"]) == (404, "ASSET_NOT_FOUND")
    assert (bad_component.status_code, bad_component.json()["error"]["code"]) == (404, "ASSET_COMPONENT_NOT_FOUND")
    assert not remove.called
    assert not update.called


class TestReplaceComponent:
  BODY = {
    "replaced_at": "2026-06-30",
    "fiscal_period_id": PERIOD,
    "new_component": {"name": "Nytt tak", "cost": 250_000, "useful_life_months": 360},
  }

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    post = replace(monkeypatch, asset_components, "replace_asset_component")
    assert (await anonymous(app, "POST", REPLACE, json=self.BODY)).status_code == 401
    assert not post.called

  async def test_returns_400_without_a_fiscal_period(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(REPLACE, json={"replaced_at": "2026-06-30"})).status_code == 400

  async def test_answers_the_plan_on_dry_run_and_posts_nothing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    preview = replace(
      monkeypatch,
      asset_components,
      "preview_component_replacement",
      returns={
        "asset": {"name": "Fastighet"},
        "fiscal_period": {"id": PERIOD},
        "plan": {
          "lines": [{"account_number": "1110", "debit_amount": 0, "credit_amount": 200_000, "line_description": "x"}],
          "component_name": "Tak",
          "cost": 200_000,
          "depreciation_to_date": 0,
          "accumulated_cleared": 40_000,
          "carrying_amount": 160_000,
          "new_component": self.BODY["new_component"],
        },
      },
    )
    post = replace(monkeypatch, asset_components, "replace_asset_component")
    response = await client.post(REPLACE, json={**self.BODY, "dry_run": True})
    assert response.status_code == 200
    assert response.json()["data"]["carrying_amount_loss"] == 160_000
    assert preview.args[0][1:] == (company, ASSET_1, COMP_1, self.BODY)
    assert not post.called

  async def test_maps_a_blocked_replacement_to_409(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    blocked = asset_components.AssetComponentReplacementBlockedError("year_depreciated")
    replace(monkeypatch, asset_components, "replace_asset_component", raises=blocked)
    assert (await client.post(REPLACE, json=self.BODY)).status_code == 409

  async def test_answers_a_replacement_refused_behind_a_lock_as_400_period_locked_not_a_500(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refused = BookkeepingDatabaseError("commit_asset_component_replacement", "Cannot derecognise a component in a locked or closed fiscal period", "23514")
    replace(monkeypatch, asset_components, "replace_asset_component", raises=refused)
    response = await client.post(REPLACE, json=self.BODY)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "PERIOD_LOCKED"

  async def test_posts_the_replacement(self, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    post = replace(
      monkeypatch,
      asset_components,
      "replace_asset_component",
      returns={"asset": {"id": ASSET_1}, "entry": {"id": "je-1"}, "new_component_id": "comp-2", "plan": {}},
    )
    response = await client.post(REPLACE, json=self.BODY)
    assert response.status_code == 200
    assert response.json()["data"] == {"asset": {"id": ASSET_1}, "journal_entry_id": "je-1", "new_component_id": "comp-2"}
    assert post.args[0][1:] == (company, user.id, ASSET_1, COMP_1, self.BODY)
