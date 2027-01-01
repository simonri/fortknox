"""Port of src/lib/operations/__tests__/salary-employee-setup.test.ts: the employee payroll setup operations, each input schema, the dry run
as the staging preview that writes nothing, the service's answer in the declared output, and its failure codes passing through.

Accounted mocked the services; here they run on real rows, so what a mock was told is asserted on what the database holds afterwards.
What each operation says of itself is pinned to Accounted in tests/parity/agent/test_parity_agent_api09_part2.py."""

import json
import re
from collections.abc import Iterator
from datetime import date, time, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.accounts.ops import sqlstate
from api.common.zod import ZodModel, parse, safe_parse, zod_output
from api.models.user import User
from api.operations.errors import OperationError, throw_outcome_failure
from api.operations.salary_employee_setup import (
  EMPLOYEE_SETUP_OPERATIONS,
  EMPLOYEES_BENEFITS_CREATE,
  EMPLOYEES_BENEFITS_DELETE,
  EMPLOYEES_BENEFITS_LIST,
  EMPLOYEES_BENEFITS_UPDATE,
  EMPLOYEES_DELETE,
  EMPLOYEES_RECURRING_LINES_CREATE,
  EMPLOYEES_RECURRING_LINES_DELETE,
  EMPLOYEES_RECURRING_LINES_LIST,
  EMPLOYEES_RECURRING_LINES_UPDATE,
  EMPLOYEES_WORKED_DAYS_DELETE,
  EMPLOYEES_WORKED_DAYS_LIST,
  EMPLOYEES_WORKED_DAYS_UPSERT,
)
from api.operations.types import Operation, OperationOutcome
from api.salary.jamkning_rules import JAMKNING_END_REQUIRED
from api.tests.operations.door import Door
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, refuse, row
from api.tests.salary.test_employee_route import legacy_employee
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

EMPLOYEE_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
BENEFIT_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
LINE_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"

DAYS: list[dict[str, Any]] = [
  {"work_date": "2026-03-03", "hours": 4, "notes": "Halvdag"},
  {"work_date": "2026-03-02", "hours": 8, "start_time": "22:00", "end_time": "06:00"},
]
RANGE = {"from": "2026-03-02", "to": "2026-03-03"}
BENEFIT: dict[str, Any] = {"benefit_type": "car", "description": "Bilförmån Volvo XC40", "monthly_value": 4275, "valid_from": "2026-01-01"}
LINE: dict[str, Any] = {
  "item_type": "net_deduction_union",
  "description": "Fackavgift",
  "amount": -350,
  "account_number": "2790",
  "valid_from": "2026-01-01",
}
# (operation, kind, tool, pending type, a valid input but for the employee's id)
EXPECTED: list[tuple[Operation, str, str, str | None, dict[str, Any]]] = [
  (EMPLOYEES_WORKED_DAYS_LIST, "employees.worked-days.list", "gnubok_list_worked_days", None, RANGE),
  (EMPLOYEES_WORKED_DAYS_UPSERT, "employees.worked-days.upsert", "gnubok_set_worked_days", "set_worked_days", {"days": DAYS}),
  (EMPLOYEES_WORKED_DAYS_DELETE, "employees.worked-days.delete", "gnubok_delete_worked_days", "delete_worked_days", RANGE),
  (EMPLOYEES_BENEFITS_LIST, "employees.benefits.list", "gnubok_list_employee_benefits", None, {}),
  (EMPLOYEES_BENEFITS_CREATE, "employees.benefits.create", "gnubok_add_employee_benefit", "add_employee_benefit", BENEFIT),
  (
    EMPLOYEES_BENEFITS_UPDATE,
    "employees.benefits.update",
    "gnubok_update_employee_benefit",
    "update_employee_benefit",
    {"employee_benefit_id": BENEFIT_ID, "valid_to": None},
  ),
  (EMPLOYEES_BENEFITS_DELETE, "employees.benefits.delete", "gnubok_delete_employee_benefit", "delete_employee_benefit", {"employee_benefit_id": BENEFIT_ID}),
  (EMPLOYEES_RECURRING_LINES_LIST, "employees.recurring-lines.list", "gnubok_list_employee_recurring_lines", None, {}),
  (EMPLOYEES_RECURRING_LINES_CREATE, "employees.recurring-lines.create", "gnubok_add_employee_recurring_line", "add_employee_recurring_line", LINE),
  (
    EMPLOYEES_RECURRING_LINES_UPDATE,
    "employees.recurring-lines.update",
    "gnubok_update_employee_recurring_line",
    "update_employee_recurring_line",
    {"employee_recurring_line_id": LINE_ID, "amount": -700},
  ),
  (
    EMPLOYEES_RECURRING_LINES_DELETE,
    "employees.recurring-lines.delete",
    "gnubok_delete_employee_recurring_line",
    "delete_employee_recurring_line",
    {"employee_recurring_line_id": LINE_ID},
  ),
  (EMPLOYEES_DELETE, "employees.delete", "gnubok_delete_employee", "delete_employee", {}),
]
each_operation = pytest.mark.parametrize(("operation", "id_", "tool", "pending_type", "given"), EXPECTED, ids=[expected[1] for expected in EXPECTED])


