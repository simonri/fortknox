"""Port of src/app/api/v1/operations/[id]/__tests__/route.test.ts.

The handler runs behind public_api's withApiV1 port, still a stub (run_v1). Here it gets a v1 route context double whose company gate
answers as the wrapper's does, stand-ins for the v1 envelope helpers, and for getOperation the company-scoped read; the rows are
real. The cases about the wrapper's own decisions (the 401, the key allowlist, a viewer's read) and about failAbandonedOperation run
through the mounted route and wait for public_api (needs_stub).
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.api_keys import service as api_keys
from api.common.errors import entry_for
from api.common.logger import create_logger
from api.operations.endpoints import POLL_ENDPOINT, poll_operation
from api.public_v1 import service as public_v1
from api.reconciliation import db
from api.tests.fixtures.pg import Seeded, insert_company, seed_company
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

WRAPPER = "api.public_v1.service.run_v1"
NOT_FOUND = {"code": "NOT_FOUND", "details": {"resource": "operation"}}


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def insert_operation(session: AsyncSession, company: Seeded, **values: Any) -> str:
  row = {
    "id": uuid4(),
    "company_id": company.company_id,
    "user_id": company.user_id,
    "operation_type": "fiscal_periods.year_end",
    "status": "succeeded",
    "started_at": datetime(2026, 5, 12, 10, 1, 23, tzinfo=UTC),
    "completed_at": datetime(2026, 5, 12, 10, 1, 48, tzinfo=UTC),
    **values,
  }
  statement = f"""
    INSERT INTO operations ({", ".join(row)}, progress, result)
    VALUES ({", ".join(f":{c}" for c in row)}, '{{"phase": "committed", "current": 1, "total": 1}}', '{{"journal_entries_created": 4}}')
  """
  await session.execute(text(statement), row)
  return str(row["id"])


@dataclass
class Ctx:
  session: AsyncSession
  reachable: set[UUID]
  request_id: str = "req_test"
  log: Any = field(default_factory=lambda: create_logger("test"))

  async def check_company_access(self, company_id: UUID, *, not_found_details: dict[str, Any] | None = None) -> Response | None:
    return None if company_id in self.reachable else _refusal("NOT_FOUND", not_found_details)


def _refusal(code: str, details: Any) -> JSONResponse:
  return JSONResponse({"error": {"code": code, **({"details": details} if details else {})}}, status_code=entry_for(code).http_status)


@pytest.fixture(autouse=True)
def reads(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
  """The v1 helpers' stand-ins; the list holds the operations whose body was read."""
  read: list[UUID] = []

  async def from_code(code: str, log: Any, *, request_id: str, details: Any = None, status: int | None = None) -> Response:
    return _refusal(code, details)

  async def get_operation(session: AsyncSession, operation_id: UUID, company_id: UUID) -> dict[str, Any] | None:
    read.append(operation_id)
    return await db.one(session, "SELECT * FROM operations WHERE id = :id AND company_id = :c", {"id": operation_id, "c": company_id})

  async def as_stored(session: AsyncSession, row: dict[str, Any], log: Any) -> dict[str, Any]:
    return row

  monkeypatch.setattr(public_v1, "v1_error_response_from_code", from_code)
  monkeypatch.setattr(public_v1, "ok", lambda data, *, request_id: JSONResponse({"data": data, "meta": {"request_id": request_id}}))
  monkeypatch.setattr(public_v1, "get_operation", get_operation)
  monkeypatch.setattr(public_v1, "fail_abandoned_operation", as_stored)
  return read


async def poll(session: AsyncSession, operation_id: str, *reachable: UUID) -> tuple[int, dict[str, Any]]:
  response = await poll_operation(Ctx(session, set(reachable)), operation_id)  # type: ignore[arg-type]
  return response.status_code, json.loads(bytes(response.body))


