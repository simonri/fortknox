"""Approved payroll and körjournal work. Ports of src/lib/pending-operations/__tests__/payroll-executors.test.ts. The services (create_run,
update_run, payslip_lines, absence, book_run, employee_commands, ...) have their own suites under tests/salary; here the executors run them on
real rows, and a stand-in answers where the service needs a whole payroll."""

import json
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent.pending.commit import salary
from api.salary.agi.generate_declaration import AgiDeclarationResult
from api.salary.employee_update_rules import SAMMALONEREGELN_DEGREE_CHANGED
from api.salary.jamkning_rules import JAMKNING_ROW_INCOMPLETE
from api.salary.salary_entries import SalaryRunPartiallyBookedError
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls, scalars
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_run, insert_run_employee
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"


@pytest_asyncio.fixture
async def employee(world: CommitWorld) -> UUID:
  return await insert_employee(world.session, world.company, world.tenant.user_id, monthly_salary=40000, tax_table_number=33, tax_column=1)


@pytest_asyncio.fixture
async def run(world: CommitWorld) -> UUID:
  return await insert_run(world.session, world.company, world.tenant.user_id)


async def before(world: CommitWorld, event: str, table: str, body: str) -> None:
  """A trigger of this test's transaction: what another request or the database does in the middle of a write."""
  await world.execute(f"CREATE FUNCTION meddle() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {body} END $$")
  await world.execute(f"CREATE TRIGGER aaa_meddle BEFORE {event} ON {table} FOR EACH ROW EXECUTE FUNCTION meddle()")


class TestCreateRun:
  MONTH = ("2026-08-01", "2026-08-31")
  PARAMS = {"period_year": 2026, "period_month": 8, "payment_date": "2026-08-25"}

  async def test_in_the_series_the_approver_saw(self, world: CommitWorld, employee: UUID) -> None:
    data = await world.done("create_salary_run", {**self.PARAMS, "voucher_series": "L"})
    assert (data["employee_count"], data["period"], data["deviation_period_start"], data["deviation_period_end"]) == (1, "2026-08", *self.MONTH)
    assert (await world.row("salary_runs", data["salary_run_id"]))["voucher_series"] == "L"

  async def test_an_older_operation_gets_the_companys_series(self, world: CommitWorld) -> None:
    first = await world.done("create_salary_run", self.PARAMS)
    second = await world.done("create_salary_run", {**self.PARAMS, "period_month": 9, "payment_date": "2026-09-25", "voucher_series": "LÖN"})
    series = [(await world.row("salary_runs", data["salary_run_id"]))["voucher_series"] for data in (first, second)]
    assert series[0] == series[1] and len(series[0]) == 1

  async def test_refuses_missing_params(self, world: CommitWorld) -> None:
    for params in ({}, {**self.PARAMS, "period_year": "2026"}, {**self.PARAMS, "period_month": 8.5}):
      assert (await world.approve("create_salary_run", params)).refusal == (400, None, "rejected")


