"""Port of src/app/api/skatteverket/tax-payments/[period]/mark-paid/__tests__/route.test.ts (5 cases) against the real
route and table."""

from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.salary.conftest import anonymous, as_viewer, insert_row, refuse, row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/skatteverket/tax-payments/2026-04/mark-paid"


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


async def _agi(session: AsyncSession, company_id: UUID, user: User, month: int = 4) -> UUID:
  values = {"company_id": company_id, "user_id": user.id, "period_year": 2026, "period_month": month, "xml_content": "<x/>", "individuppgifter": "[]"}
  return await insert_row(session, "agi_declarations", values)


class TestMarkTaxPaymentPaid:
  async def test_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL)).status_code == 401

  async def test_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(URL)).status_code == 403

  async def test_400_for_an_invalid_period(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/skatteverket/tax-payments/nope/mark-paid")
    assert res.status_code == 400
    assert res.json() == {"error": "Ogiltig period. Använd YYYY-MM (t.ex. 2026-04)."}

  async def test_404_when_the_period_has_no_agi(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await _agi(session, company, user, month=5)
    other = await make_company(session, user, active=False)
    await _agi(session, other, user)
    res = await client.post(URL)
    assert res.status_code == 404
    assert res.json() == {"error": "Ingen AGI för perioden 2026-04."}

  async def test_marks_the_period_paid(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    agi, may = await _agi(session, company, user), await _agi(session, company, user, month=5)
    res = await client.post(URL)
    assert (res.status_code, res.json()) == (200, {"data": {"ok": True}})
    assert (await row(session, "agi_declarations", agi))["tax_paid_at"] is not None
    assert (await row(session, "agi_declarations", may))["tax_paid_at"] is None

  async def test_a_refused_update_answers_the_users_message(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await _agi(session, company, user)
    await refuse(session, "agi_declarations", when="BEFORE UPDATE", message="secret internals", errcode="42501")
    res = await client.post(URL)
    assert res.status_code == 500
    assert "secret internals" not in res.json()["error"]
