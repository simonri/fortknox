"""Port of src/app/api/salary/employees/[id]/__tests__/sammaloneregeln.test.ts (7 cases): PATCH /salary/employees/{id}
and a changed sysselsättningsgrad on a sammalöneregeln employee (#31, semesterlagen 16 § andra stycket 3-4): the
dashboard door answers the command's own code with the Swedish sentence, writes the switch to procentregeln, and
attributes a kollektivavtal confirmation (2 a §) to the signed-in user in audit_log.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.salary.employee_update_rules import SAMMALONEREGELN_DEGREE_CHANGED
from api.tests.salary.conftest import anonymous
from api.tests.salary.test_employee_route import UNKNOWN, employee, patch_employee
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def sammalone_employee(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await employee(session, company, user, employment_degree=100, hours_per_week=40, workdays_per_week=5, vacation_rule="sammaloneregeln")


async def bypasses(session: AsyncSession) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM audit_log WHERE action = 'GUARD_BYPASSED'"))).mappings()]


async def test_401_when_unauthenticated(app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
  eid = await sammalone_employee(session, company, user)
  assert (await anonymous(app, "PATCH", f"/salary/employees/{eid}", json={"employment_degree": 80})).status_code == 401
  assert (await session.execute(text("SELECT employment_degree FROM employees WHERE id = :e"), {"e": eid})).scalar_one() == 100


async def test_400_with_the_code_and_the_sentence_when_the_degree_changes_and_the_rule_stays(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
) -> None:
  eid = await sammalone_employee(session, company, user)
  res, moved = await patch_employee(client, session, eid, {"employment_degree": 80, "vacation_rule": "sammaloneregeln"})
  assert (res.status_code, moved) == (400, None)
  assert res.json() == {"error": f"{SAMMALONEREGELN_DEGREE_CHANGED}.", "code": "EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED"}
  assert await bypasses(session) == []


async def test_200_and_writes_the_degree_with_procentregeln_in_the_same_save(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
) -> None:
  eid = await sammalone_employee(session, company, user)
  res, moved = await patch_employee(client, session, eid, {"employment_degree": 80, "vacation_rule": "procentregeln"})
  assert (res.status_code, moved) == (200, {"employment_degree": 80, "vacation_rule": "procentregeln"})
  assert await bypasses(session) == []


async def test_200_on_a_kollektivavtal_confirmation_recorded_under_the_signed_in_user(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
) -> None:
  eid = await sammalone_employee(session, company, user)
  res, moved = await patch_employee(
    client, session, eid, {"employment_degree": 80, "vacation_rule": "sammaloneregeln", "sammaloneregeln_kollektivavtal_confirmed": True}
  )
  assert (res.status_code, moved) == (200, {"employment_degree": 80})
  (record,) = await bypasses(session)
  assert (record["user_id"], record["company_id"], record["table_name"], record["record_id"]) == (user.id, company, "employees", eid)
  assert record["actor_type"] == "user"
  assert (record["new_state"]["employment_degree_from"], record["new_state"]["employment_degree_to"]) == (100, 80)


async def test_200_for_the_unchanged_degree_the_form_always_sends(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  eid = await sammalone_employee(session, company, user)
  res, moved = await patch_employee(client, session, eid, {"employment_degree": 100, "phone": "0700000000"})
  assert (res.status_code, moved) == (200, {"phone": "0700000000"})


async def test_400_for_a_confirmation_that_is_not_a_boolean(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  eid = await sammalone_employee(session, company, user)
  res, moved = await patch_employee(client, session, eid, {"employment_degree": 80, "sammaloneregeln_kollektivavtal_confirmed": "yes"})
  assert (res.status_code, moved) == (400, None)


async def test_404_when_no_employee_row_matches(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.patch(f"/salary/employees/{UNKNOWN}", json={"employment_degree": 80})).status_code == 404
