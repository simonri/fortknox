"""Port of src/app/api/salary/runs/[id]/paid/__tests__/route.test.ts (7 cases): approved -> paid through
api.salary.mark_paid. crm#1216: a run whose payment date has not come is refused unless the run page's "Har lönen redan
betalats ut?" answer comes with the request."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, insert_run, row
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNKNOWN = "00000000-0000-4000-8000-000000000001"


async def approved_run(session: AsyncSession, company: UUID, user: User, **values: Any) -> UUID:
  return await insert_run(session, company, user.id, **{"status": "approved", "period_month": 9, "total_net": 23000, **values})


class TestPaidRoute:
  async def _post(self, client: httpx.AsyncClient, run_id: Any, body: Any = None) -> httpx.Response:
    return await client.post(f"/salary/runs/{run_id}/paid", json=body)

  async def _status(self, session: AsyncSession, run_id: UUID) -> str:
    return (await row(session, "salary_runs", run_id))["status"]

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/paid")).status_code == 401

  async def test_returns_404_for_a_run_outside_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await self._post(client, UNKNOWN)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SALARY_RUN_NOT_FOUND")

  async def test_returns_400_when_the_run_is_not_approved(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user, status="review")
    res = await self._post(client, run_id)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "SALARY_RUN_MARK_PAID_NOT_APPROVED")
    assert "måste vara godkänd" in res.json()["error"]["message"]
    assert await self._status(session, run_id) == "review"

  async def test_marks_an_approved_run_paid_once_its_payment_date_has_come(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await approved_run(session, company, user, payment_date="2026-01-25")
    res = await self._post(client, run_id)
    assert res.status_code == 200
    data = res.json()["data"]
    assert (set(data), data["id"], data["status"]) == ({"id", "status", "paid_at"}, str(run_id), "paid")
    assert data["paid_at"] is not None
    assert await self._status(session, run_id) == "paid"

  async def test_refuses_a_payment_date_ahead_without_the_confirmation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await approved_run(session, company, user, payment_date="2999-12-31")
    res = await self._post(client, run_id)
    assert res.status_code == 422
    error = res.json()["error"]
    assert error["code"] == "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED"
    assert "utbetalningsdag har inte kommit än" in error["message"]
    assert error["details"]["payment_date"] == "2999-12-31"
    assert await self._status(session, run_id) == "approved"

  async def test_treats_a_confirmation_that_is_not_literally_true_as_missing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await approved_run(session, company, user, payment_date="2999-12-31")
    assert (await self._post(client, run_id, {"confirm_payment_date_ahead": "yes"})).status_code == 422

  async def test_marks_a_run_with_the_payment_date_ahead_paid_when_confirmed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await approved_run(session, company, user, payment_date="2999-12-31")
    res = await self._post(client, run_id, {"confirm_payment_date_ahead": True})
    assert (res.status_code, res.json()["data"]["status"]) == (200, "paid")
