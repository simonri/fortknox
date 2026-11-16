"""Ports of the settings page route tests:

- src/app/api/settings/rot-rut-signal/__tests__/route.test.ts (4)
- src/app/api/settings/vacation-year-basis/__tests__/route.test.ts (4)

plus cases for GET/PUT /settings (src/app/api/settings/route.ts has no test file of its own; its service's tests are
tenancy.api.04's). The TS mocked the Supabase client; here the rows are real and a failing read is a renamed table
inside the test's transaction. PUT /settings reaches the tax deadline generator on every save (a tax stub), so the
cases that save are needs_stub until tax lands.
"""

import itertools
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_pnr = itertools.count(1000)


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def insert_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, deduction_total: int) -> None:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund', 'individual')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  await session.execute(
    text("""
      INSERT INTO invoices (user_id, company_id, customer_id, invoice_date, due_date, currency, vat_treatment, vat_rate, deduction_total)
      VALUES (:u, :c, :customer, '2026-09-01', '2026-09-30', 'SEK', 'standard_25', 25, :d)
    """),
    {"u": user_id, "c": company_id, "customer": customer_id, "d": deduction_total},
  )


async def insert_vacation_balance(session: AsyncSession, user_id: UUID, company_id: UUID, status: str) -> None:
  employee_id = (
    await session.execute(
      text("""
        INSERT INTO employees (company_id, user_id, first_name, last_name, personnummer, personnummer_last4,
          employment_type, employment_start, employment_degree, salary_type)
        VALUES (:c, :u, 'Anna', 'Anställd', :pnr, '1234', 'employee', '2026-01-01', 100, 'monthly')
        RETURNING id
      """),
      {"c": company_id, "u": user_id, "pnr": f"19900101{next(_pnr) % 9000 + 1000}"},
    )
  ).scalar_one()
  await session.execute(
    text("INSERT INTO employee_vacation_balances (company_id, employee_id, vacation_year_start, status) VALUES (:c, :e, '2026-04-01', :s)"),
    {"c": company_id, "e": employee_id, "s": status},
  )


@pytest_asyncio.fixture
async def settings_row(session: AsyncSession, user: User, company: UUID) -> UUID:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, entity_type, company_name) VALUES (:c, :u, 'aktiebolag', 'Acme AB')"),
    {"c": company, "u": user.id},
  )
  return company


class TestRotRutSignal:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/rot-rut-signal")).status_code == 401

  async def test_reports_a_signal_when_invoices_with_rot_rut_deductions_exist(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_invoice(session, user.id, company, 1875)
    response = await client.get("/settings/rot-rut-signal")
    assert response.status_code == 200
    assert response.json()["data"]["has_rot_rut"] is True

  async def test_reports_no_signal_when_no_such_invoices_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_invoice(session, user.id, company, 0)
    response = await client.get("/settings/rot-rut-signal")
    assert response.status_code == 200
    assert response.json()["data"]["has_rot_rut"] is False

  async def test_fails_closed_on_a_query_error(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE invoices RENAME COLUMN deduction_total TO deduction_total_gone"))
    response = await client.get("/settings/rot-rut-signal")
    assert response.status_code == 200
    assert response.json()["data"]["has_rot_rut"] is False


class TestVacationYearBasis:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/vacation-year-basis")).status_code == 401

  async def test_offers_the_choice_while_no_vacation_balances_are_open(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_vacation_balance(session, user.id, company, "closed")
    response = await client.get("/settings/vacation-year-basis")
    assert response.status_code == 200
    assert response.json() == {"data": {"changeable": True, "reason": None}}

  async def test_locks_it_with_the_settings_service_refusal_while_open_balances_exist(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_vacation_balance(session, user.id, company, "open")
    response = await client.get("/settings/vacation-year-basis")
    assert response.status_code == 200
    assert response.json() == {"data": {"changeable": False, "reason": "SETTINGS_VACATION_BASIS_OPEN_BALANCES"}}

  async def test_fails_with_an_error_never_a_choice_when_the_check_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await session.execute(text("ALTER TABLE employee_vacation_balances RENAME COLUMN status TO status_gone"))
    response = await client.get("/settings/vacation-year-basis")
    assert response.status_code >= 500


@pytest.mark.usefixtures("settings_row")
class TestGetSettings:
  async def test_returns_the_row_with_the_company_entity_type_as_fallback(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET entity_type = NULL, city = 'Lund' WHERE company_id = :c"), {"c": company})
    response = await client.get("/settings")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["city"] == "Lund"
    assert data["entity_type"] == "aktiebolag"
    assert data["company_id"] == str(company)

  async def test_answers_500_when_the_company_has_no_settings_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    response = await client.get("/settings")
    assert response.status_code == 500
    assert isinstance(response.json()["error"], str)


@pytest.mark.usefixtures("settings_row")
class TestPutSettings:
  async def test_refuses_a_viewer_before_validating(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    response = await client.put("/settings", json={"city": "Lund"})
    assert response.status_code == 403

  async def test_answers_400_for_an_invalid_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.put("/settings", json={"invoice_qr_mode": "qr"})
    assert response.status_code == 400

  async def test_refuses_reminder_days_out_of_order_with_the_registry_message(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.put("/settings", json={"reminder_days_level_1": 40, "reminder_days_level_2": 30})
    assert response.status_code == 400
    assert isinstance(response.json()["error"], str)

  async def test_refuses_a_non_january_fiscal_year_for_an_enskild_firma(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE company_settings SET entity_type = 'enskild_firma' WHERE company_id = :c"), {"c": company})
    response = await client.put("/settings", json={"fiscal_year_start_month": 7})
    assert response.status_code == 400

  async def test_refuses_half_a_share_capital_pair(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.put("/settings", json={"aktiekapital": 25000})
    assert response.status_code == 400

  @pytest.mark.needs_stub("api.deadlines.service.has_tax_relevant_fields")
  async def test_saves_and_returns_the_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    response = await client.put("/settings", json={"city": "Lund"})
    assert response.status_code == 200
    body = response.json()
    assert body["data"]["city"] == "Lund"
    assert body["dimension_codes_imported"] is None