def accepts(operation: Operation, body: dict[str, Any]) -> bool:
  return safe_parse(operation.input, body).error is None


def title(operation: Operation, body: dict[str, Any]) -> str:
  assert operation.mcp is not None
  assert operation.mcp.stage is not None
  return operation.mcp.stage.title(zod_output(parse(operation.input, body)))


def _schemas(schema: Any) -> Iterator[dict[str, Any]]:
  if isinstance(schema, dict):
    yield schema
    for value in schema.values():
      yield from _schemas(value)
  elif isinstance(schema, list):
    for value in schema:
      yield from _schemas(value)


class TestTheContract:
  @each_operation
  def test_id_kind_scope_risk_and_a_search_only_tool(self, operation: Operation, id_: str, tool: str, pending_type: str | None, given: dict[str, Any]) -> None:
    writes = pending_type is not None
    assert (operation.id, operation.kind) == (id_, "write" if writes else "read")
    assert (operation.scope, operation.risk) == (("payroll:write", "medium") if writes else ("payroll:read", "low"))
    assert operation.http is None, "the v1 door is the hand-written route"
    assert operation.mcp is not None
    assert (operation.mcp.name, operation.mcp.visibility) == (tool, "search")
    assert issubclass(operation.input, ZodModel)

  @each_operation
  def test_the_description_is_within_budget_and_only_a_write_stages(
    self, operation: Operation, id_: str, tool: str, pending_type: str | None, given: dict[str, Any]
  ) -> None:
    assert operation.mcp is not None
    description = operation.mcp.description or operation.docs.summary
    assert len(description) <= 280
    assert not re.search(r"Args:|Returns:|Examples:", description)
    assert (operation.mcp.stage.pending_type if operation.mcp.stage else None) == pending_type
    if pending_type is not None:
      assert re.search(r"\bstage\b", description, re.I)

  @each_operation
  def test_lowercase_swedish_keywords(self, operation: Operation, id_: str, tool: str, pending_type: str | None, given: dict[str, Any]) -> None:
    assert operation.mcp is not None
    assert operation.mcp.keywords
    assert [keyword.lower() for keyword in operation.mcp.keywords] == list(operation.mcp.keywords)

  @each_operation
  def test_the_schemas_render_as_json_schema_and_the_output_has_qualified_ids_only(
    self, operation: Operation, id_: str, tool: str, pending_type: str | None, given: dict[str, Any]
  ) -> None:
    assert "employee_id" in operation.input.model_json_schema()["properties"]
    answers = list(_schemas(operation.output.model_json_schema()))
    assert any("employee_id" in schema.get("properties", {}) for schema in answers)
    assert not any("id" in schema.get("properties", {}) for schema in answers)

  @each_operation
  def test_staged_params_survive_the_round_trip_to_the_commit_under_a_swedish_title(
    self, operation: Operation, id_: str, tool: str, pending_type: str | None, given: dict[str, Any]
  ) -> None:
    parsed = parse(operation.input, {"employee_id": EMPLOYEE_ID, **given})
    # pending_operations.params is JSON; the commit parses it again.
    restaged = parse(operation.input, json.loads(json.dumps(zod_output(parsed), default=float)))
    assert zod_output(restaged) == zod_output(parsed)
    if pending_type is not None:
      assert not re.search(r"^$|undefined|None|null|object", title(operation, {"employee_id": EMPLOYEE_ID, **given}))

  def test_never_an_em_or_en_dash_in_what_an_agent_or_approver_reads(self) -> None:
    for operation in EMPLOYEE_SETUP_OPERATIONS:
      assert operation.mcp is not None
      assert not re.search("[\u2013\u2014]", repr((operation.docs, operation.mcp))), operation.id


