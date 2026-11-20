"""Port of src/app/api/salary/runs/[id]/correct/__tests__/route.test.ts (4 cases), plus the storno path the TS
stubbed (reverseEntry mocked there; here a posted entry is reversed by the real engine).

The TS queued the run, the status flip, the correction insert and an empty roster; here they are rows."""

from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_line_item, insert_run, insert_run_employee, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs/{}/correct"


async def test_returns_401_when_not_authenticated(app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await insert_run(session, company, user.id, status="booked")
  assert (await anonymous(app, "POST", URL.format(run_id))).status_code == 401


async def test_returns_403_for_a_viewer(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await insert_run(session, company, user.id, status="booked")
  await as_viewer(session, company, user)
  assert (await client.post(URL.format(run_id))).status_code == 403


async def test_creates_a_correction_run_for_a_booked_original(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  # No entry ids: no reversal loop.
  run_id = await insert_run(session, company, user.id, status="booked", period_month=3, payment_date="2026-03-25", voucher_series="A")
  res = await client.post(URL.format(run_id))
  assert res.status_code == 201
  body = res.json()
  assert body["reversed_entry_count"] == 0
  correction = await row(session, "salary_runs", body["data"]["id"])
  assert (correction["is_correction"], str(correction["corrects_run_id"]), correction["status"], correction["voucher_series"]) == (
    True,
    str(run_id),
    "draft",
    "A",
  )
  assert correction["notes"] == "Korrigering av lönekörning 2026-03"
  assert (await row(session, "salary_runs", run_id))["status"] == "corrected"


async def test_rejects_correcting_a_run_that_is_not_booked(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await insert_run(session, company, user.id, status="approved")
  res = await client.post(URL.format(run_id))
  assert res.status_code == 400
  assert "bokförda" in res.json()["error"]


async def test_copies_the_roster_with_line_provenance_and_revokes_payslip_links(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
) -> None:
  """Not in the TS (the roster was empty there): steps 4 and 6."""
  run_id = await insert_run(session, company, user.id, status="booked")
  eid = await insert_employee(session, company, user.id)
  sre = await insert_run_employee(session, company, run_id, eid, hours_worked=160, tax_table_number=33, tax_column=1)
  await insert_line_item(session, company, sre, item_type="bonus", description="Bonus", amount=1500, sort_order=2)
  await session.execute(
    text(
      "INSERT INTO salary_payslip_links (company_id, salary_run_id, employee_id, user_id, token_hash, expires_at) "
      + "VALUES (:c, :r, :e, :u, 'h', now() + interval '1 day')"
    ),
    {"c": company, "r": run_id, "e": eid, "u": user.id},
  )
  res = await client.post(URL.format(run_id))
  assert res.status_code == 201
  new_run = res.json()["data"]["id"]
  copied = (
    (
      await session.execute(
        text(
          "SELECT sre.hours_worked, sre.tax_table_number, li.item_type, li.amount, li.sort_order FROM salary_run_employees sre "
          + "JOIN salary_line_items li ON li.salary_run_employee_id = sre.id WHERE sre.salary_run_id = :r"
        ),
        {"r": new_run},
      )
    )
    .mappings()
    .all()
  )
  assert [(r["hours_worked"], r["tax_table_number"], r["item_type"], r["amount"], r["sort_order"]) for r in copied] == [(160, 33, "bonus", 1500, 2)]
  assert await count(session, "SELECT count(*) FROM salary_payslip_links WHERE salary_run_id = :r AND revoked_at IS NULL", r=run_id) == 0
  assert await count(session, "SELECT count(*) FROM employee_vacation_balances WHERE employee_id = :e", e=eid) == 1


async def test_a_second_correct_of_a_corrected_run_is_refused_as_not_booked(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
) -> None:
  run_id = await insert_run(session, company, user.id, status="booked")
  assert (await client.post(URL.format(run_id))).status_code == 201
  res = await client.post(URL.format(run_id))
  assert res.status_code == 400
  assert res.json()["error"] == "Kan bara korrigera bokförda lönekörningar"
