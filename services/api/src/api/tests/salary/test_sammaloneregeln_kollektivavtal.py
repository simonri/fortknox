"""Port of src/lib/salary/__tests__/sammaloneregeln-kollektivavtal.test.ts (10 cases) on real rows: update_employee and a
changed employment degree on sammalöneregeln (#31). Semesterlagen 16 § andra stycket 3-4 moves the employee to
procentregeln, so the one update every door runs refuses the change unless the same request switches the rule or
confirms a central kollektivavtal (2 a §). The confirmation is recorded in audit_log; the key is never written to the
employees row.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.models.user import User
from api.salary.employee_commands import update_employee
from api.salary.employee_update_rules import EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED, SAMMALONEREGELN_DEGREE_CHANGED
from api.salary.sammaloneregeln_kollektivavtal_record import (
  SAMMALONEREGELN_DEGREE_CHANGE_GUARD,
  record_sammaloneregeln_kollektivavtal,
  record_variable_vacation_pay_kollektivavtal,
)
from api.tests.salary.conftest import insert_employee, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONFIRMED = {"sammaloneregeln_kollektivavtal_confirmed": True}
DEGREE_REFUSAL = (False, EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED)


class Employee:
  """Anna, 100 % on sammalöneregeln, updated through the command as `user`."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, employee_id: UUID, before: dict[str, Any]) -> None:
    self.session, self.company, self.user, self.id, self.before = session, company, user, employee_id, before

  async def update(self, patch: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    return await update_employee(self.session, company_id=self.company, employee_id=str(self.id), patch=patch, user_id=self.user.id, dry_run=dry_run)

  async def written(self) -> dict[str, Any]:
    """The columns the update moved (updated_at apart)."""
    after = await row(self.session, "employees", self.id)
    return {k: v for k, v in after.items() if v != self.before[k] and k != "updated_at"}

  async def records(self) -> list[dict[str, Any]]:
    return [dict(r) for r in (await self.session.execute(text("SELECT * FROM audit_log WHERE action = 'GUARD_BYPASSED'"))).mappings()]

  async def refuse_records(self) -> None:
    """Only the record: the employees audit trigger writes its own audit_log row in the same update."""
    await self.session.execute(
      text("CREATE FUNCTION pg_temp.refuse_bypass() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom' USING ERRCODE = '42501'; END $$")
    )
    await self.session.execute(
      text("CREATE TRIGGER refuse_bypass BEFORE INSERT ON audit_log FOR EACH ROW WHEN (NEW.action = 'GUARD_BYPASSED') EXECUTE FUNCTION pg_temp.refuse_bypass()")
    )

  async def record(self, **values: Any) -> None:
    await record_sammaloneregeln_kollektivavtal(
      self.session, company_id=self.company, employee_id=str(self.id), employment_degree_from=100, employment_degree_to=50, **values
    )


@pytest_asyncio.fixture
async def anna(session: AsyncSession, user: User, company: UUID) -> Employee:
  employee_id = await insert_employee(
    session,
    company,
    user.id,
    employment_type="employee",
    salary_type="monthly",
    monthly_salary=35000,
    employment_degree=100,
    hours_per_week=40,
    workdays_per_week=5,
    vacation_rule="sammaloneregeln",
    tax_table_number=33,
    f_skatt_status="a_skatt",
  )
  return Employee(session, company, user, employee_id, await row(session, "employees", employee_id))


class TestUpdateEmployeeDegreeOnSammaloneregeln:
  async def test_refuses_the_change_with_its_own_code_and_writes_nothing(self, anna: Employee) -> None:
    result = await anna.update({"employment_degree": 80})
    assert (result["ok"], result["code"]) == DEGREE_REFUSAL
    assert (result["details"]["field"], result["details"]["message"]) == ("vacation_rule", SAMMALONEREGELN_DEGREE_CHANGED)
    assert await anna.written() == {}
    assert await anna.records() == []

  async def test_refuses_it_on_a_dry_run_too_so_mcp_staging_and_v1_dry_run_fail_early(self, anna: Employee) -> None:
    result = await anna.update({"employment_degree": 80}, dry_run=True)
    assert (result["ok"], result["code"]) == DEGREE_REFUSAL

  async def test_writes_the_change_with_procentregeln_in_the_same_update_and_records_nothing(self, anna: Employee) -> None:
    result = await anna.update({"employment_degree": 80, "vacation_rule": "procentregeln"})
    assert result["ok"] is True
    assert await anna.written() == {"employment_degree": 80, "vacation_rule": "procentregeln"}
    assert await anna.records() == []

  async def test_writes_the_change_on_a_kollektivavtal_confirmation_never_the_key_itself_and_records_who_confirmed(self, anna: Employee) -> None:
    result = await run_with_actor(CommitActor(type="api_key", label="Lönesystem"), lambda: anna.update({"employment_degree": 80, **CONFIRMED}))

    assert result["ok"] is True
    assert result["data"]["changes"] == {"employment_degree": 80}
    assert await anna.written() == {"employment_degree": 80}
    [recorded] = await anna.records()
    assert {k: recorded[k] for k in ("user_id", "company_id", "table_name", "record_id", "actor_type", "actor_label")} == {
      "user_id": anna.user.id,
      "company_id": anna.company,
      "table_name": "employees",
      "record_id": anna.id,
      "actor_type": "api_key",
      "actor_label": "Lönesystem",
    }
    assert recorded["old_state"] == {"employment_degree": 100, "vacation_rule": "sammaloneregeln"}
    assert (
      recorded["new_state"].items()
      >= {
        "guard": SAMMALONEREGELN_DEGREE_CHANGE_GUARD,
        "reason": "kollektivavtal",
        "employee_id": str(anna.id),
        "employment_degree_from": 100,
        "employment_degree_to": 80,
      }.items()
    )
    # Ids and degrees only: no personnummer, name or salary in the record.
    written = json.dumps(recorded, default=str, ensure_ascii=False)
    for private in ("Anna", "35000", anna.before["personnummer"]):
      assert private not in written

  async def test_records_nothing_on_a_dry_run_with_the_confirmation(self, anna: Employee) -> None:
    assert (await anna.update({"employment_degree": 80, **CONFIRMED}, dry_run=True))["ok"] is True
    assert await anna.records() == []
    assert await anna.written() == {}

  async def test_ignores_a_confirmation_that_nothing_needed_no_degree_change_no_record_no_column(self, anna: Employee) -> None:
    assert (await anna.update({"phone": "0700000000", **CONFIRMED}))["ok"] is True
    assert await anna.written() == {"phone": "0700000000"}
    assert await anna.records() == []

  async def test_keeps_the_saved_update_when_the_record_cannot_be_written(self, anna: Employee) -> None:
    await anna.refuse_records()
    assert (await anna.update({"employment_degree": 60, **CONFIRMED}))["ok"] is True
    assert await anna.written() == {"employment_degree": 60}
    assert await anna.records() == []

  async def test_lets_a_schedule_change_through_untouched_workdays_and_hours_are_not_the_sysselsattningsgrad(self, anna: Employee) -> None:
    assert (await anna.update({"workdays_per_week": 4, "hours_per_week": 32}))["ok"] is True
    assert await anna.written() == {"workdays_per_week": 4, "hours_per_week": 32}
    assert await anna.records() == []


class TestRecordSammaloneregelnKollektivavtal:
  async def test_attributes_the_record_to_a_signed_in_user_when_no_credential_scope_is_open(self, anna: Employee) -> None:
    await anna.record(user_id=anna.user.id)
    [recorded] = await anna.records()
    assert (recorded["actor_type"], recorded["actor_label"], recorded["user_id"]) == ("user", None, anna.user.id)

  async def test_never_raises_when_the_session_does(self, anna: Employee, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_savepoint() -> Any:
      raise RuntimeError("no connection")

    monkeypatch.setattr(anna.session, "begin_nested", no_savepoint)
    await anna.record(user_id=None)

  async def test_the_variable_vacation_pay_record_answers_false_when_it_cannot_be_written(self, anna: Employee) -> None:
    """Not in the TS test: the row that rests on the record is not written then."""
    ids = {"employee_id": str(anna.id), "salary_run_id": str(uuid4()), "salary_line_item_id": str(uuid4())}
    assert await record_variable_vacation_pay_kollektivavtal(anna.session, company_id=anna.company, **ids) is True
    await anna.refuse_records()
    assert await record_variable_vacation_pay_kollektivavtal(anna.session, company_id=anna.company, **ids) is False
    assert len(await anna.records()) == 1
