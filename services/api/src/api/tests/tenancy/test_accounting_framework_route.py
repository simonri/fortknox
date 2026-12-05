"""Port of src/app/api/company/accounting-framework/__tests__/route.test.ts (2), GET /company/accounting-framework,
ported early by tenancy.delta.03 with the route.

Accounted queued the fiscal_periods, fiscal_period_frameworks and companies reads; here they are rows in the migrated
database (the fiscal_periods insert trigger writes each year's framework row, which the case then sets), and today is
pinned as the TS mocked todayIsoStockholm.
"""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.route_context import request_user
from api.companies import endpoints
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROUTE = "/company/accounting-framework"


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def set_framework(session: AsyncSession, period_id: UUID, framework: str, source: str) -> None:
  await session.execute(
    text("UPDATE fiscal_period_frameworks SET framework = :f, source = :s, decided_at = CASE WHEN :s = 'election' THEN now() END WHERE fiscal_period_id = :p"),
    {"f": framework, "s": source, "p": period_id},
  )


class TestListAccountingFrameworks:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", ROUTE)).status_code == 401

  async def test_lists_each_rakenskapsar_with_its_own_framework_and_picks_the_year_running_today(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(endpoints, "today_iso_stockholm", lambda: "2026-05-01")
    company_id = await make_company(session, user)
    fp_2025 = await insert_fiscal_period(
      session, user.id, company_id, is_closed=True, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
    )
    fp_2026 = await insert_fiscal_period(session, user.id, company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026")
    await set_framework(session, fp_2025, "k2", "company_default")
    await set_framework(session, fp_2026, "k3", "election")
    await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": company_id})

    response = await client.get(ROUTE)

    assert response.status_code == 200
    data = response.json()["data"]
    assert [(y["id"], y["framework"]) for y in data["years"]] == [(str(fp_2025), "k2"), (str(fp_2026), "k3")]
    assert data["current_fiscal_period_id"] == str(fp_2026)
    assert data["company_framework"] == "k3"

  async def test_a_year_without_its_own_row_reads_the_company_default(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Not a TS case: listFiscalYearFrameworks' fallback (source company_fallback) for a year with no row."""
    monkeypatch.setattr(endpoints, "today_iso_stockholm", lambda: "2026-05-01")
    company_id = await make_company(session, user)
    fp_2026 = await insert_fiscal_period(session, user.id, company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026")
    await session.execute(text("DELETE FROM fiscal_period_frameworks WHERE fiscal_period_id = :p"), {"p": fp_2026})
    await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": company_id})

    data = (await client.get(ROUTE)).json()["data"]

    assert [(y["framework"], y["source"], y["change_reason"]) for y in data["years"]] == [("k3", "company_fallback", None)]
