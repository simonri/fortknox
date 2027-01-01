"""Port of src/lib/operations/__tests__/salary-run-structure.test.ts and salary-run-structure-dry-run.test.ts: each salary run structure
operation's contract. Accounted mocks the services; here they run against real rows, so a dry run is seen to leave the rows as they were
and a write to change them. Only a failed storno is faked. Their rules are tested in tests/salary; what each operation says of itself and
accepts is pinned to Accounted in tests/parity/agent/test_parity_agent_api10_part1.py."""

import json
import re
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.pending.errors import PartialCommitError
from api.common.api_schemas.salary import AddEmployeeToRunSchema, CreateSalaryLineItemSchema
from api.common.zod import ZodModel, parse, safe_parse, zod_output
from api.models.user import User
from api.operations.salary_run_structure import (
  SALARY_RUN_STRUCTURE_OPERATIONS,
  SALARY_RUNS_CORRECT,
  SALARY_RUNS_EMPLOYEES_ADD,
  SALARY_RUNS_EMPLOYEES_REMOVE,
  SALARY_RUNS_LINES_CREATE,
  SALARY_RUNS_LINES_DELETE,
  SALARY_RUNS_LIST,
  SALARY_RUNS_MARK_PAID,
  SalaryRunsInput,
)
from api.operations.types import Operation
from api.salary.list_runs import SalaryRunListFiltersSchema
from api.salary.rows import sqlstate
from api.tests.operations.door import Door
from api.tests.salary.conftest import company as company
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_run, insert_run_employee, refuse, rename_table, row
from api.tests.salary.conftest import emitted as emitted
from api.tests.salary.test_correct_run import Tracker, booked_run, correction_runs, posted_entries
from api.tests.salary.test_correct_run import tracker as tracker
from api.tests.salary.test_list_runs import cursor_codec as cursor_codec
from api.tests.tenancy.conftest import make_company
from pydantic import BaseModel, TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

LIST_ENDPOINTS = "src/lib/api/v1/registry.ts:listEndpoints"
RUN_ID, EMP_ID, LINE_ID = (str(uuid4()) for _ in range(3))
BONUS = {"salary_run_id": RUN_ID, "employee_id": EMP_ID, "item_type": "bonus", "description": "Kvartalsbonus Q2", "amount": 5000, "one_off_tax_percent": 30}
WRITES = [operation for operation in SALARY_RUN_STRUCTURE_OPERATIONS if operation.kind == "write"]


@pytest.fixture
def door(session: AsyncSession, company: UUID, user: User) -> Door:
  return Door(session, company, user.id)


def accepts(operation: Operation, body: dict[str, Any]) -> bool:
  return safe_parse(operation.input, body).error is None


def read(operation: Operation, body: dict[str, Any]) -> Any:
  return zod_output(parse(operation.input, body))


async def on_run(door: Door, run_id: UUID, **values: Any) -> tuple[UUID, UUID]:
  """An employee and their row on the run."""
  employee = await insert_employee(door.session, door.company_id, door.user_id)
  return employee, await insert_run_employee(door.session, door.company_id, run_id, employee, **values)


async def lines_of(door: Door, run_employee_id: UUID | str) -> int:
  return await count(door.session, "SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :r", r=run_employee_id)


async def roster_of(door: Door, run_id: UUID) -> int:
  return await count(door.session, "SELECT count(*) FROM salary_run_employees WHERE salary_run_id = :r", r=run_id)


