"""GET /salary/runs/{id}/agi/xml (src/app/api/salary/runs/[id]/agi/xml/route.ts has no TS test): auth, the refusals,
the generated file and its stored declaration, the correction path and the period conflict. The XML itself is pinned
byte for byte by tests/parity/salary/agi_xml; here the real generator runs on database rows."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.events.bus import event_bus
from api.models.user import User
from api.tests.salary.conftest import anonymous, count, insert_employee, insert_line_item, insert_run, insert_run_employee, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs/{}/agi/xml"
CALC = {
  "gross_salary": Decimal("30000.99"),
  "tax_withheld": Decimal("7000.75"),
  "net_salary": Decimal("23000.24"),
  "avgifter_amount": Decimal("9426.31"),
  "avgifter_basis": Decimal("30000.99"),
  "avgifter_rate": Decimal("0.3142"),
  "avgifter_category": "standard",
}


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  events: list[dict[str, Any]] = []
  original = event_bus.emit

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> Any:
    events.append({"type": evt.type, "payload": evt.payload.to_wire()})
    return await original(evt, *args, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


async def employer(session: AsyncSession, user: User, company: UUID, *, phone: str = "0701234567") -> None:
  """The contact details the AGI requires: org number, phone, e-mail and the user's name."""
  await session.execute(text("UPDATE companies SET org_number = '556123-4567' WHERE id = :c"), {"c": company})
  await session.execute(
    text("UPDATE company_settings SET org_number = '556123-4567', phone = :p, email = 'lon@acme.se' WHERE company_id = :c"), {"c": company, "p": phone}
  )
  await session.execute(
    text("INSERT INTO profiles (id, email, full_name) VALUES (:u, 'anna@acme.se', 'Anna Admin') ON CONFLICT (id) DO UPDATE SET full_name = 'Anna Admin'"),
    {"u": user.id},
  )


async def calculated_run(session: AsyncSession, user: User, company: UUID, *, status: str = "approved", spec: int = 1, **values: Any) -> tuple[UUID, UUID]:
  run_id = await insert_run(session, company, user.id, period_month=9, payment_date="2026-09-25", status=status, total_gross=Decimal("30000.99"))
  eid = await insert_employee(session, company, user.id, specification_number=spec, f_skatt_status="a_skatt")
  await insert_run_employee(session, company, run_id, eid, **{**CALC, **values})
  return run_id, eid


