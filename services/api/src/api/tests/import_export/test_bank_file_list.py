"""GET /import/bank-file (port of src/app/api/import/bank-file/__tests__/route.test.ts)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.sie.bank_file import endpoints
from api.tests.import_export.conftest import insert_import
from api.tests.parties.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/bank-file"


async def _imports(session: AsyncSession, company: UUID, user: User, count: int, status: str = "completed") -> list[str]:
  """`count` imports, newest first."""
  newest = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
  return [
    str(await insert_import(session, company, user.id, file_hash=f"{status}-{i}", status=status, created_at=newest - timedelta(hours=i))) for i in range(count)
  ]


@pytest.mark.asyncio
class TestListBankFileImports:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_answers_data_count_limit_and_offset_with_defaults(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    ids = await _imports(session, company, user, 21)
    other = await make_company(session, user, active=False)
    await insert_import(session, other, user.id)

    response = await client.get(URL)
    body = response.json()

    assert response.status_code == 200
    assert [row["id"] for row in body["data"]] == ids[:20]
    assert (body["count"], body["limit"], body["offset"]) == (21, 20, 0)
    assert {k: body["data"][0][k] for k in ("filename", "file_format", "transaction_count", "status")} == {
      "filename": "kontoutdrag-2026.csv",
      "file_format": "swedbank",
      "transaction_count": 212,
      "status": "completed",
    }

  async def test_applies_the_status_filter_and_a_custom_limit_and_offset(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    completed = await _imports(session, company, user, 12)
    await _imports(session, company, user, 2, status="undone")

    response = await client.get(URL, params={"status": "completed", "limit": "5", "offset": "10"})
    body = response.json()

    assert response.status_code == 200
    assert [row["id"] for row in body["data"]] == completed[10:]
    assert (body["count"], body["limit"], body["offset"]) == (12, 5, 10)

  @pytest.mark.parametrize(
    "params",
    [
      pytest.param({"limit": "abc"}, id="non-numeric limit"),
      pytest.param({"limit": "12abc"}, id="partial-integer limit"),
      pytest.param({"limit": "-1"}, id="negative limit"),
      pytest.param({"limit": "0"}, id="zero limit"),
      pytest.param({"limit": "101"}, id="limit above the cap"),
      pytest.param({"offset": "-5"}, id="negative offset"),
      pytest.param({"offset": "NaN"}, id="non-numeric offset"),
      pytest.param({"status": "sabotage"}, id="unknown status"),
    ],
  )
  async def test_answers_a_mapped_400_for_a_query_it_cannot_use(
    self, client: httpx.AsyncClient, company: UUID, params: dict[str, str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def no_read(*args: object) -> None:
      raise AssertionError("invalid input must never reach the query")

    monkeypatch.setattr(endpoints, "attempt", no_read)
    response = await client.get(URL, params=params)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BANK_FILE_LIST_INVALID_QUERY"

  async def test_accepts_the_boundary_values(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _imports(session, company, user, 2)

    smallest = await client.get(URL, params={"limit": "1", "offset": "0"})
    largest = await client.get(URL, params={"limit": "100"})

    assert (smallest.status_code, len(smallest.json()["data"])) == (200, 1)
    assert (largest.status_code, len(largest.json()["data"])) == (200, 2)

  async def test_answers_500_with_a_swedish_message_on_a_database_error(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE bank_file_imports RENAME COLUMN company_id TO tenant_id"))

    response = await client.get(URL)

    assert response.status_code == 500
    assert response.json() == {"error": "Något gick fel. Försök igen, och kontakta support om det fortsätter."}

  async def test_answers_500_for_an_offset_past_the_total(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # PostgREST refused such a range (416, PGRST103), which the TS route answered as its 500; an offset at the total is an
    # empty page.
    await _imports(session, company, user, 2)
    await _imports(session, company, user, 1, status="failed")

    at_the_total = await client.get(URL, params={"status": "completed", "offset": "2"})
    past_it = await client.get(URL, params={"status": "completed", "offset": "3"})

    assert (at_the_total.status_code, at_the_total.json()) == (200, {"data": [], "count": 2, "limit": 20, "offset": 2})
    assert (past_it.status_code, past_it.json()) == (500, {"error": "Något gick fel. Försök igen, och kontakta support om det fortsätter."})