class Payroll(Door):
  """The company's only employee, and the rows the cases read back."""

  def __init__(self, session: AsyncSession, company_id: UUID, user: User, employee: UUID) -> None:
    super().__init__(session, company_id, user.id)
    self.employee = employee
    self.of_employee = {"employee_id": str(employee)}

  async def run(self, operation: Operation, body: dict[str, Any] | None = None, *, dry_run: bool = False) -> OperationOutcome:
    return await self.call(operation, {**self.of_employee, **(body or {})}, dry_run=dry_run)

  async def preview(self, operation: Operation, body: dict[str, Any] | None = None) -> dict[str, Any]:
    outcome = await self.run(operation, body, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True), outcome
    return outcome.preview

  async def data(self, operation: Operation, body: dict[str, Any] | None = None) -> dict[str, Any]:
    outcome = await self.run(operation, body)
    assert (outcome.ok, outcome.dry_run) == (True, False), outcome
    return outcome.data

  async def unknown_employee(self, operation: Operation, body: dict[str, Any]) -> str | None:
    outcome = await self.call(operation, {**body, "employee_id": str(uuid4())})
    assert not outcome.ok
    return outcome.code

  async def rows(self, table: str) -> int:
    return await count(self.session, f"SELECT count(*) FROM {table} WHERE company_id = :c", c=self.company_id)

  async def worked_day(self, **values: Any) -> UUID:
    day = {"work_date": date(2026, 3, 2), "hours": 8.5, "start_time": time(22), "end_time": time(6)}
    return await insert_row(self.session, "salary_worked_days", {"company_id": self.company_id, "employee_id": self.employee, **day, **values})

  async def benefit(self, **values: Any) -> dict[str, str]:
    stored = {**BENEFIT, "valid_from": date(2026, 1, 1), "metadata": "{}", **values}
    id_ = await insert_row(self.session, "employee_benefits", {"company_id": self.company_id, "user_id": self.user_id, "employee_id": self.employee, **stored})
    return {"employee_benefit_id": str(id_)}

  async def line(self, **values: Any) -> dict[str, str]:
    stored = {"item_type": "gross_deduction_other", "description": "Förmånscykel bruttolöneavdrag", "amount": -670.17, "valid_from": date(2026, 1, 1), **values}
    id_ = await insert_row(
      self.session, "employee_recurring_lines", {"company_id": self.company_id, "user_id": self.user_id, "employee_id": self.employee, **stored}
    )
    return {"employee_recurring_line_id": str(id_)}

  async def run_read_march(self) -> UUID:
    """A salary run in review whose window holds March: its days are locked."""
    window = {"deviation_period_start": date(2026, 3, 1), "deviation_period_end": date(2026, 3, 31)}
    run = await insert_run(self.session, self.company_id, self.user_id, period_month=3, status="review", **window)
    await insert_run_employee(self.session, self.company_id, run, self.employee)
    return run

  async def payslip_line_from(self, **source: str) -> None:
    run = await insert_run(self.session, self.company_id, self.user_id)
    await insert_line_item(self.session, self.company_id, await insert_run_employee(self.session, self.company_id, run, self.employee), **source)


@pytest_asyncio.fixture
async def payroll(session: AsyncSession, user: User) -> Payroll:
  company = await make_company(session, user)
  return Payroll(session, company, user, await insert_employee(session, company, user.id))


def without_stamps(resource: dict[str, Any]) -> dict[str, Any]:
  assert resource["created_at"]
  assert resource["updated_at"]
  return {key: value for key, value in resource.items() if key not in ("created_at", "updated_at")}


class TestListWorkedDays:
  def test_accepts_a_range_of_up_to_92_days_and_refuses_anything_else(self) -> None:
    def ok(**body: Any) -> bool:
      return accepts(EMPLOYEES_WORKED_DAYS_LIST, {"employee_id": EMPLOYEE_ID, **body})

    assert ok(**{"from": "2026-01-01", "to": "2026-04-02"})  # 92 days
    assert not ok(**{"from": "2026-01-01", "to": "2026-04-03"})  # 93 days
    assert not ok(**{"from": "2026-03-31", "to": "2026-03-01"})
    assert not ok(**{"from": "2026-3-1", "to": "2026-03-31"})
    assert not ok(**{"employee_id": "not-a-uuid", "from": "2026-03-01", "to": "2026-03-31"})
    assert not accepts(EMPLOYEES_WORKED_DAYS_LIST, {"from": "2026-03-01", "to": "2026-03-31"})

  @pytest.mark.asyncio
  async def test_lists_the_rows_as_the_v1_resource_hours_as_a_number(self, payroll: Payroll) -> None:
    day = await payroll.worked_day()
    await payroll.worked_day(work_date=date(2026, 4, 1))
    data = await payroll.data(EMPLOYEES_WORKED_DAYS_LIST, {"from": "2026-03-01", "to": "2026-03-31"})
    (listed,) = data.pop("worked_days")
    assert data == {**payroll.of_employee, "from": "2026-03-01", "to": "2026-03-31"}
    assert without_stamps(listed) == {
      "salary_worked_day_id": str(day),
      "work_date": "2026-03-02",
      "hours": 8.5,
      "start_time": "22:00:00",
      "end_time": "06:00:00",
      "notes": None,
      "carried_to_run_id": None,
    }

  @pytest.mark.asyncio
  async def test_passes_employee_not_found_through(self, payroll: Payroll) -> None:
    assert await payroll.unknown_employee(EMPLOYEES_WORKED_DAYS_LIST, RANGE) == "EMPLOYEE_NOT_FOUND"