class TestContract:
  @pytest.mark.needs_stub(LIST_ENDPOINTS)
  def test_reuses_the_v1_operation_id_and_scope_of_the_hand_written_route_it_mirrors_never_at_a_lower_risk(self) -> None:
    from api.public_v1.service import list_endpoints  # type: ignore[attr-defined]

    v1 = {endpoint.operation: endpoint for endpoint in list_endpoints()}
    rank = ("low", "medium", "high")
    for operation in SALARY_RUN_STRUCTURE_OPERATIONS:
      endpoint = v1.get(operation.id)
      assert endpoint is not None, operation.id
      assert endpoint.scope == operation.scope, operation.id
      assert rank.index(operation.risk) >= rank.index(endpoint.risk), operation.id

  def test_binds_every_operation_to_a_distinct_mcp_tool_search_only_within_the_description_budget(self) -> None:
    tools = [operation.mcp for operation in SALARY_RUN_STRUCTURE_OPERATIONS if operation.mcp is not None]
    assert [tool.name for tool in tools] == [
      "gnubok_list_salary_runs",
      "gnubok_add_salary_run_employee",
      "gnubok_remove_salary_run_employee",
      "gnubok_add_payslip_line",
      "gnubok_delete_payslip_line",
      "gnubok_correct_salary_run",
      "gnubok_mark_salary_run_paid",
    ]
    for tool in tools:
      assert tool.visibility == "search"
      assert len(tool.description or "") in range(1, 281), tool.name
      assert tool.keywords, tool.name
      assert [keyword for keyword in tool.keywords if keyword != keyword.lower()] == []
    for operation in SALARY_RUN_STRUCTURE_OPERATIONS:
      assert operation.http is None, f"{operation.id}: MCP only, the v1 door is the hand-written route"
      assert issubclass(operation.input, ZodModel)
      assert operation.input.model_json_schema()["type"] == "object"

  def test_stages_every_write_under_its_own_pending_type_with_a_one_line_swedish_title(self) -> None:
    stages = [operation.mcp.stage for operation in WRITES if operation.mcp is not None]
    assert [stage.pending_type for stage in stages if stage is not None] == [
      "add_salary_run_employee",
      "remove_salary_run_employee",
      "add_payslip_line",
      "delete_payslip_line",
      "correct_salary_run",
      "mark_salary_run_paid",
    ]
    for operation in WRITES:
      assert operation.mcp is not None
      assert operation.mcp.stage is not None
      assert re.search(r"\bStage\b", operation.mcp.description or ""), operation.id
      title = operation.mcp.stage.title({"salary_run_id": RUN_ID, "description": "Bonus", "amount": 1000})
      assert title, operation.id
      assert "\n" not in title
    assert SALARY_RUNS_LIST.mcp is not None
    assert SALARY_RUNS_LIST.mcp.stage is None

  def test_names_every_identifier_in_the_outputs_never_a_bare_id(self) -> None:
    def models(schema: Any) -> list[dict[str, Any]]:
      generated = TypeAdapter(schema).json_schema()
      return [generated, *generated.get("$defs", {}).values()]

    bare = [operation.id for operation in SALARY_RUN_STRUCTURE_OPERATIONS for model in models(operation.output) if "id" in model.get("properties", {})]
    assert bare == []

  def test_describes_its_inputs_without_touching_the_shared_v1_schemas_it_reuses(self) -> None:
    def description(model: type[BaseModel], name: str) -> str | None:
      return model.model_fields[name].description

    assert [description(CreateSalaryLineItemSchema, name) for name in ("item_type", "amount")] == [None, None]
    assert description(AddEmployeeToRunSchema, "hours_worked") is None
    assert description(SalaryRunListFiltersSchema, "status") == description(SalaryRunsInput, "status") == "Only runs in this status."
    assert "bonus" in (description(SALARY_RUNS_LINES_CREATE.input, "item_type") or "")

  def test_writes_no_em_or_en_dash_into_anything_an_agent_or_approver_reads(self) -> None:
    for operation in SALARY_RUN_STRUCTURE_OPERATIONS:
      said = json.dumps([str(operation.docs), str(operation.mcp), operation.input.model_json_schema()], ensure_ascii=False)
      assert not re.search("[\u2013\u2014]", said), operation.id