class TestEditRun:
  async def test_updates_a_drafts_header(self, world: CommitWorld, run: UUID) -> None:
    data = await world.done("update_salary_run", {"salary_run_id": str(run), "patch": {"payment_date": "2026-08-24", "notes": "Efterskott"}})
    assert (str(data["payment_date"]), data["notes"]) == ("2026-08-24", "Efterskott")
    row = await world.row("salary_runs", run)
    assert (str(row["payment_date"]), row["notes"]) == ("2026-08-24", "Efterskott")

  async def test_refuses_an_advanced_run_an_unknown_one_and_no_patch(self, world: CommitWorld) -> None:
    booked = await insert_run(world.session, world.company, world.tenant.user_id, status="approved")
    approved = await world.approve("update_salary_run", {"salary_run_id": str(booked), "patch": {"notes": "x"}})
    assert approved.row["status"] == "rejected"
    assert (await world.approve("update_salary_run", {"salary_run_id": MISSING, "patch": {"notes": "x"}})).refusal[0::2] == (404, "rejected")
    assert (await world.approve("update_salary_run", {"salary_run_id": str(booked)})).refusal == (400, None, "rejected")

  async def test_a_date_set_again_clears_the_calculation_again(self, world: CommitWorld, run: UUID, employee: UUID) -> None:
    """A retry after a partial failure finds the date already there; the clear follows the date being given, not its being new."""
    on_run = await insert_run_employee(world.session, world.company, run, employee, calculation_breakdown=json.dumps({"steps": []}))
    stored = str((await world.row("salary_runs", run))["payment_date"])
    await world.done("update_salary_run", {"salary_run_id": str(run), "patch": {"payment_date": stored}})
    assert (await world.row("salary_run_employees", on_run))["calculation_breakdown"] is None

  async def test_no_date_is_set_while_the_calculation_stands(self, world: CommitWorld, run: UUID, employee: UUID) -> None:
    on_run = await insert_run_employee(world.session, world.company, run, employee, calculation_breakdown=json.dumps({"steps": []}))
    stored = (await world.row("salary_runs", run))["payment_date"]
    await before(world, "UPDATE", "salary_run_employees", "RAISE EXCEPTION 'connection reset';")
    approved = await world.approve("update_salary_run", {"salary_run_id": str(run), "patch": {"payment_date": "2026-08-24"}})
    assert (approved.result["status"], approved.result["http_status"]) == ("failed", 500)
    assert (await world.row("salary_runs", run))["payment_date"] == stored
    assert (await world.row("salary_run_employees", on_run))["calculation_breakdown"] is not None

  async def test_a_run_that_advances_during_the_write_is_no_draft(self, world: CommitWorld, run: UUID) -> None:
    await before(world, "UPDATE", "salary_runs", "RETURN NULL;")
    approved = await world.approve("update_salary_run", {"salary_run_id": str(run), "patch": {"notes": "x"}})
    assert (approved.result["status"], "utkast" in approved.result["error"]) == ("failed", True)
    assert (await world.row("salary_runs", run))["notes"] is None

  async def test_sets_one_employees_salary_for_the_month(self, world: CommitWorld, run: UUID, employee: UUID) -> None:
    await insert_run_employee(world.session, world.company, run, employee)
    params = {"salary_run_id": str(run), "employee_id": str(employee)}
    data = await world.done("set_run_salary", {**params, "monthly_salary": 41000})
    assert (float(data["monthly_salary"]), str(data["employee_id"])) == (41000, str(employee))
    for values in ({}, {"monthly_salary": 1, "hours_worked": 1}):
      assert (await world.approve("set_run_salary", {**params, **values})).refusal == (400, None, "rejected")
    assert (await world.approve("set_run_salary", {**params, "salary_run_id": MISSING, "monthly_salary": 1})).row["status"] == "rejected"

  async def test_updates_a_payslip_line(self, world: CommitWorld, run: UUID, employee: UUID) -> None:
    on_run = await insert_run_employee(world.session, world.company, run, employee)
    line = str(await insert_line_item(world.session, world.company, on_run, item_type="bonus", description="Bonus", amount=1000))
    params = {"salary_run_id": str(run), "salary_line_item_id": line}
    data = await world.done("update_payslip_line", {**params, "patch": {"amount": 2000}})
    assert (data["salary_line_item_id"], float(data["amount"]), data["description"]) == (line, 2000, "Bonus")
    assert (await world.approve("update_payslip_line", {**params, "patch": {}})).refusal[0::2] == (400, "rejected")
    await world.execute("UPDATE salary_runs SET status = 'review' WHERE id = :id", id=run)
    await world.execute("UPDATE salary_runs SET status = 'approved' WHERE id = :id", id=run)
    assert (await world.approve("update_payslip_line", {**params, "patch": {"amount": 1}})).row["status"] == "rejected"