class TestSetWorkedDays:
  def test_validates_the_days_as_the_v1_put_does(self) -> None:
    def ok(*days: dict[str, Any]) -> bool:
      return accepts(EMPLOYEES_WORKED_DAYS_UPSERT, {"employee_id": EMPLOYEE_ID, "days": list(days)})

    day = {"work_date": "2026-03-02", "hours": 8}
    assert ok(*DAYS)
    assert ok(day)
    assert not ok()
    assert not ok({**day, "hours": 0})
    assert not ok({**day, "hours": 24.5})
    assert not ok({**day, "start_time": "22:00"})  # both or neither
    assert not ok({**day, "start_time": "10pm", "end_time": "06:00"})
    assert not ok({"work_date": "2026-03-02"})  # hours required
    assert not ok(*({"work_date": (date(2026, 1, 1) + timedelta(days=i)).isoformat(), "hours": 8} for i in range(93)))

  @pytest.mark.asyncio
  async def test_a_dry_run_previews_the_days_as_they_would_be_stored(self, payroll: Payroll) -> None:
    preview = await payroll.preview(EMPLOYEES_WORKED_DAYS_UPSERT, {"days": DAYS})
    assert preview.pop("note") == "A date already registered is overwritten; an omitted start_time, end_time or notes clears the stored value."
    assert preview == {
      **payroll.of_employee,
      "count": 2,
      **RANGE,
      "days": [
        {"work_date": "2026-03-03", "hours": 4, "start_time": None, "end_time": None, "notes": "Halvdag", "carried_to_run_id": None},
        {"work_date": "2026-03-02", "hours": 8, "start_time": "22:00", "end_time": "06:00", "notes": None, "carried_to_run_id": None},
      ],
    }
    assert await payroll.rows("salary_worked_days") == 0

  @pytest.mark.asyncio
  async def test_the_commit_answers_the_stored_rows_an_omitted_field_cleared(self, payroll: Payroll) -> None:
    day = await payroll.worked_day(notes="Gammal")
    data = await payroll.data(EMPLOYEES_WORKED_DAYS_UPSERT, {"days": [{"work_date": "2026-03-02", "hours": 7.5}]})
    (stored,) = data["worked_days"]
    assert (data["employee_id"], data["count"]) == (str(payroll.employee), 1)
    assert (stored["salary_worked_day_id"], stored["hours"]) == (str(day), 7.5)
    assert (stored["start_time"], stored["end_time"], stored["notes"]) == (None, None, None)

  @pytest.mark.asyncio
  async def test_maps_the_24h_cap_to_the_registered_absence_hours_conflict_as_v1_does(self, payroll: Payroll) -> None:
    absence = {"absence_type": "sick", "absence_date": date(2026, 3, 2), "hours": 20}
    await insert_row(payroll.session, "salary_absence_days", {"company_id": payroll.company_id, "employee_id": payroll.employee, **absence})
    outcome = await payroll.run(EMPLOYEES_WORKED_DAYS_UPSERT, {"days": DAYS})
    assert (outcome.ok, outcome.code) == (False, "ABSENCE_HOURS_CONFLICT")
    assert outcome.message_sv == "Arbetade timmar och frånvaro får tillsammans vara högst 24 timmar per dag."

  @pytest.mark.asyncio
  async def test_passes_the_register_lock_through_and_names_the_run_in_the_message(self, payroll: Payroll) -> None:
    run = await payroll.run_read_march()
    outcome = await payroll.run(EMPLOYEES_WORKED_DAYS_UPSERT, {"days": DAYS}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    assert (outcome.details["salary_run_id"], outcome.details["locked_dates"]) == (str(run), ["2026-03-02", "2026-03-03"])
    assert outcome.message_sv is not None
    assert str(run) in outcome.message_sv
    assert "2026-03-02 till 2026-03-03" in outcome.message_sv

  @pytest.mark.asyncio
  async def test_surfaces_the_field_message_of_a_validation_failure_never_raw_database_text(self, payroll: Payroll) -> None:
    twice = await payroll.run(EMPLOYEES_WORKED_DAYS_UPSERT, {"days": [DAYS[0], DAYS[0]]}, dry_run=True)
    assert (twice.code, twice.message_sv) == ("VALIDATION_ERROR", "days: Each work_date may appear at most once per request.")
    await refuse(payroll.session, "salary_worked_days", "BEFORE INSERT", message="violates check constraint", errcode="23514")
    refused = await payroll.run(EMPLOYEES_WORKED_DAYS_UPSERT, {"days": DAYS})
    assert (refused.code, refused.message_sv) == ("VALIDATION_ERROR", None)

  def test_titles_the_approval_with_the_day_count_and_the_dates(self) -> None:
    body: dict[str, Any] = {"employee_id": EMPLOYEE_ID, "days": DAYS}
    assert title(EMPLOYEES_WORKED_DAYS_UPSERT, body) == "Registrera arbetade timmar (2 dagar, 2026-03-02 till 2026-03-03)"
    assert title(EMPLOYEES_WORKED_DAYS_UPSERT, {**body, "days": DAYS[1:]}) == "Registrera arbetade timmar (1 dag, 2026-03-02)"


class TestDeleteWorkedDays:
  def test_takes_an_ordered_range_with_no_92_day_cap(self) -> None:
    def ok(**body: Any) -> bool:
      return accepts(EMPLOYEES_WORKED_DAYS_DELETE, {"employee_id": EMPLOYEE_ID, **body})

    assert ok(**RANGE)
    assert ok(**{"from": "2026-01-01", "to": "2026-12-31"})
    assert not ok(**{"from": "2026-03-03", "to": "2026-03-02"})
    assert not ok(**{"from": "2026-03-02"})

  @pytest.mark.asyncio
  async def test_a_dry_run_counts_what_would_be_deleted(self, payroll: Payroll) -> None:
    for day in (2, 3, 4):
      await payroll.worked_day(work_date=date(2026, 3, day))
    assert await payroll.preview(EMPLOYEES_WORKED_DAYS_DELETE, RANGE) == {**payroll.of_employee, **RANGE, "would_delete_count": 2}
    assert await payroll.rows("salary_worked_days") == 3

  @pytest.mark.asyncio
  async def test_the_commit_answers_deleted_count(self, payroll: Payroll) -> None:
    await payroll.worked_day()
    assert await payroll.data(EMPLOYEES_WORKED_DAYS_DELETE, RANGE) == {**payroll.of_employee, **RANGE, "deleted_count": 1}
    assert await payroll.data(EMPLOYEES_WORKED_DAYS_DELETE, RANGE) == {**payroll.of_employee, **RANGE, "deleted_count": 0}

  @pytest.mark.asyncio
  async def test_passes_the_register_lock_and_employee_not_found_through(self, payroll: Payroll) -> None:
    await payroll.worked_day()
    await payroll.run_read_march()
    locked = await payroll.run(EMPLOYEES_WORKED_DAYS_DELETE, RANGE, dry_run=True)
    assert (locked.ok, locked.code) == (False, "SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    assert await payroll.unknown_employee(EMPLOYEES_WORKED_DAYS_DELETE, RANGE) == "EMPLOYEE_NOT_FOUND"

  def test_titles_the_approval_with_the_range(self) -> None:
    assert title(EMPLOYEES_WORKED_DAYS_DELETE, {"employee_id": EMPLOYEE_ID, **RANGE}) == "Ta bort arbetade timmar 2026-03-02 till 2026-03-03"


BENEFIT_RESOURCE = {**BENEFIT, "annual_market_value": None, "valid_to": None, "is_active": True, "metadata": {}}


class TestListBenefits:
  def test_takes_an_optional_active_filter_as_a_boolean(self) -> None:
    assert accepts(EMPLOYEES_BENEFITS_LIST, {"employee_id": EMPLOYEE_ID})
    assert accepts(EMPLOYEES_BENEFITS_LIST, {"employee_id": EMPLOYEE_ID, "active": False})
    assert not accepts(EMPLOYEES_BENEFITS_LIST, {"employee_id": EMPLOYEE_ID, "active": "true"})

  @pytest.mark.asyncio
  async def test_lists_the_rows_as_the_v1_resource(self, payroll: Payroll) -> None:
    active, ended = await payroll.benefit(), await payroll.benefit(is_active=False)
    (listed,) = (await payroll.data(EMPLOYEES_BENEFITS_LIST, {"active": True}))["benefits"]
    assert without_stamps(listed) == {**active, **BENEFIT_RESOURCE}
    (listed,) = (await payroll.data(EMPLOYEES_BENEFITS_LIST, {"active": False}))["benefits"]
    assert listed["employee_benefit_id"] == ended["employee_benefit_id"]
    assert len((await payroll.data(EMPLOYEES_BENEFITS_LIST))["benefits"]) == 2

  @pytest.mark.asyncio
  async def test_passes_employee_not_found_through(self, payroll: Payroll) -> None:
    assert await payroll.unknown_employee(EMPLOYEES_BENEFITS_LIST, {}) == "EMPLOYEE_NOT_FOUND"


class TestAddBenefit:
  def test_validates_as_the_v1_post_does(self) -> None:
    def ok(*without: str, **change: Any) -> bool:
      body = {"employee_id": EMPLOYEE_ID, **BENEFIT, **change}
      return accepts(EMPLOYEES_BENEFITS_CREATE, {key: value for key, value in body.items() if key not in without})

    assert ok()
    assert not ok("monthly_value")
    assert not ok(monthly_value=-1)
    assert not ok(benefit_type="boat")
    assert not ok(valid_to="2025-12-31")
    assert ok("monthly_value", benefit_type="bike", annual_market_value=15000)
    assert not ok("employee_id")

  @pytest.mark.asyncio
  async def test_a_dry_run_previews_the_row_as_sent(self, payroll: Payroll) -> None:
    assert await payroll.preview(EMPLOYEES_BENEFITS_CREATE, BENEFIT) == {**payroll.of_employee, **BENEFIT_RESOURCE}
    assert await payroll.rows("employee_benefits") == 0

  @pytest.mark.asyncio
  async def test_the_commit_answers_the_created_row(self, payroll: Payroll) -> None:
    outcome = await payroll.run(EMPLOYEES_BENEFITS_CREATE, BENEFIT)
    assert (outcome.ok, outcome.created) == (True, True)
    created = without_stamps(outcome.data)
    stored = await row(payroll.session, "employee_benefits", created.pop("employee_benefit_id"))
    assert created == {**payroll.of_employee, **BENEFIT_RESOURCE}
    assert (stored["company_id"], stored["user_id"], stored["monthly_value"]) == (payroll.company_id, payroll.user_id, 4275)

  @pytest.mark.asyncio
  async def test_a_raised_failure_carries_its_code_and_the_field_message(self, payroll: Payroll) -> None:
    # A create is checked whole by its schema, so the service's own sentence comes from a change against the stored row.
    benefit = await payroll.benefit()
    outcome = await payroll.run(EMPLOYEES_BENEFITS_UPDATE, {**benefit, "valid_to": "2025-12-31"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "VALIDATION_ERROR")
    # MCP shows the message: the raised error carries the code and the field message.
    with pytest.raises(OperationError, match='^valid_to: "Gäller till" måste vara samma dag som eller efter "Gäller från"') as raised:
      throw_outcome_failure(outcome)
    assert raised.value.code == "VALIDATION_ERROR"

  def test_titles_the_approval_with_the_description(self) -> None:
    assert title(EMPLOYEES_BENEFITS_CREATE, {"employee_id": EMPLOYEE_ID, **BENEFIT}) == "Lägg till förmån: Bilförmån Volvo XC40"


class TestUpdateBenefit:
  def test_needs_at_least_one_field_to_change_and_null_clears_the_end_date(self) -> None:
    def ok(**change: Any) -> bool:
      return accepts(EMPLOYEES_BENEFITS_UPDATE, {"employee_id": EMPLOYEE_ID, "employee_benefit_id": BENEFIT_ID, **change})

    assert not ok()
    assert ok(valid_to=None)
    assert ok(monthly_value=4500)
    assert not ok(valid_from="2026-06-01", valid_to="2026-05-31")
    assert not ok(benefit_type="bike")  # not patchable: stripped, nothing left
    assert not accepts(EMPLOYEES_BENEFITS_UPDATE, {"employee_id": EMPLOYEE_ID, "valid_to": None})

  @pytest.mark.asyncio
  async def test_a_dry_run_previews_the_merged_row(self, payroll: Payroll) -> None:
    benefit = await payroll.benefit()
    preview = await payroll.preview(EMPLOYEES_BENEFITS_UPDATE, {**benefit, "valid_to": "2026-06-30"})
    assert without_stamps(preview) == {**payroll.of_employee, **benefit, **BENEFIT_RESOURCE, "valid_to": "2026-06-30"}
    assert (await row(payroll.session, "employee_benefits", benefit["employee_benefit_id"]))["valid_to"] is None

  @pytest.mark.asyncio
  async def test_the_commit_answers_the_updated_row(self, payroll: Payroll) -> None:
    benefit = await payroll.benefit()
    data = await payroll.data(EMPLOYEES_BENEFITS_UPDATE, {**benefit, "monthly_value": 4500})
    assert without_stamps(data) == {**payroll.of_employee, **benefit, **BENEFIT_RESOURCE, "monthly_value": 4500}
    assert (await row(payroll.session, "employee_benefits", benefit["employee_benefit_id"]))["monthly_value"] == 4500

  @pytest.mark.asyncio
  async def test_passes_not_found_through(self, payroll: Payroll) -> None:
    outcome = await payroll.run(EMPLOYEES_BENEFITS_UPDATE, {"employee_benefit_id": BENEFIT_ID, "is_active": False}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "NOT_FOUND")


class TestDeleteBenefit:
  def test_takes_both_ids(self) -> None:
    assert accepts(EMPLOYEES_BENEFITS_DELETE, {"employee_id": EMPLOYEE_ID, "employee_benefit_id": BENEFIT_ID})
    assert not accepts(EMPLOYEES_BENEFITS_DELETE, {"employee_id": EMPLOYEE_ID})
    assert not accepts(EMPLOYEES_BENEFITS_DELETE, {"employee_id": EMPLOYEE_ID, "employee_benefit_id": "ben_1"})

  @pytest.mark.asyncio
  async def test_a_dry_run_previews_the_row_that_would_be_removed(self, payroll: Payroll) -> None:
    benefit = await payroll.benefit()
    preview = await payroll.preview(EMPLOYEES_BENEFITS_DELETE, benefit)
    assert "kept and switched off" in preview.pop("note")
    assert without_stamps(preview) == {**payroll.of_employee, **benefit, **BENEFIT_RESOURCE}
    assert await payroll.rows("employee_benefits") == 1

  @pytest.mark.asyncio
  async def test_the_commit_deletes_or_keeps_and_deactivates_when_a_payslip_line_derives_from_it(self, payroll: Payroll) -> None:
    unused, used = await payroll.benefit(), await payroll.benefit()
    await payroll.payslip_line_from(source_benefit_id=used["employee_benefit_id"])
    assert await payroll.data(EMPLOYEES_BENEFITS_DELETE, unused) == {**payroll.of_employee, **unused, "deleted": True, "deactivated": False}
    assert await payroll.data(EMPLOYEES_BENEFITS_DELETE, used) == {**payroll.of_employee, **used, "deleted": False, "deactivated": True}
    assert (await row(payroll.session, "employee_benefits", used["employee_benefit_id"]))["is_active"] is False
    assert await payroll.rows("employee_benefits") == 1

  @pytest.mark.asyncio
  async def test_answers_not_found_when_nothing_matched_as_the_v1_route_does(self, payroll: Payroll) -> None:
    unknown = {"employee_benefit_id": BENEFIT_ID}
    for dry_run in (False, True):
      outcome = await payroll.run(EMPLOYEES_BENEFITS_DELETE, unknown, dry_run=dry_run)
      assert (outcome.ok, outcome.code, outcome.details) == (False, "NOT_FOUND", {"resource": "employee_benefit"})


LINE_RESOURCE = {
  "item_type": "gross_deduction_other",
  "description": "Förmånscykel bruttolöneavdrag",
  "amount": -670.17,
  "account_number": None,
  "benefit_type": None,
  "valid_from": "2026-01-01",
  "valid_to": None,
  "is_active": True,
  "metadata": {},
}


class TestListRecurringLines:
  @pytest.mark.asyncio
  async def test_lists_the_lines_as_the_v1_resource_without_tenancy_columns(self, payroll: Payroll) -> None:
    await payroll.line()
    line = await payroll.line(is_active=False)
    (listed,) = (await payroll.data(EMPLOYEES_RECURRING_LINES_LIST, {"active": False}))["recurring_lines"]
    assert without_stamps(listed) == {**line, **LINE_RESOURCE, "is_active": False}
    assert len((await payroll.data(EMPLOYEES_RECURRING_LINES_LIST))["recurring_lines"]) == 2

  @pytest.mark.asyncio
  async def test_refuses_a_bad_employee_id_and_passes_employee_not_found_through(self, payroll: Payroll) -> None:
    assert not accepts(EMPLOYEES_RECURRING_LINES_LIST, {"employee_id": "emp"})
    assert await payroll.unknown_employee(EMPLOYEES_RECURRING_LINES_LIST, {}) == "EMPLOYEE_NOT_FOUND"


class TestAddRecurringLine:
  def test_validates_as_the_v1_post_does(self) -> None:
    def ok(**change: Any) -> bool:
      return accepts(EMPLOYEES_RECURRING_LINES_CREATE, {"employee_id": EMPLOYEE_ID, **LINE, **change})

    assert ok()
    assert not ok(amount=350)
    assert not ok(amount=0)
    assert not ok(account_number=2790)
    assert not ok(account_number="279")
    assert not ok(item_type="addition_cash")
    assert not ok(valid_to="2025-12-31")

  @pytest.mark.asyncio
  async def test_a_dry_run_previews_the_would_be_row(self, payroll: Payroll) -> None:
    assert await payroll.preview(EMPLOYEES_RECURRING_LINES_CREATE, LINE) == {**payroll.of_employee, **LINE_RESOURCE, **LINE}
    assert await payroll.rows("employee_recurring_lines") == 0

  @pytest.mark.asyncio
  async def test_the_commit_answers_the_created_line(self, payroll: Payroll) -> None:
    outcome = await payroll.run(EMPLOYEES_RECURRING_LINES_CREATE, LINE)
    assert (outcome.ok, outcome.created) == (True, True)
    created = without_stamps(outcome.data)
    stored = await row(payroll.session, "employee_recurring_lines", created.pop("employee_recurring_line_id"))
    assert created == {**payroll.of_employee, **LINE_RESOURCE, **LINE}
    assert (stored["company_id"], stored["user_id"]) == (payroll.company_id, payroll.user_id)

  @pytest.mark.asyncio
  async def test_passes_a_validation_failure_through_with_the_first_issue_as_the_message(self, payroll: Payroll) -> None:
    # 2710 is an account the run books itself: the service's rule, not the schema's.
    outcome = await payroll.run(EMPLOYEES_RECURRING_LINES_CREATE, {**LINE, "account_number": "2710"}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "VALIDATION_ERROR")
    assert outcome.message_sv == f"account_number: {outcome.details['issues'][0]['message']}"


class TestUpdateRecurringLine:
  def test_needs_at_least_one_field_to_change_and_item_type_is_not_patchable(self) -> None:
    def ok(**change: Any) -> bool:
      return accepts(EMPLOYEES_RECURRING_LINES_UPDATE, {"employee_id": EMPLOYEE_ID, "employee_recurring_line_id": LINE_ID, **change})

    assert not ok()
    assert not ok(item_type="net_deduction_union")
    assert ok(account_number=None)
    assert not ok(valid_from="2026-06-01", valid_to="2026-05-31")

  @pytest.mark.asyncio
  async def test_a_dry_run_previews_the_merged_line(self, payroll: Payroll) -> None:
    line = await payroll.line()
    preview = await payroll.preview(EMPLOYEES_RECURRING_LINES_UPDATE, {**line, "amount": -700})
    assert without_stamps(preview) == {**payroll.of_employee, **line, **LINE_RESOURCE, "amount": -700}
    assert float((await row(payroll.session, "employee_recurring_lines", line["employee_recurring_line_id"]))["amount"]) == -670.17

  @pytest.mark.asyncio
  async def test_the_commit_answers_the_updated_line(self, payroll: Payroll) -> None:
    line = await payroll.line()
    data = await payroll.data(EMPLOYEES_RECURRING_LINES_UPDATE, {**line, "valid_to": "2026-12-31"})
    assert without_stamps(data) == {**payroll.of_employee, **line, **LINE_RESOURCE, "valid_to": "2026-12-31"}
    assert (await row(payroll.session, "employee_recurring_lines", line["employee_recurring_line_id"]))["valid_to"] == date(2026, 12, 31)

  @pytest.mark.asyncio
  async def test_passes_not_found_through(self, payroll: Payroll) -> None:
    outcome = await payroll.run(EMPLOYEES_RECURRING_LINES_UPDATE, {"employee_recurring_line_id": LINE_ID, "is_active": False}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "NOT_FOUND")


class TestDeleteRecurringLine:
  @pytest.mark.asyncio
  async def test_a_dry_run_says_whether_the_line_would_be_deleted_or_deactivated(self, payroll: Payroll) -> None:
    unused, used = await payroll.line(), await payroll.line()
    await payroll.payslip_line_from(source_recurring_line_id=used["employee_recurring_line_id"])
    told = await payroll.preview(EMPLOYEES_RECURRING_LINES_DELETE, used)
    assert told == {**payroll.of_employee, **used, "would_delete": False, "would_deactivate": True}
    told = await payroll.preview(EMPLOYEES_RECURRING_LINES_DELETE, unused)
    assert told == {**payroll.of_employee, **unused, "would_delete": True, "would_deactivate": False}
    assert await payroll.rows("employee_recurring_lines") == 2

  @pytest.mark.asyncio
  async def test_the_commit_deletes_or_deactivates_when_a_run_derived_from_the_line(self, payroll: Payroll) -> None:
    unused, used = await payroll.line(), await payroll.line()
    await payroll.payslip_line_from(source_recurring_line_id=used["employee_recurring_line_id"])
    assert await payroll.data(EMPLOYEES_RECURRING_LINES_DELETE, unused) == {**payroll.of_employee, **unused, "deleted": True, "deactivated": False}
    assert await payroll.data(EMPLOYEES_RECURRING_LINES_DELETE, used) == {**payroll.of_employee, **used, "deleted": False, "deactivated": True}
    assert (await row(payroll.session, "employee_recurring_lines", used["employee_recurring_line_id"]))["is_active"] is False

  @pytest.mark.asyncio
  async def test_refuses_a_bad_line_id_and_passes_not_found_through(self, payroll: Payroll) -> None:
    assert not accepts(EMPLOYEES_RECURRING_LINES_DELETE, {"employee_id": EMPLOYEE_ID, "employee_recurring_line_id": "erl_1"})
    outcome = await payroll.run(EMPLOYEES_RECURRING_LINES_DELETE, {"employee_recurring_line_id": LINE_ID}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "NOT_FOUND")


class TestDeleteEmployee:
  def test_takes_the_employee_id(self) -> None:
    assert accepts(EMPLOYEES_DELETE, {"employee_id": EMPLOYEE_ID})
    assert not accepts(EMPLOYEES_DELETE, {"employee_id": "anna"})
    assert not accepts(EMPLOYEES_DELETE, {})

  @pytest.mark.asyncio
  async def test_a_dry_run_names_the_employee_and_says_whether_anything_would_change(self, payroll: Payroll) -> None:
    preview = await payroll.preview(EMPLOYEES_DELETE)
    assert preview.pop("note") == "The employee is kept for the salary history and left out of new salary runs; nothing is deleted."
    assert preview == {**payroll.of_employee, "first_name": "Anna", "last_name": "Andersson", "currently_active": True, "would_deactivate": True}
    assert (await row(payroll.session, "employees", payroll.employee))["is_active"] is True
    await payroll.data(EMPLOYEES_DELETE)
    preview = await payroll.preview(EMPLOYEES_DELETE)
    assert (preview["currently_active"], preview["would_deactivate"]) == (False, False)

  @pytest.mark.asyncio
  async def test_the_commit_deactivates_and_says_whether_anything_was_written(self, payroll: Payroll) -> None:
    assert await payroll.data(EMPLOYEES_DELETE) == {**payroll.of_employee, "is_active": False, "changed": True}
    assert (await row(payroll.session, "employees", payroll.employee))["is_active"] is False
    assert await payroll.data(EMPLOYEES_DELETE) == {**payroll.of_employee, "is_active": False, "changed": False}

  @pytest.mark.asyncio
  async def test_passes_employee_not_found_through_and_a_database_failure_as_the_raw_error(self, payroll: Payroll) -> None:
    assert await payroll.unknown_employee(EMPLOYEES_DELETE, {}) == "EMPLOYEE_NOT_FOUND"
    await refuse(payroll.session, "employees", "BEFORE UPDATE", message="canceling statement due to statement timeout", errcode="57014")
    outcome = await payroll.run(EMPLOYEES_DELETE)
    assert (outcome.ok, outcome.code) == (False, "INTERNAL_ERROR")
    with pytest.raises(type(outcome.error)) as raised:
      throw_outcome_failure(outcome)
    assert sqlstate(raised.value) == "57014"

  @pytest.mark.asyncio
  async def test_says_what_an_incomplete_jamkning_beslut_needs(self, payroll: Payroll, user: User) -> None:
    values = {"jamkning_percentage": 30, "jamkning_valid_from": date(2025, 9, 29), "jamkning_valid_to": None}
    legacy = await legacy_employee(payroll.session, payroll.company_id, user, **values)
    outcome = await payroll.call(EMPLOYEES_DELETE, {"employee_id": str(legacy)})
    assert (outcome.ok, outcome.code, outcome.message_sv) == (False, "VALIDATION_ERROR", JAMKNING_END_REQUIRED)

  def test_titles_the_approval_as_what_happens_a_deactivation(self) -> None:
    assert title(EMPLOYEES_DELETE, {"employee_id": EMPLOYEE_ID}) == "Inaktivera anställd"
