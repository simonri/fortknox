"""Ports of src/app/api/audit-trail/__tests__/route.test.ts and audit-log.pg.test.ts.

The route test mocked the auth/company context and the audit service; here the request runs through
with_route_context with its auth dependency overridden as the test user, and the tenancy and bookkeeping stubs are
replaced per test.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.audit import endpoints
from api.bookkeeping.service import AuditLogFilters
from api.common.route_context import request_user
from api.companies import service as companies_service
from api.tests.fixtures.pg import insert_user, refused
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY = UUID("00000000-0000-4000-8000-000000000001")


class FakeAudit:
  def __init__(self) -> None:
    self.calls: list[tuple[UUID, AuditLogFilters]] = []
    self.result: tuple[list[dict[str, Any]], int] | Exception = ([], 0)

  async def __call__(self, session: AsyncSession, company_id: UUID, filters: AuditLogFilters) -> tuple[list[dict[str, Any]], int]:
    self.calls.append((company_id, filters))
    if isinstance(self.result, Exception):
      raise self.result
    return self.result


@pytest.fixture
def audit(monkeypatch: pytest.MonkeyPatch) -> FakeAudit:
  fake = FakeAudit()

  async def get_active_company_id(session: AsyncSession, user_id: UUID) -> UUID:
    return COMPANY

  monkeypatch.setattr(companies_service, "get_active_company_id", get_active_company_id)
  monkeypatch.setattr(endpoints, "get_audit_log", fake)
  return fake


class TestGetAuditTrail:
  @pytest.mark.asyncio
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, audit: FakeAudit) -> None:
    override = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
        response = await anonymous.get("/audit-trail")
    finally:
      app.dependency_overrides[request_user] = override
    assert response.status_code == 401
    assert response.json() == {"error": "Unauthorized"}
    assert audit.calls == []

  @pytest.mark.asyncio
  async def test_returns_400_for_an_unknown_action_filter(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    response = await client.get("/audit-trail", params={"action": "NOT_AN_ACTION"})
    assert response.status_code == 400
    assert response.json()["type"] == "validation_error"
    assert response.json()["errors"][0]["field"] == "action"
    assert audit.calls == []

  @pytest.mark.asyncio
  async def test_returns_400_for_a_non_numeric_page(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    response = await client.get("/audit-trail", params={"page": "abc"})
    assert response.status_code == 400
    assert response.json()["error"] == "Invalid query parameters"
    assert audit.calls == []

  @pytest.mark.asyncio
  async def test_takes_only_ascii_digits_in_a_date_filter(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    # ISO_DATE_RE has no u flag: \d is [0-9] in JS, and fullwidth digits are refused.
    response = await client.get("/audit-trail", params={"from_date": "２０２４-01-01"})
    assert response.status_code == 400
    assert response.json()["errors"][0]["field"] == "from_date"
    assert audit.calls == []

  @pytest.mark.asyncio
  async def test_caps_the_page_size_at_200(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    assert (await client.get("/audit-trail", params={"page_size": "201"})).status_code == 400
    assert (await client.get("/audit-trail", params={"page_size": "200"})).status_code == 200

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ("params", "issue"),
    [
      # AuditTrailQuerySchema.safeParse in Node (zod 4.4.3, Accounted's lockfile).
      ({"from_date": "2024-1-01"}, {"field": "from_date", "code": "invalid_format", "message": "Expected YYYY-MM-DD"}),
      ({"page": "0"}, {"field": "page", "code": "too_small", "message": "Too small: expected number to be >=1"}),
      ({"page": ""}, {"field": "page", "code": "too_small", "message": "Too small: expected number to be >=1"}),
      ({"page": "0.5"}, {"field": "page", "code": "invalid_type", "message": "Invalid input: expected int, received number"}),
      ({"page": "abc"}, {"field": "page", "code": "invalid_type", "message": "Invalid input: expected number, received NaN"}),
      ({"page": "Infinity"}, {"field": "page", "code": "invalid_type", "message": "Invalid input: expected number, received number"}),
      ({"page": "-Infinity"}, {"field": "page", "code": "invalid_type", "message": "Invalid input: expected number, received number"}),
      ({"page": "1e400"}, {"field": "page", "code": "invalid_type", "message": "Invalid input: expected number, received number"}),
      ({"page_size": "201"}, {"field": "page_size", "code": "too_big", "message": "Too big: expected number to be <=200"}),
      ({"page_size": "0"}, {"field": "page_size", "code": "too_small", "message": "Too small: expected number to be >=1"}),
      ({"table_name": ""}, {"field": "table_name", "code": "too_small", "message": "Too small: expected string to have >=1 characters"}),
    ],
  )
  async def test_reports_zods_issue_for_each_bad_filter(
    self, client: httpx.AsyncClient, audit: FakeAudit, params: dict[str, str], issue: dict[str, str]
  ) -> None:
    response = await client.get("/audit-trail", params=params)
    assert response.status_code == 400
    assert response.json()["errors"] == [issue]
    assert audit.calls == []

  @pytest.mark.asyncio
  async def test_coerces_page_as_number_does(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    # Number(' 2 ') is 2 and Number('0x10') is 16.
    assert (await client.get("/audit-trail", params={"page": " 2 ", "page_size": "0x10"})).status_code == 200
    filters = audit.calls[-1][1]
    assert (filters.page, filters.page_size) == (2, 16)
    assert type(filters.page) is int

  @pytest.mark.asyncio
  async def test_returns_audit_log_with_data_and_count_defaulting_pagination(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    entries = [
      {"id": "1", "action": "INSERT", "table_name": "journal_entries", "created_at": "2024-01-01T00:00:00Z"},
      {"id": "2", "action": "COMMIT", "table_name": "journal_entries", "created_at": "2024-01-02T00:00:00Z"},
    ]
    audit.result = (entries, 2)
    response = await client.get("/audit-trail")
    assert response.status_code == 200
    assert response.json() == {"data": entries, "count": 2}
    company_id, filters = audit.calls[0]
    assert company_id == COMPANY
    assert (filters.page, filters.page_size) == (1, 50)

  @pytest.mark.asyncio
  async def test_passes_query_param_filters_to_get_audit_log(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    await client.get(
      "/audit-trail",
      params={
        "action": "INSERT",
        "table_name": "journal_entries",
        "record_id": "rec-1",
        "from_date": "2024-01-01",
        "to_date": "2024-12-31",
        "page": "2",
        "page_size": "25",
      },
    )
    assert audit.calls == [
      (
        COMPANY,
        AuditLogFilters(action="INSERT", table_name="journal_entries", record_id="rec-1", from_date="2024-01-01", to_date="2024-12-31", page=2, page_size=25),
      )
    ]

  @pytest.mark.asyncio
  async def test_returns_the_canonical_error_envelope_on_service_failure(self, client: httpx.AsyncClient, audit: FakeAudit) -> None:
    audit.result = RuntimeError("DB error")
    response = await client.get("/audit-trail")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert response.json()["error"]["message"] == "Ett oväntat serverfel uppstod. Försök igen senare."


class TestAuditLogAppendOnly:
  async def _seed(self, session: AsyncSession) -> UUID:
    user_id = await insert_user(session)
    audit_id = uuid4()
    await session.execute(
      text("INSERT INTO public.audit_log (id, user_id, action, description) VALUES (:id, :user_id, 'SECURITY_EVENT', 'pg-real seed')"),
      {"id": audit_id, "user_id": user_id},
    )
    return audit_id

  @pytest.mark.asyncio
  async def test_rejects_update_on_audit_log_rows(self, session: AsyncSession) -> None:
    audit_id = await self._seed(session)
    async with refused(session, match="(?i)cannot be modified or deleted"):
      await session.execute(text("UPDATE public.audit_log SET description = 'tampered' WHERE id = :id"), {"id": audit_id})

  @pytest.mark.asyncio
  async def test_rejects_delete_on_audit_log_rows(self, session: AsyncSession) -> None:
    audit_id = await self._seed(session)
    async with refused(session, match="(?i)cannot be modified or deleted"):
      await session.execute(text("DELETE FROM public.audit_log WHERE id = :id"), {"id": audit_id})
