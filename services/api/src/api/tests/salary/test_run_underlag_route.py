"""Port of src/app/api/salary/runs/[id]/underlag/pdf/__tests__/route.test.ts (4 cases).

The TS mocked renderToBuffer ("layout is covered by the template test"); here the WeasyPrint template renders and
the case reads the PDF's text (pypdfium2). The posted verifikat is a real salary_payment entry of the run."""

from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, insert_employee, insert_run, insert_run_employee, salary_entry
from api.tests.salary.test_payment_routes import pdf_text
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs/{}/underlag/pdf"


async def booked_run(session: AsyncSession, company: UUID, user: User, status: str = "booked") -> UUID:
  await session.execute(text("UPDATE companies SET name = 'Testbolaget AB', org_number = '556677-8899' WHERE id = :c"), {"c": company})
  await session.execute(text("UPDATE company_settings SET company_name = 'Testbolaget AB' WHERE company_id = :c"), {"c": company})
  return await insert_run(session, company, user.id, period_month=8, payment_date="2026-08-25", status=status)


async def test_returns_401_when_not_authenticated(app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await booked_run(session, company, user)
  assert (await anonymous(app, "GET", URL.format(run_id))).status_code == 401


async def test_returns_404_salary_run_not_found_for_an_unknown_run(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(URL.format("00000000-0000-0000-0000-000000000001"))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"


async def test_returns_409_for_a_run_that_is_not_booked_yet(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await booked_run(session, company, user, status="approved")
  res = await client.get(URL.format(run_id))
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "SALARY_RUN_UNDERLAG_NOT_BOOKED"


async def test_renders_the_pdf_for_a_booked_run(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await booked_run(session, company, user)
  entry = await salary_entry(
    session, company, user.id, run_id, [("7210", 100, 0), ("1930", 0, 100)], description="Lön augusti 2026", voucher_series="L", voucher_number=8
  )
  await session.execute(text("UPDATE salary_runs SET salary_entry_id = :e WHERE id = :r"), {"e": entry, "r": run_id})
  res = await client.get(URL.format(run_id))
  assert res.status_code == 200
  assert res.headers["Content-Type"] == "application/pdf"
  assert "lonesammanstallning_2026-08.pdf" in res.headers["Content-Disposition"]
  printed = pdf_text(res.content)
  assert "Lönesammanställning" in printed
  assert "Verifikationer: L-8" in printed
  assert "L-8 · Lön augusti 2026" in printed
  assert "Konto 7210" in printed


async def test_prints_the_employee_rows_and_the_correction_notice(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  """Not in the TS (the template test covered the layout): the journal rows, the totals and the corrected notice."""
  run_id = await booked_run(session, company, user, status="corrected")
  bertil = await insert_employee(session, company, user.id, first_name="Bertil", last_name="Åberg", personnummer="199001011234")
  anna = await insert_employee(session, company, user.id, first_name="Anna", last_name="Öst", personnummer="198502023456")
  for eid, gross in ((bertil, 30000), (anna, 25000.5)):
    await insert_run_employee(session, company, run_id, eid, gross_salary=gross, tax_withheld=6000, net_salary=gross - 6000, avgifter_amount=9426)
  res = await client.get(URL.format(run_id))
  assert res.status_code == 200
  printed = pdf_text(res.content)
  assert "Lönekörningen har korrigerats genom en rättelsekörning" in printed
  assert printed.index("Anna Öst") < printed.index("Bertil Åberg")
  assert "55 000,50" in printed.replace(" ", " ")
  assert "Summa (2 anställda)" in printed
  assert "Nollkörning: inga verifikationer bokfördes" in printed