class TestEmployees:
  async def test_updates_one_and_answers_no_private_row(self, world: CommitWorld, employee: UUID) -> None:
    data = await world.done("update_employee", {"employee_id": str(employee), "patch": {"first_name": "Berit"}})
    assert not {"row", "previous", "changes"} & set(data)
    assert (await world.row("employees", employee))["first_name"] == "Berit"

  async def test_an_explicit_null_clears_the_end_date_and_is_active_reactivates(self, world: CommitWorld, employee: UUID) -> None:
    await world.execute("UPDATE employees SET employment_end = '2026-12-31', is_active = false WHERE id = :id", id=employee)
    await world.done("update_employee", {"employee_id": str(employee), "patch": {"employment_end": None, "is_active": True}})
    row = await world.row("employees", employee)
    assert (row["employment_end"], row["is_active"]) == (None, True)

  async def test_checks_the_merged_row(self, world: CommitWorld, employee: UUID) -> None:
    await world.execute("UPDATE employees SET clearing_number = '8327', bank_account_number = '1234567' WHERE id = :id", id=employee)
    half = await world.approve("update_employee", {"employee_id": str(employee), "patch": {"clearing_number": None}})
    assert (half.result["http_status"], half.row["status"], bool(half.result["error"])) == (400, "rejected", True)
    jamkning = await world.approve("update_employee", {"employee_id": str(employee), "patch": {"jamkning_percentage": 10}})
    assert jamkning.refusal[0::2] == (400, "rejected")
    assert (await world.approve("update_employee", {"employee_id": MISSING, "patch": {"first_name": "x"}})).refusal[0::2] == (404, "rejected")
    assert (await world.approve("update_employee", {"employee_id": str(employee)})).refusal == (400, None, "rejected")

  async def test_a_check_constraint_another_update_trips_is_a_validation_failure(self, world: CommitWorld, employee: UUID) -> None:
    await before(world, "UPDATE", "employees", "NEW.jamkning_valid_to := NULL; RETURN NEW;")
    patch = {"jamkning_percentage": 15, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": "2026-12-31"}
    approved = await world.approve("update_employee", {"employee_id": str(employee), "patch": patch})
    assert (approved.result["error"], approved.result["http_status"]) == (JAMKNING_ROW_INCOMPLETE, 400)
    assert (await world.row("employees", employee))["jamkning_percentage"] is None

  async def test_a_sammaloneregel_degree_change_needs_the_kollektivavtal_confirmation(self, world: CommitWorld, employee: UUID) -> None:
    await world.execute("UPDATE employees SET vacation_rule = 'sammaloneregeln', employment_degree = 100 WHERE id = :id", id=employee)
    params = {"employee_id": str(employee), "patch": {"employment_degree": 80}}
    refused = await world.approve("update_employee", params)
    assert (refused.result["error"], refused.result["http_status"]) == (SAMMALONEREGELN_DEGREE_CHANGED, 400)
    assert float((await world.row("employees", employee))["employment_degree"]) == 100
    bypasses = "action = 'GUARD_BYPASSED' AND table_name = 'employees'"
    assert await world.count("audit_log", bypasses) == 0

    params["patch"] |= {"sammaloneregeln_kollektivavtal_confirmed": True}
    await world.done("update_employee", params, actor={"type": "mcp_oauth", "label": "Agent"})
    assert float((await world.row("employees", employee))["employment_degree"]) == 80
    assert await world.count("audit_log", bypasses) == 1
    sql = f"SELECT concat_ws(' ', user_id, record_id, actor_type, actor_label) FROM audit_log WHERE company_id = :c AND {bypasses}"
    assert await scalars(world.session, sql, c=world.company) == [f"{world.tenant.user_id} {employee} mcp_oauth Agent"]

  async def test_creates_one_from_what_staging_encrypted(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    create = Calls({"ok": True, "data": {"employee_id": "e1", "row": {"bank_account_number": "1"}}})
    monkeypatch.setattr(salary, "create_employee", create)
    staged = {"first_name": "Anna", "personnummer_encrypted": "a1b2"}
    assert await world.done("create_employee", staged) == {"employee_id": "e1"}
    assert (create.seen[0][1]["staged"], create.seen[0][1]["user_id"]) == (staged, world.tenant.user_id)
    monkeypatch.setattr(salary, "create_employee", Calls({"ok": False, "code": "EMPLOYEE_DUPLICATE_PERSONNUMMER"}))
    assert (await world.approve("create_employee", staged)).row["status"] == "rejected"


class TestAbsence:
  async def test_registers_and_deletes_a_range(self, world: CommitWorld, employee: UUID) -> None:
    span = {"employee_id": str(employee), "from": "2026-06-01", "to": "2026-06-07", "absence_type": "sick"}
    data = await world.done("register_absence", {**span, "hours_per_day": 8, "notes": "Feber"})
    assert data == {**span, "day_count": 5}
    assert await world.done("delete_absence", span) == {**span, "deleted_count": 5}

  async def test_refuses_missing_params_and_an_unknown_employee(self, world: CommitWorld) -> None:
    span = {"employee_id": MISSING, "from": "2026-06-01", "to": "2026-06-02"}
    assert (await world.approve("register_absence", span)).refusal == (400, None, "rejected")
    assert (await world.approve("delete_absence", {"from": "2026-06-01"})).refusal == (400, None, "rejected")
    for operation_type in ("register_absence", "delete_absence"):
      approved = await world.approve(operation_type, {**span, "absence_type": "sick"})
      assert (approved.result["http_status"], bool(approved.result["code"]), approved.row["status"]) == (404, True, "rejected")

  async def test_dates_a_calculated_run_has_read_name_the_run(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = {"ok": False, "code": "SALARY_REGISTER_DATES_LOCKED_BY_RUN", "details": {"runs": []}}
    monkeypatch.setattr(salary, "upsert_absence_range", Calls(lock))
    monkeypatch.setattr(salary, "register_refusal_message_sv", Calls("Lönekörningen juni (run-1) har läst dagarna.").sync)
    span = {"employee_id": MISSING, "from": "2026-06-01", "to": "2026-06-02", "absence_type": "sick"}
    approved = await world.approve("register_absence", span)
    assert approved.refusal == (409, "SALARY_REGISTER_DATES_LOCKED_BY_RUN", "rejected")
    assert approved.result["error"] == "Lönekörningen juni (run-1) har läst dagarna."

  async def test_more_than_24_hours_on_a_day_is_a_conflict(self, world: CommitWorld, employee: UUID) -> None:
    span = {"employee_id": str(employee), "from": "2026-06-01", "to": "2026-06-01"}
    await world.done("register_absence", {**span, "absence_type": "sick", "hours_per_day": 16})
    approved = await world.approve("register_absence", {**span, "absence_type": "vab", "hours_per_day": 16})
    assert (approved.result["status"], approved.refusal[0::2]) == ("rejected", (409, "rejected"))
    assert await scalars(world.session, "SELECT count(*) FROM salary_absence_days WHERE employee_id = :e", e=employee) == [1]

  @pytest.mark.parametrize(
    ("operation_type", "event", "raised", "code"),
    [
      ("register_absence", "INSERT", "RAISE insufficient_privilege USING MESSAGE = 'row-level security: salary_absence';", "DB_PERMISSION_DENIED"),
      ("delete_absence", "DELETE", "RAISE query_canceled USING MESSAGE = 'statement timeout: salary_absence';", "INTERNAL_ERROR"),
    ],
  )
  async def test_a_database_failure_is_logged_and_only_its_code_is_stored(
    self, world: CommitWorld, employee: UUID, operation_type: str, event: str, raised: str, code: str
  ) -> None:
    span = {"employee_id": str(employee), "from": "2026-06-01", "to": "2026-06-02", "absence_type": "sick"}
    await world.done("register_absence", {**span, "to": "2026-06-01"})
    await before(world, event, "salary_absence_days", raised)
    with capture_logs() as records:
      approved = await world.approve(operation_type, {**span, "from": "2026-06-02"} if event == "INSERT" else span)
    stored = approved.row["result_data"]
    assert (approved.result["status"], approved.result["code"], stored["error_code"], stored["http_status"]) == ("failed", code, code, 500)
    assert "salary_absence" not in json.dumps([stored, approved.result], default=str)
    assert "salary_absence" in str(records)
    assert await scalars(world.session, "SELECT count(*) FROM salary_absence_days WHERE employee_id = :e", e=employee) == [1]


class TestBookRun:
  PARAMS = {"salary_run_id": MISSING}

  async def approve(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, answer: Any, **params: Any) -> Any:
    self.book = Calls(answer)
    monkeypatch.setattr(salary, "advance_and_book_salary_run", self.book)
    return await world.approve("book_salary_run", {**self.PARAMS, **params})

  async def test_books_and_passes_only_a_staged_confirmation(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    run = {"status": "booked", "period_year": 2026, "period_month": 6}
    answer = {"ok": True, "data": {"run": run, "entryIds": ["je-1", "je-2"], "nollkorning": False, "warnings": []}}
    for value, confirmed in ((None, False), ("true", False), (True, True)):
      approved = await self.approve(world, monkeypatch, answer, confirm_payment_date_ahead=value)
      assert self.book.seen[0][1]["confirm_payment_date_ahead"] is confirmed
      assert (approved.data["status"], approved.data["period"], approved.data["journal_entry_ids"]) == ("booked", "2026-06", ["je-1", "je-2"])

  async def test_a_booking_in_progress_keeps_the_operation(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    approved = await self.approve(world, monkeypatch, {"ok": False, "code": "SALARY_RUN_BOOKING_IN_PROGRESS"})
    assert approved.refusal == (409, "SALARY_RUN_BOOKING_IN_PROGRESS", "pending")

  async def test_says_who_lacks_a_calculation(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = {"ok": False, "code": "SALARY_RUN_NOT_CALCULATED", "details": {"employees": ["Anna", "Bo"]}}
    approved = await self.approve(world, monkeypatch, refusal)
    assert (approved.result["error"].endswith("Saknar beräkning: Anna, Bo"), approved.row["status"]) == (True, "rejected")

  async def test_verifikat_of_another_calculation_must_be_reversed_first(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    approved = await self.approve(world, monkeypatch, SalaryRunPartiallyBookedError([{"id": "je-1", "voucher_series": "A", "voucher_number": 12}]))
    assert (approved.result["http_status"], bool(approved.result["code"]), approved.row["status"]) == (409, True, "rejected")

  async def test_an_unknown_run(self, world: CommitWorld) -> None:
    assert (await world.approve("book_salary_run", self.PARAMS)).refusal[0::2] == (404, "rejected")
    assert (await world.approve("book_salary_run", {})).refusal == (400, None, "rejected")


class TestAgi:
  async def test_says_what_is_missing_and_where_to_fill_it_in(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    details = {"message": "Telefon saknas", "missing_fields": ["phone"]}
    monkeypatch.setattr(salary, "generate_agi_declaration", Calls(AgiDeclarationResult(ok=False, code="AGI_INCOMPLETE_DATA", status=400, details=details)))
    approved = await world.approve("generate_agi", {"salary_run_id": MISSING})
    assert approved.refusal == (400, "AGI_INCOMPLETE_DATA", "rejected")
    assert "AGI_INCOMPLETE_DATA: Telefon saknas Telefon och e-post sätts med gnubok_update_company_settings" in approved.result["error"]
    assert approved.result["data"] == {"missing_fields": ["phone"]}

  async def test_a_bare_code_stays_readable(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(salary, "generate_agi_declaration", Calls(AgiDeclarationResult(ok=False, code="AGI_RUN_NOT_BOOKED", status=409)))
    approved = await world.approve("generate_agi", {"salary_run_id": MISSING})
    assert approved.result["error"] == "AGI-generering misslyckades: AGI_RUN_NOT_BOOKED"
    assert (await world.approve("generate_agi", {})).refusal == (400, None, "rejected")


class TestOpeningBalancesAndVacationYear:
  async def test_sets_the_opening_balances(self, world: CommitWorld, employee: UUID) -> None:
    item = {"employee_id": str(employee), "cutover_date": "2026-06-01", "ytd_gross": 100000, "ytd_tax": 30000}
    data = await world.done("set_employee_opening_balances", {"items": [item]})
    assert (data["employee_count"], len(data["employee_opening_balances_ids"])) == (1, 1)
    sql = "SELECT count(*) FROM employee_opening_balances WHERE employee_id = :e"
    assert await scalars(world.session, sql, e=employee) == [1]
    for items in (None, [], [{"employee_id": "nej"}]):
      assert (await world.approve("set_employee_opening_balances", {"items": items})).refusal == (400, None, "rejected")

  async def test_closes_the_vacation_year_with_the_adjustment_unless_told_not_to(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    report = {"rows": [{}, {}], "sek": {"drift_2920": 120}}
    close = Calls({"ok": True, "data": {"report": report, "closure_id": "vc-1", "adjustment_entry_id": "je-1"}})
    monkeypatch.setattr(salary, "close_vacation_year", close)
    data = await world.done("vacation_year_close", {"vacation_year_start": "2025-04-01"})
    assert (data["employee_count"], data["drift_2920"], data["adjustment_entry_id"]) == (2, 120, "je-1")
    await world.done("vacation_year_close", {"vacation_year_start": "2025-04-01", "book_adjustment": False})
    assert [call[1]["book_adjustment"] for call in close.seen] == [True, False]
    assert (await world.approve("vacation_year_close", {})).refusal == (400, None, "rejected")

  async def test_a_vacation_year_closed_already_is_a_conflict(self, world: CommitWorld) -> None:
    await world.settings(salary_vacation_year_basis="calendar")
    year = {"period_start": date(2025, 1, 1), "period_end": date(2025, 12, 31), "name": "2025"}
    await insert_fiscal_period(world.session, world.tenant.user_id, world.company, **year)
    first = await world.approve("vacation_year_close", {"vacation_year_start": "2025-01-01"})
    assert first.result["status"] == "committed", first.result
    replay = await world.approve("vacation_year_close", {"vacation_year_start": "2025-01-01"})
    assert replay.refusal[0::2] == (409, "rejected")


class TestMileage:
  TRIP = {
    "trip_date": "2026-06-01",
    "from_location": "Kontoret",
    "to_location": "Kunden",
    "purpose": "Möte",
    "vehicle_type": "own_car",
    "distance_km": 100,
  }

  async def test_logs_trips_and_books_the_staged_ones(self, world: CommitWorld) -> None:
    await world.chart("7331", "2890", "2893", "1930", "2018")
    trip = await world.done("log_mileage_trip", self.TRIP)
    assert (float(trip["distance_km"]), str(trip["trip_date"])) == (100, "2026-06-01")
    period = {"from": "2026-06-01", "to": "2026-06-30", "entry_date": "2026-06-30"}
    stale = await world.approve("book_mileage_period", {**period, "trip_ids": [MISSING]})
    assert (stale.refusal[0::2], "stage it again" in stale.result["error"]) == ((409, "rejected"), True)
    data = await world.done("book_mileage_period", {**period, "trip_ids": [str(trip["mileage_trip_id"])]})
    assert (data["trip_count"], float(data["total_amount"])) == (1, 250)
    assert sum((await world.lines(data["journal_entry_id"])).values()) == 0
    empty = await world.approve("book_mileage_period", period)
    assert empty.refusal == (400, None, "rejected")