class TestPollOperation:
  async def test_400_for_a_non_uuid_id(self, session: AsyncSession, company: Seeded) -> None:
    status, body = await poll(session, "not-a-uuid", company.company_id)
    assert (status, body["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert body["error"]["details"] == {"field": "id", "message": "Operation id must be a UUID."}

  async def test_404_for_an_unknown_operation_id(self, session: AsyncSession, company: Seeded) -> None:
    assert await poll(session, str(uuid4()), company.company_id) == (404, {"error": NOT_FOUND})

  async def test_returns_the_operation_for_a_company_the_key_may_reach(self, session: AsyncSession, company: Seeded) -> None:
    operation_id = await insert_operation(session, company)
    status, body = await poll(session, operation_id, company.company_id)
    assert status == 200
    assert body["data"] == {
      "operation_id": operation_id,
      "type": "fiscal_periods.year_end",
      "status": "succeeded",
      "progress": {"phase": "committed", "current": 1, "total": 1},
      "result": {"journal_entries_created": 4},
      "error": None,
      "started_at": "2026-05-12T10:01:23+00:00",
      "completed_at": "2026-05-12T10:01:48+00:00",
      "poll_url": f"/api/v1/operations/{operation_id}",
      "webhook_event": "operation.completed",
    }
    assert set(body["data"]) == set(POLL_ENDPOINT["example"]["response"]["data"])

  async def test_404_for_a_company_out_of_reach_shaped_like_an_unknown_id(self, session: AsyncSession, company: Seeded, reads: list[UUID]) -> None:
    operation_id = await insert_operation(session, company)
    other = await insert_company(session, company.user_id)
    assert await poll(session, operation_id, other) == (404, {"error": NOT_FOUND})
    # The operation's body was never read.
    assert reads == []

  async def test_answers_what_the_abandoned_check_made_of_the_row(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failed(session: AsyncSession, row: dict[str, Any], log: Any) -> dict[str, Any]:
      return {**row, "status": "failed", "error": {"code": "OPERATION_ABANDONED"}}

    monkeypatch.setattr(public_v1, "fail_abandoned_operation", failed)
    operation_id = await insert_operation(session, company, status="running", completed_at=None)
    _, body = await poll(session, operation_id, company.company_id)
    assert (body["data"]["status"], body["data"]["error"]) == ("failed", {"code": "OPERATION_ABANDONED"})


class TestThroughTheWrapper:
  """The mounted route with a real API key, once public_api's wrapper and operation helpers are ported."""

  async def get(self, client: httpx.AsyncClient, operation_id: str, key: str | None = "gnubok_sk_x") -> httpx.Response:
    return await client.get(f"/api/v1/operations/{operation_id}", headers={"Authorization": f"Bearer {key}"} if key else {})

  @pytest.fixture
  def key(self, monkeypatch: pytest.MonkeyPatch, company: Seeded) -> dict[str, Any]:
    """The fields validate_api_key answers; a test narrows them."""
    answer: dict[str, Any] = {
      "user_id": company.user_id,
      "company_id": company.company_id,
      "scopes": ["operations:read"],
      "allowed_company_ids": None,
      "read_only_company_ids": None,
    }

    async def validate(session: AsyncSession, key: str) -> Any:
      return api_keys.ApiKeyAuth(**answer)

    monkeypatch.setattr(api_keys, "validate_api_key", validate)
    return answer

  @pytest.mark.needs_stub(WRAPPER)
  async def test_401_without_a_bearer_token(self, client: httpx.AsyncClient) -> None:
    assert (await self.get(client, str(uuid4()), key=None)).status_code == 401

  @pytest.mark.needs_stub(WRAPPER)
  async def test_404_for_a_non_member_shaped_like_an_unknown_id(
    self, client: httpx.AsyncClient, session: AsyncSession, company: Seeded, key: dict[str, Any]
  ) -> None:
    operation_id = await insert_operation(session, company)
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": company.company_id})
    response = await self.get(client, operation_id)
    assert (response.status_code, response.json()["error"]["details"]) == (404, {"resource": "operation"})

  @pytest.mark.needs_stub(WRAPPER)
  async def test_404_outside_the_key_allowlist_and_200_inside_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: Seeded, key: dict[str, Any]
  ) -> None:
    operation_id = await insert_operation(session, company)
    other = await insert_company(session, company.user_id)
    key["allowed_company_ids"] = [other]
    response = await self.get(client, operation_id)
    assert (response.status_code, response.json()["error"]["details"]) == (404, {"resource": "operation"})
    key["allowed_company_ids"] = [other, company.company_id]
    assert (await self.get(client, operation_id)).json()["data"]["operation_id"] == operation_id

  @pytest.mark.needs_stub(WRAPPER)
  async def test_lets_a_read_only_connection_and_a_viewer_poll(
    self, client: httpx.AsyncClient, session: AsyncSession, company: Seeded, key: dict[str, Any]
  ) -> None:
    key["allowed_company_ids"] = key["read_only_company_ids"] = [company.company_id]
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": company.company_id})
    assert (await self.get(client, await insert_operation(session, company))).status_code == 200


class TestAnOperationWhoseRequestWasKilled:
  ABANDONED = "api.public_v1.service.fail_abandoned_operation"

  @pytest.fixture(autouse=True)
  def reads(self) -> None:
    """The real helpers, in place of the stand-ins."""

  async def started(self, session: AsyncSession, company: Seeded, minutes_ago: int) -> str:
    started_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return await insert_operation(session, company, status="running", started_at=started_at, completed_at=None)

  @pytest.mark.needs_stub(ABANDONED)
  async def test_is_reported_and_stored_as_failed_once_older_than_any_route_may_run(self, session: AsyncSession, company: Seeded) -> None:
    operation_id = await self.started(session, company, 16)
    _, body = await poll(session, operation_id, company.company_id)
    assert (body["data"]["status"], body["data"]["error"]["code"]) == ("failed", "OPERATION_ABANDONED")
    assert "may be partly or fully done" in body["data"]["error"]["message"]
    assert body["data"]["completed_at"]
    stored = await db.one(session, "SELECT status, error FROM operations WHERE id = CAST(:id AS uuid)", {"id": operation_id})
    assert stored == {"status": "failed", "error": body["data"]["error"]}

  @pytest.mark.needs_stub(ABANDONED)
  async def test_stays_running_while_its_request_may_still_be_alive(self, session: AsyncSession, company: Seeded) -> None:
    operation_id = await self.started(session, company, 10)
    _, body = await poll(session, operation_id, company.company_id)
    assert body["data"]["status"] == "running"

  @pytest.mark.needs_stub(ABANDONED)
  async def test_answers_the_stored_row_when_the_request_itself_resolved_it_first(self, session: AsyncSession, company: Seeded) -> None:
    operation_id = await self.started(session, company, 16)
    read = await public_v1.get_operation(session, UUID(operation_id), company.company_id)
    assert read is not None
    await session.execute(text("UPDATE operations SET status = 'succeeded', completed_at = now() WHERE id = CAST(:id AS uuid)"), {"id": operation_id})
    answered = await public_v1.fail_abandoned_operation(session, read, create_logger("test"))
    assert answered["status"] == "succeeded"
