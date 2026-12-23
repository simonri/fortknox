"""Port of src/app/api/assets/__tests__/delete.test.ts (8 cases): DELETE /assets/{id} plus the `deletable` annotation
the list and GET routes expose so the UI offers "Ta bort" only where the delete will pass.

The routes run through the real route context; the service is replaced except for its pure rule
(assetDeleteBlockReason, its TS body while closing stubs it) and its error classes, so the 404 / 409 mapping is what
the browser sees. The list's posted-depreciation read is real: the TS queued `[{asset_id: 'depreciated'}]` for it,
here a posted depreciation_schedules row exists for that asset only.
"""

from datetime import date
from uuid import UUID, uuid4

import httpx
import pytest
from api.closing import service as closing
from api.models.user import User
from api.tests.assets.conftest import replace
from api.tests.bookkeeping.conftest import anonymous
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Route path ids are uuids: the route answers its 404 to anything else before it reads.
ASSET_1 = "050c55e7-6819-5316-bf30-fea729a331a0"
URL = f"/assets/{ASSET_1}"
ASSET = {
  "id": ASSET_1,
  "company_id": "company-1",
  "name": "Testrad",
  "acquisition_cost": 12000,
  "disposed_at": None,
  "disposal_journal_entry_id": None,
}


class TestDeleteAsset:
  async def test_returns_401_when_not_authenticated_and_never_calls_the_service(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    delete = replace(monkeypatch, closing, "delete_never_posted_asset")
    response = await anonymous(app, "DELETE", URL)
    assert response.status_code == 401
    assert not delete.called

  async def test_returns_404_asset_not_found_when_the_row_is_not_in_this_company(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "delete_never_posted_asset", raises=closing.AssetNotFoundError())
    response = await client.delete(URL)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ASSET_NOT_FOUND"

  async def test_returns_409_asset_delete_blocked_with_the_swedish_message_once_depreciation_is_posted(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "delete_never_posted_asset", raises=closing.AssetDeleteBlockedError("depreciation_posted"))
    response = await client.delete(URL)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "ASSET_DELETE_BLOCKED"
    assert "nått bokföringen" in error["message"]
    assert "storno" in error["message"]
    assert "reached the books" in error["message_en"]

  async def test_returns_409_asset_delete_blocked_for_a_disposed_asset(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, closing, "delete_never_posted_asset", raises=closing.AssetDeleteBlockedError("disposed"))
    response = await client.delete(URL)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ASSET_DELETE_BLOCKED"

  async def test_deletes_a_never_posted_row_through_the_service_with_the_active_company(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    delete = replace(monkeypatch, closing, "delete_never_posted_asset", returns=ASSET)
    response = await client.delete(URL)
    assert response.status_code == 200
    assert response.json()["data"] == {"id": ASSET_1, "deleted": True}
    assert [args[1:] for args in delete.args] == [(company, ASSET_1)]


async def _insert_asset(session: AsyncSession, user_id: UUID, company_id: UUID, name: str) -> UUID:
  asset_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months, bas_asset_account,
                          bas_accumulated_account, bas_expense_account)
      VALUES (:id, :u, :c, :n, 'computer', '2026-01-01', 12000, 36, '1220', '1229', '7832')
    """),
    {"id": asset_id, "u": user_id, "c": company_id, "n": name},
  )
  return asset_id


class TestDeletableAnnotation:
  async def test_get_assets_marks_never_posted_rows_deletable_and_posted_or_disposed_rows_not(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fresh = await _insert_asset(session, user.id, company, "fresh")
    depreciated = await _insert_asset(session, user.id, company, "depreciated")
    gone = await _insert_asset(session, user.id, company, "gone")
    # depreciation_schedules: a posted row exists for 'depreciated' only (and an unposted one for 'fresh').
    period = await insert_fiscal_period(session, user.id, company)
    entry = await insert_posted_journal_entry(session, Seeded(user.id, company, period), voucher_number=1, entry_date=date(2026, 6, 30))
    for asset_id, journal_entry_id in ((depreciated, entry), (fresh, None)):
      await session.execute(
        text("""
          INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
          VALUES (:u, :c, :a, :fp, 4000, :e, CASE WHEN CAST(:e AS uuid) IS NULL THEN NULL ELSE now() END)
        """),
        {"u": user.id, "c": company, "a": asset_id, "fp": period, "e": journal_entry_id},
      )
    replace(
      monkeypatch,
      closing,
      "list_assets",
      returns=[
        {**ASSET, "id": str(fresh)},
        {**ASSET, "id": str(depreciated)},
        {**ASSET, "id": str(gone), "disposed_at": "2026-06-30", "disposal_journal_entry_id": "je-1"},
      ],
    )

    response = await client.get("/assets")

    assert response.status_code == 200
    assert [(a["id"], a["has_posted_depreciation"], a["deletable"]) for a in response.json()["data"]] == [
      (str(fresh), False, True),
      (str(depreciated), True, False),
      (str(gone), False, False),
    ]

  async def test_get_assets_id_carries_has_posted_depreciation_and_deletable(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "get_asset", returns=ASSET)
    has_posted = replace(monkeypatch, closing, "has_posted_depreciation", returns=True)

    response = await client.get(URL)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == ASSET_1
    assert data["has_posted_depreciation"] is True
    assert data["deletable"] is False
    assert [args[1:] for args in has_posted.args] == [(company, ASSET_1)]

  async def test_get_assets_id_marks_a_never_posted_row_deletable(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, closing, "get_asset", returns=ASSET)
    replace(monkeypatch, closing, "has_posted_depreciation", returns=False)

    response = await client.get(URL)

    assert response.json()["data"]["deletable"] is True