@pytest.mark.asyncio
@pytest.mark.usefixtures("cursor_codec")
class TestList:
  async def test_accepts_the_filters_and_pagination_coercing_numbers_and_refuses_what_v1_refuses(self) -> None:
    assert accepts(SALARY_RUNS_LIST, {})
    assert read(SALARY_RUNS_LIST, {"period_year": "2026", "period_month": "9", "limit": "10"}) == {"period_year": 2026, "period_month": 9, "limit": 10}
    assert accepts(SALARY_RUNS_LIST, {"status": "corrected", "cursor": "abc"})
    for refused in ({"period_year": 1999}, {"period_month": 13}, {"status": "cancelled"}, {"limit": 101}):
      assert not accepts(SALARY_RUNS_LIST, refused), refused

  async def test_passes_the_filters_to_the_shared_list_and_renames_id_to_salary_run_id(self, door: Door, user: User) -> None:
    session, company = door.session, door.company_id
    june, july, august = [await insert_run(session, company, user.id, period_month=month) for month in (6, 7, 8)]
    review = await insert_run(session, company, user.id, period_month=9, status="review")
    await insert_run(session, company, user.id, period_year=2025, period_month=12)
    await insert_run(session, await make_company(session, user, active=False), user.id)
    for n, run_id in enumerate((june, july, august, review)):
      await session.execute(text("UPDATE salary_runs SET created_at = now() + make_interval(days => :n) WHERE id = :r"), {"n": n, "r": run_id})

    async def page(**filters: Any) -> tuple[list[str], str | None]:
      data = (await door.call(SALARY_RUNS_LIST, filters)).data
      return [run["salary_run_id"] for run in data["salary_runs"]], data["next_cursor"]

    draft_page: dict[str, Any] = {"period_year": 2026, "status": "draft", "limit": 2}
    first, cursor = await page(**draft_page)
    assert first == [str(june), str(july)]
    assert cursor
    assert await page(**draft_page, cursor=cursor) == ([str(august)], None)
    assert await page(period_year=2026, period_month=9) == ([str(review)], None)

    (run,) = (await door.call(SALARY_RUNS_LIST, {"period_year": 2026, "period_month": 9})).data["salary_runs"]
    assert "id" not in run
    assert (run["period_month"], run["payment_date"], run["status"], run["total_net"], run["paid_at"]) == (9, "2026-09-25", "review", 0, None)

  async def test_passes_a_database_failure_through_untouched(self, door: Door) -> None:
    await rename_table(door.session, "salary_runs")
    outcome = await door.call(SALARY_RUNS_LIST, {})
    assert (outcome.ok, outcome.code, sqlstate(outcome.error)) == (False, "UNKNOWN_ERROR", "42P01")


