"""Port of src/app/api/assets/__tests__/value-adjustments.test.ts (7 cases): POST /assets/{id}/value-adjustments through
the real route context, value-adjustment-service's functions replaced as the TS mocked them."""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import AssetValueAdjustmentBlockedError, BookkeepingDatabaseError
from api.closing import asset_value_adjustments
from api.models.user import User
from api.tests.assets.conftest import coded_error, replace
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

URL = "/assets/asset-1/value-adjustments"
PERIOD = "11111111-1111-4111-8111-111111111111"
BODY = {"kind": "impairment", "fiscal_period_id": PERIOD, "recoverable_amount": 600_000, "reason": "Marknadsvärdet har fallit (K3 27.4)."}
PREVIEW = {
  "asset": {"id": "asset-1", "name": "Kontorshus"},
  "fiscal_period": {"id": PERIOD, "period_start": "2026-01-01", "period_end": "2026-12-31"},
  "kind": "impairment",
  "adjustment_date": "2026-12-31",
  "recoverable_amount": 600_000,
  "carrying_amount_before": 780_000,
  "amount": 180_000,
  "carrying_amount_after": 600_000,
  "expense_account": "7720",
  "accumulated_account": "1118",
  "lines": [
    {"account_number": "7720", "debit_amount": 180_000, "credit_amount": 0, "line_description": "Nedskrivning: Kontorshus"},
    {"account_number": "1118", "debit_amount": 0, "credit_amount": 180_000, "line_description": "Ackumulerad nedskrivning: Kontorshus"},
  ],
}


async def test_returns_401_when_not_authenticated(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
  post = replace(monkeypatch, asset_value_adjustments, "post_value_adjustment")
  assert (await anonymous(app, "POST", URL, json=BODY)).status_code == 401
  assert not post.called


async def test_returns_400_without_a_reason_or_with_an_unknown_kind(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  post = replace(monkeypatch, asset_value_adjustments, "post_value_adjustment")
  assert (await client.post(URL, json={**BODY, "reason": "  "})).status_code == 400
  assert (await client.post(URL, json={**BODY, "kind": "revaluation"})).status_code == 400
  assert not post.called


async def test_returns_404_when_the_asset_is_not_in_the_company(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  replace(monkeypatch, asset_value_adjustments, "post_value_adjustment", raises=coded_error("ASSET_NOT_FOUND"))
  assert (await client.post(URL, json=BODY)).status_code == 404


async def test_answers_the_plan_on_dry_run_and_posts_nothing(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  preview = replace(monkeypatch, asset_value_adjustments, "preview_value_adjustment", returns=PREVIEW)
  post = replace(monkeypatch, asset_value_adjustments, "post_value_adjustment")
  response = await client.post(URL, json={**BODY, "dry_run": True})
  assert response.status_code == 200
  data = response.json()["data"]
  assert data["amount"] == 180_000
  assert len(data["lines"]) == 2
  assert preview.args[0][1:] == (company, "asset-1", BODY)
  assert not post.called


async def test_posts_the_write_down_for_the_signed_in_user(client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
  returns = {"asset": {"id": "asset-1"}, "entry": {"id": "entry-1"}, "preview": PREVIEW}
  post = replace(monkeypatch, asset_value_adjustments, "post_value_adjustment", returns=returns)
  response = await client.post(URL, json=BODY)
  assert response.status_code == 200
  assert response.json()["data"] == {"asset": {"id": "asset-1"}, "journal_entry_id": "entry-1", "amount": 180_000}
  assert post.args[0][1:] == (company, user.id, "asset-1", BODY)


async def test_maps_a_refusal_to_409_with_its_swedish_reason(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  replace(monkeypatch, asset_value_adjustments, "post_value_adjustment", raises=AssetValueAdjustmentBlockedError("year_not_depreciated"))
  response = await client.post(URL, json=BODY)
  assert response.status_code == 409
  error = response.json()["error"]
  assert error["code"] == "ASSET_VALUE_ADJUSTMENT_BLOCKED"
  assert "årets avskrivning" in error["message"]


async def test_answers_a_write_down_refused_behind_a_lock_as_400_period_locked_not_a_500(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  # The lock date moved past the balansdag between the draft and its commit: the function's own check refuses the
  # commit (23514).
  refused = BookkeepingDatabaseError("commit_asset_value_adjustment", "Bookkeeping is locked through 2026-12-31", "23514")
  replace(monkeypatch, asset_value_adjustments, "post_value_adjustment", raises=refused)
  response = await client.post(URL, json=BODY)
  assert response.status_code == 400
  assert response.json()["error"]["code"] == "PERIOD_LOCKED"