async def test_returns_401_when_not_authenticated(app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
  run_id, _ = await calculated_run(session, user, company)
  assert (await anonymous(app, "GET", URL.format(run_id))).status_code == 401


async def test_returns_404_for_an_unknown_run(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(URL.format("00000000-0000-0000-0000-000000000001"))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"


async def test_refuses_a_draft_run(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  await employer(session, user, company)
  run_id, _ = await calculated_run(session, user, company, status="draft")
  res = await client.get(URL.format(run_id))
  assert res.status_code == 400
  body = res.json()["error"]
  assert body["code"] == "AGI_GENERATE_NOT_BOOKABLE"
  assert body["details"] == {"current_status": "draft", "eligible_statuses": ["review", "approved", "paid", "booked", "corrected"]}


async def test_refuses_missing_contact_details_naming_them(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  await employer(session, user, company, phone="")
  run_id, _ = await calculated_run(session, user, company)
  res = await client.get(URL.format(run_id))
  assert res.status_code == 400
  body = res.json()["error"]
  assert body["code"] == "AGI_INCOMPLETE_DATA"
  assert body["details"]["missing_fields"] == ["telefon"]
  assert body["details"]["message"].startswith("AGI kan inte genereras, följande uppgifter saknas: telefon.")


async def test_generates_the_declaration_for_the_payout_month_and_stores_it(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list[dict[str, Any]]
) -> None:
  await employer(session, user, company)
  # An August run paid 25 September is declared in September (kontantprincipen).
  run_id = await insert_run(session, company, user.id, period_month=8, payment_date="2026-09-25", status="booked", total_gross=Decimal("30000.99"))
  eid = await insert_employee(session, company, user.id, specification_number=7, f_skatt_status="a_skatt")
  sre = await insert_run_employee(session, company, run_id, eid, **CALC)
  await insert_line_item(session, company, sre, item_type="benefit_meals", amount=Decimal("1200.50"))
  await session.execute(
    text("INSERT INTO salary_absence_days (company_id, employee_id, absence_date, absence_type, hours) VALUES (:c, :e, '2026-08-12', 'vab', 4.5)"),
    {"c": company, "e": eid},
  )

  res = await client.get(URL.format(run_id))
  assert res.status_code == 200, res.text
  assert res.headers["content-type"] == "application/xml; charset=utf-8"
  assert res.headers["content-disposition"] == "attachment; filename=\"AGI_556123-4567_202609.xml\"; filename*=UTF-8''AGI_556123-4567_202609.xml"
  xml = res.text
  assert "<gem:Period>202609</gem:Period>" in xml
  assert "<gem:AgRegistreradId>165561234567</gem:AgRegistreradId>" in xml
  assert '<gem:BetalningsmottagarId faltkod="215">190203040000</gem:BetalningsmottagarId>' in xml
  assert '<gem:Specifikationsnummer faltkod="570">7</gem:Specifikationsnummer>' in xml
  # Whole kronor, öre dropped: 30 000,99 -> 30000, 7 000,75 -> 7000; FK487 is trunc(30 000 x 0,3142) = 9426.
  assert '<gem:KontantErsattningUlagAG faltkod="011">30000</gem:KontantErsattningUlagAG>' in xml
  assert '<gem:AvdrPrelSkatt faltkod="001">7000</gem:AvdrPrelSkatt>' in xml
  assert '<gem:SummaSkatteavdr faltkod="497">7000</gem:SummaSkatteavdr>' in xml
  assert '<gem:SummaArbAvgSlf faltkod="487">9426</gem:SummaArbAvgSlf>' in xml
  assert '<gem:KostformanUlagAG faltkod="015">1200</gem:KostformanUlagAG>' in xml
  assert '<gem:FranvaroDatum faltkod="821">2026-08-12</gem:FranvaroDatum>' in xml
  assert '<gem:FranvaroTimmarTFP faltkod="825">4.5</gem:FranvaroTimmarTFP>' in xml

  stored = dict((await session.execute(text("SELECT * FROM agi_declarations WHERE company_id = :c"), {"c": company})).mappings().one())
  assert (stored["period_year"], stored["period_month"], stored["is_correction"], stored["employee_count"]) == (2026, 9, False, 1)
  assert (stored["total_tax"], stored["total_avgifter"], stored["total_avgifter_basis"]) == (Decimal("7000"), Decimal("9426"), Decimal("30000"))
  assert stored["xml_content"] == xml
  assert stored["individuppgifter"] == [
    {"personnummer": "190203040000", "specificationNumber": 7, "grossSalary": 30000.99, "taxWithheld": 7000.75, "avgifterBasis": 30000.99, "removed": False}
  ]
  assert (await row(session, "salary_runs", run_id))["agi_generated_at"] is not None
  generated = [e for e in emitted if e["type"] == "agi.generated"]
  assert len(generated) == 1
  assert (generated[0]["payload"]["agiId"], generated[0]["payload"]["periodMonth"]) == (str(stored["id"]), 9)


async def test_a_second_generation_is_a_correction_of_the_same_row(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  await employer(session, user, company)
  run_id, _ = await calculated_run(session, user, company)
  assert (await client.get(URL.format(run_id))).status_code == 200
  assert (await client.get(URL.format(run_id))).status_code == 200
  assert await count(session, "SELECT count(*) FROM agi_declarations WHERE company_id = :c", c=company) == 1
  assert (await session.execute(text("SELECT is_correction FROM agi_declarations WHERE company_id = :c"), {"c": company})).scalar_one() is True


async def test_refuses_a_second_run_paid_out_in_the_same_month(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  await employer(session, user, company)
  first, _ = await calculated_run(session, user, company)
  assert (await client.get(URL.format(first))).status_code == 200
  second = await insert_run(session, company, user.id, period_month=10, payment_date="2026-09-30", status="approved")
  res = await client.get(URL.format(second))
  assert res.status_code == 409
  body = res.json()["error"]
  assert body["code"] == "AGI_PERIOD_CONFLICT"
  assert body["details"] == {"period": "2026-09", "other_salary_run_id": str(first), "other_run_period": "2026-09"}


async def test_an_empty_roster_files_a_nolldeklaration(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  await employer(session, user, company)
  run_id = await insert_run(session, company, user.id, period_month=9, payment_date="2026-09-25", status="approved")
  res = await client.get(URL.format(run_id))
  assert res.status_code == 200
  assert "<gem:IU>" not in res.text
  assert "<gem:HU>" in res.text


async def test_f_skatt_pay_is_filed_on_fk131_without_avgifter(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  await employer(session, user, company)
  run_id = await insert_run(session, company, user.id, period_month=9, payment_date="2026-09-25", status="approved")
  eid = await insert_employee(session, company, user.id, specification_number=3, f_skatt_status="f_skatt")
  # An avgifter override set during review must not resurrect social charges on F-skatt pay.
  await insert_run_employee(session, company, run_id, eid, **{**CALC, "tax_withheld": 0, "avgifter_amount_override": 5000, "override_reason": "FoU"})
  xml = (await client.get(URL.format(run_id))).text
  assert '<gem:KontantErsattningEjUlagSA faltkod="131">30000</gem:KontantErsattningEjUlagSA>' in xml
  assert "faltkod=\"011\"" not in xml
  assert "faltkod=\"487\"" not in xml


async def test_refuses_a_row_without_a_specification_number(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  await employer(session, user, company)
  run_id, eid = await calculated_run(session, user, company)
  await session.execute(text("UPDATE employees SET specification_number = NULL WHERE id = :e"), {"e": eid})
  res = await client.get(URL.format(run_id))
  # The TS throws AGIIncompleteDataError from its row validation outside the generator's try: the route's 500.
  assert res.status_code == 500