@pytest.mark.asyncio
class TestAddEmployee:
  async def test_takes_the_run_and_the_employee_with_hours_for_an_hourly_employee(self) -> None:
    both = {"salary_run_id": RUN_ID, "employee_id": EMP_ID}
    assert accepts(SALARY_RUNS_EMPLOYEES_ADD, both)
    assert accepts(SALARY_RUNS_EMPLOYEES_ADD, {**both, "hours_worked": 120.5})
    for refused in ({"salary_run_id": RUN_ID}, {**both, "salary_run_id": "run-1"}, {**both, "hours_worked": -1}):
      assert not accepts(SALARY_RUNS_EMPLOYEES_ADD, refused), refused

  async def test_previews_the_snapshot_from_the_service_dry_run(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee = await insert_employee(door.session, door.company_id, user.id, monthly_salary=35000, employment_degree=80, tax_table_number=33, tax_column=1)
    outcome = await door.call(SALARY_RUNS_EMPLOYEES_ADD, {"salary_run_id": str(run_id), "employee_id": str(employee)}, dry_run=True)
    assert (outcome.ok, outcome.dry_run, outcome.data) == (True, True, None)
    assert outcome.preview == {
      "salary_run_id": str(run_id),
      "employee_id": str(employee),
      "salary_type": "monthly",
      "employment_degree": 80,
      "monthly_salary": 35000,
      "hours_worked": None,
      "tax_table_number": 33,
      "tax_column": 1,
      "note": "Seeds the Grundlön (or Timlön) line. Recalculate the run afterwards.",
    }
    assert await roster_of(door, run_id) == 0

  async def test_answers_the_attached_roster_row_as_a_created_resource(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee = await insert_employee(door.session, door.company_id, user.id, salary_type="hourly", hourly_rate=200, monthly_salary=None)
    outcome = await door.call(SALARY_RUNS_EMPLOYEES_ADD, {"salary_run_id": str(run_id), "employee_id": str(employee), "hours_worked": 100.5})
    assert (outcome.ok, outcome.created) == (True, True)
    data = outcome.data
    assert (data["salary_run_id"], data["employee_id"], data["salary_type"], data["hours_worked"]) == (str(run_id), str(employee), "hourly", 100.5)
    stored = await row(door.session, "salary_run_employees", data["salary_run_employee_id"])
    assert (stored["salary_run_id"], stored["employee_id"], stored["hours_worked"]) == (run_id, employee, 100.5)
    assert await lines_of(door, data["salary_run_employee_id"]) == 1

  async def test_passes_a_refusal_through_with_its_code_and_details(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee, run_employee = await on_run(door, run_id)
    outcome = await door.call(SALARY_RUNS_EMPLOYEES_ADD, {"salary_run_id": str(run_id), "employee_id": str(employee)}, dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SALARY_RUN_EMPLOYEE_DUPLICATE", {"salary_run_employee_id": str(run_employee)})


@pytest.mark.asyncio
class TestRemoveEmployee:
  async def test_takes_the_run_and_the_employee_id(self) -> None:
    assert accepts(SALARY_RUNS_EMPLOYEES_REMOVE, {"salary_run_id": RUN_ID, "employee_id": EMP_ID})
    assert not accepts(SALARY_RUNS_EMPLOYEES_REMOVE, {"salary_run_id": RUN_ID, "employee_id": "anna"})
    assert not accepts(SALARY_RUNS_EMPLOYEES_REMOVE, {"employee_id": EMP_ID})

  async def test_previews_the_removal_from_the_service_dry_run_and_then_answers_it(self, door: Door, user: User) -> None:
    """Two cases: the preview and the removal."""
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee, _ = await on_run(door, run_id)
    ids = {"salary_run_id": str(run_id), "employee_id": str(employee)}
    outcome = await door.call(SALARY_RUNS_EMPLOYEES_REMOVE, ids, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert {key: value for key, value in outcome.preview.items() if key != "note"} == {**ids, "would_remove": True}
    assert await roster_of(door, run_id) == 1

    assert (await door.call(SALARY_RUNS_EMPLOYEES_REMOVE, ids)).data == {**ids, "removed": True}
    assert await roster_of(door, run_id) == 0

  async def test_passes_a_refusal_through_with_its_code_and_details(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="review")
    employee, _ = await on_run(door, run_id)
    outcome = await door.call(SALARY_RUNS_EMPLOYEES_REMOVE, {"salary_run_id": str(run_id), "employee_id": str(employee)}, dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SALARY_RUN_EMPLOYEES_NOT_DRAFT", {"current_status": "review"})


@pytest.mark.asyncio
class TestAddLine:
  async def test_accepts_pay_deductions_and_vacation_days_and_the_flags_are_the_types_not_the_inputs(self) -> None:
    assert read(SALARY_RUNS_LINES_CREATE, {**BONUS, "is_taxable": False}) == {**BONUS, "sort_order": 0}
    ids = {"salary_run_id": RUN_ID, "employee_id": EMP_ID}
    advance = {**ids, "item_type": "net_deduction_advance", "description": "Avdrag förskott", "amount": -2000, "account_number": "1613"}
    saved = {"quantity": 3, "amount": 0, "vacation_category": "saved", "vacation_saved_year": "2024"}
    assert accepts(SALARY_RUNS_LINES_CREATE, advance)
    assert accepts(SALARY_RUNS_LINES_CREATE, {**ids, "item_type": "vacation", "description": "Semester", **saved})

  async def test_refuses_what_the_v1_body_refuses(self) -> None:
    unnamed = {key: value for key, value in BONUS.items() if key != "employee_id"}
    for refused in (
      # Derived only: a manual öresavrundning row would unbalance the verifikat.
      {**BONUS, "item_type": "oresavrundning"},
      {**BONUS, "item_type": "tips"},
      {**BONUS, "description": ""},
      {**BONUS, "one_off_tax_percent": 101},
      {**BONUS, "vacation_category": "sick"},
      {**BONUS, "account_number": 7210},
      unnamed,
      {**unnamed, "salary_run_employee_id": str(uuid4())},
    ):
      assert not accepts(SALARY_RUNS_LINES_CREATE, refused), refused

  async def test_previews_the_line_from_the_service_dry_run_addressing_the_employee_by_employee_id(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee, run_employee = await on_run(door, run_id)
    body = {**BONUS, "salary_run_id": str(run_id), "employee_id": str(employee), "account_number": "7210"}
    outcome = await door.call(SALARY_RUNS_LINES_CREATE, body, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert "salary_line_item_id" not in outcome.preview
    assert {key: outcome.preview[key] for key in (*body, "salary_run_employee_id", "is_taxable")} == {
      **body,
      "salary_run_employee_id": str(run_employee),
      "is_taxable": True,
    }
    assert await lines_of(door, run_employee) == 0

  async def test_answers_the_stored_line_with_qualified_ids(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee, run_employee = await on_run(door, run_id)
    body = {**BONUS, "salary_run_id": str(run_id), "employee_id": str(employee)}
    outcome = await door.call(SALARY_RUNS_LINES_CREATE, body)
    assert (outcome.ok, outcome.created) == (True, True)
    line_id = outcome.data["salary_line_item_id"]
    assert outcome.data == {
      **body,
      "salary_line_item_id": line_id,
      "salary_run_employee_id": str(run_employee),
      "quantity": None,
      "unit_price": None,
      "is_taxable": True,
      "is_avgift_basis": True,
      "is_vacation_basis": True,
      "is_gross_deduction": False,
      "is_net_deduction": False,
      "account_number": None,
      "sort_order": 0,
      "vacation_category": None,
      "vacation_saved_year": None,
    }
    assert (await row(door.session, "salary_line_items", line_id))["salary_run_employee_id"] == run_employee

  async def test_says_when_the_line_settles_the_variable_vacation_pay(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee = await insert_employee(door.session, door.company_id, user.id, vacation_rule="sammaloneregeln")
    await insert_run_employee(door.session, door.company_id, run_id, employee)
    body = {"salary_run_id": str(run_id), "employee_id": str(employee), "item_type": "semesterersattning", "description": "Semesterlön", "amount": 812.5}
    outcome = await door.call(SALARY_RUNS_LINES_CREATE, {**body, "settles_variable_vacation_pay": True})
    assert outcome.data["settles_variable_vacation_pay"] is True

  async def test_passes_a_refusal_through_with_its_code_and_details(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    employee, _ = await on_run(door, run_id)
    body = {**BONUS, "salary_run_id": str(run_id), "employee_id": str(employee)}
    deduction = {**body, "item_type": "net_deduction_advance", "amount": -100}
    refused = await door.call(SALARY_RUNS_LINES_CREATE, deduction, dry_run=True)
    assert (refused.ok, refused.code, refused.details["field"]) == (False, "VALIDATION_ERROR", "one_off_tax_percent")
    assert refused.details["message"]
    refused = await door.call(SALARY_RUNS_LINES_CREATE, {**body, "employee_id": str(uuid4())}, dry_run=True)
    assert (refused.ok, refused.code, refused.details) == (False, "SALARY_RUN_EMPLOYEE_NOT_FOUND", None)

  async def test_titles_the_approval_with_the_line_text_and_the_amount_the_service_will_store(self) -> None:
    assert SALARY_RUNS_LINES_CREATE.mcp is not None
    assert SALARY_RUNS_LINES_CREATE.mcp.stage is not None
    title = SALARY_RUNS_LINES_CREATE.mcp.stage.title(read(SALARY_RUNS_LINES_CREATE, {**BONUS, "amount": 1234.565}))
    assert title == "Lägg till lönebeskedsrad: Kvartalsbonus Q2 (1234.57 kr)"


@pytest.mark.asyncio
class TestDeleteLine:
  async def test_takes_the_run_and_the_line_id(self) -> None:
    ids = {"salary_run_id": RUN_ID, "salary_line_item_id": LINE_ID}
    assert accepts(SALARY_RUNS_LINES_DELETE, ids)
    assert not accepts(SALARY_RUNS_LINES_DELETE, {"salary_run_id": RUN_ID})
    assert not accepts(SALARY_RUNS_LINES_DELETE, {**ids, "salary_line_item_id": "line-1"})

  async def test_previews_the_deletion_from_the_service_dry_run_and_then_answers_it(self, door: Door, user: User) -> None:
    """Two cases: the preview and the deletion."""
    run_id = await insert_run(door.session, door.company_id, user.id)
    _, run_employee = await on_run(door, run_id)
    line = await insert_line_item(door.session, door.company_id, run_employee, item_type="bonus")
    ids = {"salary_run_id": str(run_id), "salary_line_item_id": str(line)}
    outcome = await door.call(SALARY_RUNS_LINES_DELETE, ids, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert {key: value for key, value in outcome.preview.items() if key != "note"} == {**ids, "would_delete": True}
    assert await lines_of(door, run_employee) == 1

    assert (await door.call(SALARY_RUNS_LINES_DELETE, ids)).data == {**ids, "deleted": True}
    assert await lines_of(door, run_employee) == 0

  async def test_passes_a_refusal_through_with_its_code(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    outcome = await door.call(SALARY_RUNS_LINES_DELETE, {"salary_run_id": str(run_id), "salary_line_item_id": LINE_ID}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "SALARY_LINE_NOT_FOUND")


@pytest.mark.asyncio
class TestCorrect:
  async def test_takes_the_booked_run(self) -> None:
    assert accepts(SALARY_RUNS_CORRECT, {"salary_run_id": RUN_ID})
    assert not accepts(SALARY_RUNS_CORRECT, {})
    assert not accepts(SALARY_RUNS_CORRECT, {"salary_run_id": "run-1"})

  async def test_previews_the_stornos_and_the_draft_from_the_service_dry_run(self, door: Door, user: User) -> None:
    run_id, entry_ids = await booked_run(door.session, user, door.company_id)
    outcome = await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": str(run_id)}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert {key: value for key, value in outcome.preview.items() if key != "note"} == {
      "salary_run_id": str(run_id),
      "period_year": 2026,
      "period_month": 3,
      "payment_date": "2026-03-25",
      "would_change_status_from": "booked",
      "would_change_status_to": "corrected",
      "resumes_earlier_correction": False,
      "would_reverse_entry_ids": entry_ids,
      "would_create_correction_run": {
        "period_year": 2026,
        "period_month": 3,
        "payment_date": "2026-03-25",
        "voucher_series": "L",
        "deviation_period_start": "2026-02-01",
        "deviation_period_end": "2026-02-28",
        "status": "draft",
        "is_correction": True,
        "corrects_run_id": str(run_id),
      },
    }
    assert await posted_entries(door.session, door.company_id, entry_ids) == 3
    assert (await row(door.session, "salary_runs", run_id))["status"] == "booked"
    assert await correction_runs(door.session, run_id) == 0

  async def test_answers_the_correction_run_and_the_reversed_verifikat_logging_non_fatal_warnings(
    self, door: Door, user: User, tracker: Tracker, caplog: pytest.LogCaptureFixture
  ) -> None:
    run_id, entry_ids = await booked_run(door.session, user, door.company_id)
    await on_run(door, run_id)
    tracker.sync_result = {"ok": False, "message": "ledger behind"}
    data = (await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": str(run_id)})).data
    correction = (await door.session.execute(text("SELECT id FROM salary_runs WHERE corrects_run_id = :r"), {"r": run_id})).scalar_one()
    (warning,) = data.pop("warnings")
    assert "ledger behind" in warning
    assert caplog.text.count("salary run correction warning") == 1
    assert data == {
      "original_run_id": str(run_id),
      "original_status": "corrected",
      "correction_run": {
        "salary_run_id": str(correction),
        "period_year": 2026,
        "period_month": 3,
        "payment_date": "2026-03-25",
        "status": "draft",
        "is_correction": True,
        "corrects_run_id": str(run_id),
        "deviation_period_start": "2026-02-01",
        "deviation_period_end": "2026-02-28",
      },
      "reversed_entry_ids": entry_ids,
    }
    assert await posted_entries(door.session, door.company_id, entry_ids) == 0

  async def test_passes_the_precondition_refusals_through_with_their_details(self, door: Door, user: User) -> None:
    refused = await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": RUN_ID}, dry_run=True)
    assert (refused.ok, refused.code, refused.details) == (False, "SALARY_RUN_NOT_FOUND", None)

    approved = await insert_run(door.session, door.company_id, user.id, status="approved")
    refused = await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": str(approved)}, dry_run=True)
    assert (refused.code, refused.details) == ("SALARY_RUN_CORRECT_NOT_BOOKED", {"current_status": "approved"})

    corrected = await insert_run(door.session, door.company_id, user.id, period_month=3, status="corrected")
    correction = await insert_run(door.session, door.company_id, user.id, period_month=3, is_correction=True, corrects_run_id=corrected)
    refused = await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": str(corrected)}, dry_run=True)
    assert refused.code == "SALARY_RUN_ALREADY_CORRECTED"
    assert refused.details == {"current_status": "corrected", "correction_run_id": str(correction), "reason": "status_corrected"}

  async def test_hands_a_storno_that_failed_before_anything_was_posted_to_the_door_as_it_is(self, door: Door, user: User, tracker: Tracker) -> None:
    run_id, _ = await booked_run(door.session, user, door.company_id)
    period_locked = RuntimeError("Perioden är låst")
    tracker.reverse_overrides = [period_locked]
    outcome = await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": str(run_id)})
    assert outcome.ok is False
    assert outcome.error is period_locked

  async def test_reports_a_storno_that_failed_after_others_were_posted_as_a_partial_commit_naming_them(self, door: Door, user: User, tracker: Tracker) -> None:
    run_id, entry_ids = await booked_run(door.session, user, door.company_id)
    cause = RuntimeError("Perioden är låst")
    tracker.reverse_overrides = [None, cause]
    error = (await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": str(run_id)})).error
    assert isinstance(error, PartialCommitError)
    assert error.posted_ids == {"reversed_journal_entry_id_1": entry_ids[0]}
    assert error.cause is cause
    assert "1 of 3 verifikat: Perioden är låst." in str(error)

  @pytest.mark.parametrize("stage", ["insert_correction_run", "copy_roster"])
  async def test_reports_a_correction_run_that_could_not_be_created_after_the_stornos_as_a_partial_commit(self, door: Door, user: User, stage: str) -> None:
    run_id, _ = await booked_run(door.session, user, door.company_id)
    await on_run(door, run_id)
    await refuse(door.session, "salary_runs" if stage == "insert_correction_run" else "salary_run_employees", "BEFORE INSERT", "statement timeout")
    error = (await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": str(run_id)})).error
    assert isinstance(error, PartialCommitError)
    assert error.posted_ids == {"corrected_salary_run_id": str(run_id)}
    assert "was not created: statement timeout. Stage" in str(error)

  async def test_hands_a_failed_read_of_the_run_to_the_door_as_it_is(self, door: Door) -> None:
    await rename_table(door.session, "salary_runs")
    outcome = await door.call(SALARY_RUNS_CORRECT, {"salary_run_id": RUN_ID}, dry_run=True)
    assert (outcome.ok, outcome.code, sqlstate(outcome.error)) == (False, "UNKNOWN_ERROR", "42P01")


@pytest.mark.asyncio
class TestMarkPaid:
  async def test_takes_the_approved_run_and_nothing_else_it_needs(self) -> None:
    assert accepts(SALARY_RUNS_MARK_PAID, {"salary_run_id": RUN_ID})
    assert not accepts(SALARY_RUNS_MARK_PAID, {})
    assert not accepts(SALARY_RUNS_MARK_PAID, {"salary_run_id": "run-1"})

  async def test_previews_the_transition_from_the_service_dry_run_and_then_answers_the_paid_run(self, door: Door, user: User) -> None:
    """Two cases: the preview and the paid run."""
    run_id = await insert_run(door.session, door.company_id, user.id, period_month=5, status="approved")
    outcome = await door.call(SALARY_RUNS_MARK_PAID, {"salary_run_id": str(run_id)}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    said = ("salary_run_id", "would_advance_status_from", "would_advance_status_to")
    assert [outcome.preview[key] for key in said] == [str(run_id), "approved", "paid"]
    assert (await row(door.session, "salary_runs", run_id))["status"] == "approved"

    data = (await door.call(SALARY_RUNS_MARK_PAID, {"salary_run_id": str(run_id)})).data
    assert (data["salary_run_id"], data["status"]) == (str(run_id), "paid")
    assert data["paid_at"]
    assert (await row(door.session, "salary_runs", run_id))["status"] == "paid"

  async def test_passes_the_confirmation_of_a_payment_date_ahead_on(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="approved", payment_date="2099-01-25", total_net=100)
    body = {"salary_run_id": str(run_id)}
    assert (await door.call(SALARY_RUNS_MARK_PAID, body, dry_run=True)).code == "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED"
    assert (await door.call(SALARY_RUNS_MARK_PAID, {**body, "confirm_payment_date_ahead": True}, dry_run=True)).ok

  async def test_passes_a_refusal_through_with_its_code_and_details(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id, status="review")
    refused = await door.call(SALARY_RUNS_MARK_PAID, {"salary_run_id": str(run_id)}, dry_run=True)
    assert (refused.ok, refused.code, refused.details) == (False, "SALARY_RUN_MARK_PAID_NOT_APPROVED", {"current_status": "review"})


WRITE_COUNTERS = "SELECT coalesce(sum(n_tup_ins + n_tup_upd + n_tup_del), 0) FROM pg_stat_xact_user_tables"


@pytest.mark.asyncio
class TestDryRuns:
  """salary-run-structure-dry-run.test.ts: the staging preview of every write is the real service's dry run, which writes nothing."""

  @pytest.mark.parametrize("operation", WRITES, ids=lambda operation: operation.id)
  async def test_previews_and_writes_nothing(self, operation: Operation, door: Door, user: User) -> None:
    status = {SALARY_RUNS_CORRECT.id: "booked", SALARY_RUNS_MARK_PAID.id: "approved"}.get(operation.id, "draft")
    run_id = (
      (await booked_run(door.session, user, door.company_id))[0]
      if status == "booked"
      else await insert_run(door.session, door.company_id, user.id, period_month=5, status=status)
    )
    employee, run_employee = await on_run(door, run_id)
    line = await insert_line_item(door.session, door.company_id, run_employee)
    if operation is SALARY_RUNS_EMPLOYEES_ADD:
      employee = await insert_employee(door.session, door.company_id, user.id, personnummer="199001011002")
    body = {"salary_run_id": str(run_id), "employee_id": str(employee), "salary_line_item_id": str(line)}
    if operation is SALARY_RUNS_LINES_CREATE:
      body |= {"item_type": "bonus", "description": "Bonus", "amount": 100}

    await door.session.flush()
    before = await count(door.session, WRITE_COUNTERS)
    outcome = await door.call(operation, body, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True), outcome
    assert await count(door.session, WRITE_COUNTERS) == before

  async def test_refuses_at_the_preview_what_the_draft_run_cannot_satisfy_still_writing_nothing(self, door: Door, user: User) -> None:
    run_id = await insert_run(door.session, door.company_id, user.id)
    before = await count(door.session, WRITE_COUNTERS)
    outcome = await door.call(SALARY_RUNS_MARK_PAID, {"salary_run_id": str(run_id)}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "SALARY_RUN_MARK_PAID_NOT_APPROVED")
    assert await count(door.session, WRITE_COUNTERS) == before
