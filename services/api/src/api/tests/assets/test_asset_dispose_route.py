"""Port of src/app/api/assets/__tests__/dispose.test.ts (5 cases, the it.each one parametrized over its two locks): POST
/assets/{id}/dispose through the real route context, disposeAsset replaced as the TS mocked it."""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import service as closing
from api.models.user import User
from api.tests.assets.conftest import replace
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

URL = "/assets/asset-1/dispose"
VALID_BODY = {
  "disposal_type": "sale",
  "disposed_at": "2026-06-30",
  "disposed_proceeds": 125_000,
  "proceeds_account": "1930",
  "fiscal_period_id": "11111111-1111-4111-8111-111111111111",
  "vat_treatment": "standard_25",
}


async def test_returns_401_when_not_authenticated(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
  dispose = replace(monkeypatch, closing, "dispose_asset")
  response = await anonymous(app, "POST", URL, json=VALID_BODY)
  assert response.status_code == 401
  assert not dispose.called


async def test_returns_400_for_inconsistent_scrapping_proceeds(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  dispose = replace(monkeypatch, closing, "dispose_asset")
  body = {k: v for k, v in VALID_BODY.items() if k != "vat_treatment"} | {"disposal_type": "scrap", "disposed_proceeds": 100}
  response = await client.post(URL, json=body)
  assert response.status_code == 400
  assert not dispose.called


async def test_returns_404_when_the_asset_does_not_exist(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  err = Exception("Asset not found")
  err.code = "ASSET_NOT_FOUND"  # type: ignore[attr-defined]
  replace(monkeypatch, closing, "dispose_asset", raises=err)
  response = await client.post(URL, json=VALID_BODY)
  assert response.status_code == 404
  assert response.json()["error"]["code"] == "ASSET_NOT_FOUND"


@pytest.mark.parametrize(
  "message",
  [
    pytest.param("Cannot dispose asset in a locked or closed fiscal period", id="a locked or closed year"),
    pytest.param("Bookkeeping is locked through 2026-06-30", id="the company lock date"),
  ],
)
async def test_answers_a_disposal_refused_behind_a_lock_as_400_period_locked_not_a_500(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
  # The year was locked after the draft was inserted: the function's own lock check refuses the commit (23514), and
  # the lock holds on a retry.
  replace(monkeypatch, closing, "dispose_asset", raises=BookkeepingDatabaseError("commit_asset_disposal", message, "23514"))
  response = await client.post(URL, json=VALID_BODY)
  assert response.status_code == 400
  assert response.json()["error"]["code"] == "PERIOD_LOCKED"


async def test_returns_the_atomically_posted_disposal(client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
  dispose = replace(
    monkeypatch,
    closing,
    "dispose_asset",
    returns={
      "asset": {"id": "asset-1", "disposed_at": "2026-06-30"},
      "disposal_entry": {"id": "entry-1", "status": "posted", "voucher_number": 42},
      "gain_or_loss": 10_000,
    },
  )
  response = await client.post(URL, json=VALID_BODY)
  assert response.status_code == 200
  assert response.json()["data"]["gain_or_loss"] == 10_000
  assert len(dispose.args) == 1
  _session, company_id, called_user, asset_id, body = dispose.args[0]
  assert (company_id, called_user, asset_id) == (company, user.id, "asset-1")
  assert body == VALID_BODY
