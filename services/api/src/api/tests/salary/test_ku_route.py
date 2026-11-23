"""Port of src/app/api/salary/ku/[year]/__tests__/route.test.ts (13 cases).

The TS test queued the company, settings, profile and roster reads and stubbed generateKU10Xml to capture what the
route aggregated. Here those are rows, and the generator is captured the same way (its bytes are pinned by
tests/parity/salary/ku10_xml)."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.salary import declaration_endpoints
from api.tests.salary.conftest import anonymous, insert_employee, insert_line_item, insert_run, insert_run_employee
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CAR = {"item_type": "benefit_car", "amount": 6664}


def payment(amount: float) -> dict[str, Any]:
  return {"item_type": "net_deduction_benefit_payment", "amount": amount}


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
  calls: list[tuple[Any, Any]] = []

  def fake(company: Any, employees: Any) -> str:
    calls.append((company, employees))
    return "<ku10/>"

  monkeypatch.setattr(declaration_endpoints, "generate_ku10_xml", fake)
  return calls


@pytest_asyncio.fixture
async def employee(session: AsyncSession, user: User, company: UUID) -> UUID:
  await session.execute(text("UPDATE companies SET name = 'Test AB', org_number = '556123-4567' WHERE id = :c"), {"c": company})
  await session.execute(
    text("UPDATE company_settings SET company_name = 'Test AB', org_number = '556123-4567', phone = '0701234567', email = 'ku@test.se' WHERE company_id = :c"),
    {"c": company},
  )
  return await insert_employee(session, company, user.id, specification_number=1)


async def payslip(
  session: AsyncSession,
  user: User,
  company: UUID,
  employee_id: UUID,
  lines: list[dict[str, Any]],
  benefit_values: float,
  *,
  status: str = "booked",
  month: int = 9,
) -> None:
  run_id = await insert_run(session, company, user.id, period_year=2026, period_month=month, status=status)
  sre = await insert_run_employee(
    session, company, run_id, employee_id, gross_salary=48000, benefit_values=benefit_values, tax_withheld=10050, avgifter_basis=48000
  )
  for li in lines:
    await insert_line_item(session, company, sre, **li)


def aggregated(calls: list[tuple[Any, Any]]) -> dict[str, Any]:
  return calls[0][1][0]


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "GET", "/salary/ku/2026")).status_code == 401


async def test_returns_400_for_an_invalid_year(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/salary/ku/1999")
  assert res.status_code == 400
  assert res.json()["error"] == "Ogiltigt år"


async def test_returns_400_for_a_year_in_non_ascii_digits(client: httpx.AsyncClient, company: UUID) -> None:
  # parseInt reads only ASCII digits: Arabic-Indic 2026 is NaN.
  res = await client.get("/salary/ku/\u0662\u0660\u0662\u0666")
  assert res.status_code == 400
  assert res.json()["error"] == "Ogiltigt år"


async def test_returns_404_when_the_company_is_not_found(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  # The companies read answers no row (Accounted's queued `{ data: null }`): the route's read fails, so `.single()`
  # has no data, while the company context (which never reads org_number) still resolves.
  await session.execute(text("ALTER TABLE companies RENAME COLUMN org_number TO org_number_gone"))
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 404


async def test_returns_404_when_the_year_has_no_booked_runs(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR], 6664, status="draft")
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 404
  assert "Inga bokförda lönekörningar" in res.json()["error"]


async def test_happy_path_a_car_benefit_with_no_payment_is_reported_in_full(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR], 6664, month=8)
  await payslip(session, user, company, employee, [CAR], 6664)
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 200
  assert res.text == "<ku10/>"
  agg = aggregated(captured)
  assert (agg["totalGross"], agg["totalTax"], agg["benefitCar"]) == (96000, 20100, 13328)


async def test_a_fully_paid_benefit_leaves_no_formansvarde(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR, payment(-6664)], 0)
  await client.get("/salary/ku/2026")
  assert "benefitCar" not in aggregated(captured)


async def test_the_reduction_is_per_payslip(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR, payment(-6664)], 0, month=8)
  await payslip(session, user, company, employee, [CAR], 6664)
  await client.get("/salary/ku/2026")
  assert aggregated(captured)["benefitCar"] == 6664


async def test_an_over_payment_never_eats_into_another_month(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR, payment(-9000)], 0, month=8)
  await payslip(session, user, company, employee, [CAR], 6664)
  await client.get("/salary/ku/2026")
  assert aggregated(captured)["benefitCar"] == 6664


async def test_partial_payment_benefit_minus_payment(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR, payment(-2000)], 4664)
  await client.get("/salary/ku/2026")
  assert aggregated(captured)["benefitCar"] == 4664


async def test_refuses_a_booked_payslip_calculated_before_the_reduction_existed(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR, payment(-6664)], 6664)
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 422
  error = res.json()["error"]
  assert "Anställd 1, 2026-09" in error
  assert "Korrigera lönekörning" in error
  assert "kontrolluppgiften" in error
  assert captured == []


async def test_one_stale_payslip_stops_the_whole_year(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR, payment(-6664)], 0, month=8)
  await payslip(session, user, company, employee, [CAR, payment(-6664)], 6664)
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 422
  assert captured == []


async def test_never_trips_on_a_payslip_without_a_benefit_payment(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR], 0)
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 200
  assert aggregated(captured)["benefitCar"] == 6664


async def test_returns_422_when_a_payment_sits_next_to_several_benefit_types(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID, captured: list[Any]
) -> None:
  await payslip(session, user, company, employee, [CAR, {"item_type": "benefit_meals", "amount": 2480}, payment(-2480)], 9144)
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 422
  assert "flera förmånstyper" in res.json()["error"]
  assert captured == []


async def test_the_real_generator_writes_the_attachment(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, employee: UUID) -> None:
  """Not in the TS (the generator was mocked there): the route's headers and the generated file end to end."""
  await payslip(session, user, company, employee, [CAR], 6664)
  res = await client.get("/salary/ku/2026")
  assert res.status_code == 200
  assert res.headers["content-type"] == "application/xml; charset=utf-8"
  assert res.headers["content-disposition"] == 'attachment; filename="KU10_556123-4567_2026.xml"'
  assert "<FormanBil faltkod=\"012\">6664</FormanBil>" in res.text
  assert "<UppgiftslamnarId>165561234567</UppgiftslamnarId>" in res.text
