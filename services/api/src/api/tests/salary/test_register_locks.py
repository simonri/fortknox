"""Port of src/lib/salary/__tests__/register-locks.test.ts at f55bc8614 (69 cases): which salary run reads a register
day, whether a write may touch it, and where a late day goes.

The rule: a row is read by the run it is carried to (carried_to_run_id) or else by the run whose deviation window holds
its date. A run in review, approved, paid or booked locks what it reads; draft runs and corrected originals never lock.
A new day on a date a paid, booked or declared run read is a late day: written only with carried_to_run_id naming the
next run that is neither paid nor declared, a draft with the employee on it.

The TS queued Supabase results; here each set of queued results is a `World`: a company with those runs, the
employee's payslips on them and the days already registered. Runs go by the TS's ids ('run-oct'), in the arguments and
in the results. The TS's call assertions are the tables the reads name; the filters are asserted by rows of another
company, employee or type that must not reach the rule. A failed read is a temp view over the table that raises 'boom'.
"""

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Self
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.salary.register_locks import REGISTER_LOCKING_RUN_STATUSES, check_register_range_delete, plan_register_upsert, register_refusal_message_sv
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee
from api.tests.salary.engine_support import matches
from api.tests.salary.owner_fakes import is_swedish_holiday_iso
from api.tests.tenancy.conftest import make_company
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

LOCKED = "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
LATE_REFUSED = "SALARY_REGISTER_LATE_DAY_REFUSED"
BOOM = {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": "boom"}}
FILED_AT = datetime(2026, 12, 8, 10, tzinfo=UTC)

type RunSpec = dict[str, Any]


def _run(run_id: str, status: str, month: int, window: tuple[str, str] | None = None) -> RunSpec:
  start, end = (date.fromisoformat(day) for day in window) if window else (None, None)
  return {"id": run_id, "status": status, "period_month": month, "deviation_period_start": start, "deviation_period_end": end}


# September pay month, calculated, created before the window columns existed.
REVIEW_LEGACY_SEPTEMBER = _run("run-sep", "review", 9)
# October pay month, booked, reading September ("previous_month").
BOOKED_OCTOBER_READS_SEPTEMBER = _run("run-oct", "booked", 10, ("2026-09-01", "2026-09-30"))
# October, booked, reading October.
BOOKED_OCTOBER = _run("run-oct", "booked", 10, ("2026-10-01", "2026-10-31"))
# November, a draft, reading November: the next run after October.
DRAFT_NOVEMBER = _run("run-nov", "draft", 11, ("2026-11-01", "2026-11-30"))
# November, booked, reading November: the run after a switch from previous_month to same_month.
BOOKED_NOVEMBER = {**DRAFT_NOVEMBER, "status": "booked"}
CORRECTED_NOVEMBER = {**DRAFT_NOVEMBER, "status": "corrected"}
NOVEMBER_CORRECTION = {**DRAFT_NOVEMBER, "id": "run-nov-correction", "corrects_run_id": "run-nov"}
DRAFT_DECEMBER = _run("run-dec", "draft", 12, ("2026-12-01", "2026-12-31"))
# September, a draft: earlier than the October days.
DRAFT_SEPTEMBER = _run("run-sep-draft", "draft", 9, ("2026-09-01", "2026-09-30"))

UNDER_CORRECTION = [BOOKED_OCTOBER, CORRECTED_NOVEMBER, NOVEMBER_CORRECTION, DRAFT_DECEMBER]
CORRECTION_CHAIN = [
  CORRECTED_NOVEMBER,
  {**CORRECTED_NOVEMBER, "id": "run-nov-c1", "corrects_run_id": "run-nov"},
  {**DRAFT_NOVEMBER, "id": "run-nov-c2", "corrects_run_id": "run-nov-c1"},
  DRAFT_DECEMBER,
]
DECEMBER_REF = {"salary_run_id": "run-dec", "status": "draft", "period_year": 2026, "period_month": 12}
NOVEMBER_REF = {"salary_run_id": "run-nov", "status": "draft", "period_year": 2026, "period_month": 11}

_REGISTERS = {"absence": ("salary_absence_days", "absence_date"), "worked": ("salary_worked_days", "work_date")}


async def fail_reads(session: AsyncSession, table: str, message: str = "boom") -> None:
  """Every read of `table` raises `message` (Accounted's queued `{ data: null, error: { message } }`): a temp view of
  the same name, found first on the search path, over a function that raises."""
  await session.execute(
    text(f"CREATE FUNCTION pg_temp.fail_{table}() RETURNS SETOF public.{table} LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}'; END $$")
  )
  await session.execute(text(f"CREATE TEMP VIEW {table} AS SELECT * FROM pg_temp.fail_{table}()"))


@asynccontextmanager
async def reads(session: AsyncSession) -> AsyncIterator[list[str]]:
  """The table each query of the block reads, in order (the TS's `fromCalls`)."""
  tables: list[str] = []
  engine = session.get_bind().engine

  def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
    if found := re.search(r"\bFROM (\w+)", statement):
      tables.append(found.group(1))

  event.listen(engine, "before_cursor_execute", record)
  try:
    yield tables
  finally:
    event.remove(engine, "before_cursor_execute", record)


@dataclass(slots=True)
class World:
  """A company with the given runs, an employee paid by some of them, and the days already registered."""

  session: AsyncSession
  user: User
  company: UUID
  employee: UUID
  runs: dict[str, UUID]
  slips: dict[str, UUID]

  @classmethod
  async def make(
    cls,
    session: AsyncSession,
    user: User,
    runs: list[RunSpec],
    *,
    paid: dict[str, str] | list[str] | None = None,
    employee_type: str = "monthly",
    policy: str = "{}",
  ) -> Self:
    """`paid`: the runs with the employee's payslip, with its pay type when it is not monthly."""
    company = await make_company(session, user)
    await session.execute(
      text(
        "INSERT INTO company_settings (user_id, company_id, company_name, salary_calculation_policy) VALUES (:u, :c, 'Acme AB', CAST(:p AS jsonb)) "
        + "ON CONFLICT (company_id) DO UPDATE SET salary_calculation_policy = EXCLUDED.salary_calculation_policy"
      ),
      {"u": user.id, "c": company, "p": policy},
    )
    employee = await insert_employee(session, company, user.id, salary_type=employee_type)
    world = cls(session, user, company, employee, {}, {})
    for spec in runs:
      values = {**spec}
      run_id, corrects = values.pop("id"), values.pop("corrects_run_id", None)
      if corrects:
        values |= {"corrects_run_id": world.runs[corrects], "is_correction": True}
      world.runs[run_id] = await insert_run(session, company, user.id, **values)
    slips = paid if isinstance(paid, dict) else dict.fromkeys(paid or [], "monthly")
    for run_id, salary_type in slips.items():
      world.slips[run_id] = await insert_run_employee(session, company, world.runs[run_id], employee, salary_type=salary_type)
    return world

  async def register(self, day: str, carried_to: str | None = None, *, kind: str = "absence", absence_type: str = "parental") -> None:
    table, column = _REGISTERS[kind]
    values: dict[str, Any] = {
      "company_id": self.company,
      "employee_id": self.employee,
      column: date.fromisoformat(day),
      "carried_to_run_id": self.runs[carried_to] if carried_to else None,
    }
    await insert_row(self.session, table, values | ({"absence_type": absence_type} if kind == "absence" else {}))

  def named(self, value: Any) -> Any:
    """The result with run ids as the TS names them."""
    names = {str(run_id): name for name, run_id in self.runs.items()}
    if isinstance(value, dict):
      return {k: self.named(v) for k, v in value.items()}
    if isinstance(value, list):
      return [self.named(v) for v in value]
    return names.get(value, value) if isinstance(value, str) else value

  async def upsert(self, dates: list[str], *, carried_to: str | None = None, kind: str = "absence", absence_type: str = "parental") -> dict[str, Any]:
    """plan_register_upsert's answer, its plan as `carried_to` and `readers` beside `ok`."""
    result = await plan_register_upsert(
      self.session,
      self.company,
      kind=kind,  # type: ignore[arg-type]
      employee_id=str(self.employee),
      dates=dates,
      absence_type=absence_type if kind == "absence" else None,
      carried_to_run_id=str(self.runs.get(carried_to, UUID(int=0))) if carried_to else None,
    )
    if not result["ok"]:
      return self.named(result)
    return {"ok": True, "carried_to": self.named(result["plan"].carried_to), "readers": self.named(result["plan"].carried_reader_run_ids)}

  async def delete(self, from_: str, to: str, kind: str = "absence") -> dict[str, Any]:
    return self.named(
      await check_register_range_delete(self.session, self.company, kind=kind, employee_id=str(self.employee), from_=from_, to=to)  # type: ignore[arg-type]
    )


def carried(result: dict[str, Any], expected: dict[str, str | None]) -> bool:
  return result["ok"] and result["carried_to"] == expected


def refused(result: dict[str, Any], code: str = LOCKED, **details: Any) -> bool:
  return matches(result, {"ok": False, "code": code, "details": details})


@pytest.mark.asyncio
class TestPlanRegisterUpsertTheWindowLocks:
  async def test_never_queries_for_an_empty_date_list(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [REVIEW_LEGACY_SEPTEMBER])
    async with reads(session) as tables:
      assert await world.upsert([]) == {"ok": True, "carried_to": {}, "readers": []}
    assert tables == []

  async def test_reads_every_run_of_the_company_and_the_days_already_registered_on_the_key(self, session: AsyncSession, user: User) -> None:
    assert REGISTER_LOCKING_RUN_STATUSES == ("review", "approved", "paid", "booked")
    await World.make(session, user, [REVIEW_LEGACY_SEPTEMBER])  # another company's run
    world = await World.make(session, user, [DRAFT_NOVEMBER])
    await world.register("2026-09-15", "run-nov", absence_type="vab")
    await world.register("2026-09-16", "run-nov")
    colleague = await insert_employee(session, world.company, user.id, personnummer="199001011002")
    await insert_row(
      session,
      "salary_absence_days",
      {
        "company_id": world.company,
        "employee_id": colleague,
        "absence_date": date(2026, 9, 15),
        "absence_type": "parental",
        "carried_to_run_id": world.runs["run-nov"],
      },
    )
    async with reads(session) as tables:
      assert carried(await world.upsert(["2026-09-15"]), {"2026-09-15": None})
    assert tables == ["salary_runs", "salary_absence_days"]
    assert carried(await world.upsert(["2026-09-15"], absence_type="vab"), {"2026-09-15": "run-nov"})

  async def test_writes_a_day_no_locking_run_reads_plainly_draft_runs_included(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [{**REVIEW_LEGACY_SEPTEMBER, "status": "draft"}])
    assert carried(await world.upsert(["2026-09-15", "2026-09-16"]), {"2026-09-15": None, "2026-09-16": None})

  async def test_a_review_run_with_a_legacy_null_window_locks_its_pay_month_revert_it(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [REVIEW_LEGACY_SEPTEMBER])
    assert await world.upsert(["2026-08-31", "2026-09-01", "2026-09-30", "2026-10-01"]) == {
      "ok": False,
      "code": LOCKED,
      "details": {
        "salary_run_id": "run-sep",
        "status": "review",
        "period_year": 2026,
        "period_month": 9,
        "deviation_period_start": "2026-09-01",
        "deviation_period_end": "2026-09-30",
        "locked_dates": ["2026-09-01", "2026-09-30"],
        "settled": False,
        "reason": "run_not_settled",
      },
    }

  async def test_a_booked_run_with_a_stored_previous_month_window_holds_those_dates_and_not_its_pay_month(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER_READS_SEPTEMBER])
    september = await world.upsert(["2026-09-10", "2026-10-10"])
    assert refused(september, salary_run_id="run-oct", locked_dates=["2026-09-10"], reason="late_day_needs_later_run")

  async def test_a_later_run_named_does_not_let_a_day_past_a_run_in_review_that_run_is_reverted(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [REVIEW_LEGACY_SEPTEMBER, DRAFT_NOVEMBER])
    assert refused(await world.upsert(["2026-09-15"], carried_to="run-nov"), reason="run_not_settled", salary_run_id="run-sep")

  async def test_a_corrected_original_makes_a_new_day_in_its_window_late_the_days_already_there_are_its_corrections(
    self, session: AsyncSession, user: User
  ) -> None:
    original = {**REVIEW_LEGACY_SEPTEMBER, "id": "run-sep-original", "status": "corrected"}
    correction = {**REVIEW_LEGACY_SEPTEMBER, "id": "run-sep-correction", "corrects_run_id": "run-sep-original"}
    world = await World.make(session, user, [original, correction], paid=["run-sep-original"])
    new_day = await world.upsert(["2026-09-15"])
    assert refused(new_day, salary_run_id="run-sep-original", status="corrected", settled=True, reason="late_day_needs_later_run")

    await world.register("2026-09-15")
    assert refused(await world.upsert(["2026-09-15"]), salary_run_id="run-sep-correction", reason="run_not_settled")

    only_original = await World.make(session, user, [original], paid=["run-sep-original"])
    assert refused(await only_original.upsert(["2026-09-15"]), reason="late_day_needs_later_run")

  async def test_an_employee_the_corrected_original_never_paid_has_a_new_day_in_its_window_read_by_the_correction_as_before(
    self, session: AsyncSession, user: User
  ) -> None:
    draft = await World.make(session, user, [CORRECTED_NOVEMBER, NOVEMBER_CORRECTION, DRAFT_DECEMBER])
    assert carried(await draft.upsert(["2026-11-10"], absence_type="vab"), {"2026-11-10": None})

    review = await World.make(session, user, [CORRECTED_NOVEMBER, {**NOVEMBER_CORRECTION, "status": "review"}, DRAFT_DECEMBER])
    assert refused(await review.upsert(["2026-11-10"], absence_type="vab"), salary_run_id="run-nov-correction", reason="run_not_settled")

  async def test_reads_the_payslips_of_every_version_in_a_chain_of_corrections_and_decides_by_the_last_that_paid(
    self, session: AsyncSession, user: User
  ) -> None:
    world = await World.make(session, user, CORRECTION_CHAIN, paid=["run-nov", "run-nov-c1"])
    assert refused(await world.upsert(["2026-11-10"]), salary_run_id="run-nov-c1", reason="late_day_needs_later_run")

  async def test_counts_an_employee_paid_by_any_version_of_the_period_paid_by_the_original_left_off_the_first_correction(
    self, session: AsyncSession, user: User
  ) -> None:
    world = await World.make(session, user, CORRECTION_CHAIN, paid=["run-nov"])
    assert refused(await world.upsert(["2026-11-10"]), salary_run_id="run-nov", reason="late_day_needs_later_run")

  async def test_surfaces_a_failed_read_of_the_corrected_runs_payslips_as_internal_error(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [CORRECTED_NOVEMBER])
    await fail_reads(session, "salary_run_employees")
    assert await world.upsert(["2026-11-10"]) == BOOM

  async def test_names_the_earliest_run_when_several_read_the_dates(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER_READS_SEPTEMBER, REVIEW_LEGACY_SEPTEMBER])
    assert refused(await world.upsert(["2026-09-15"]), salary_run_id="run-sep")

  async def test_surfaces_a_run_lookup_failure_as_internal_error_instead_of_allowing_the_write(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [])
    await fail_reads(session, "salary_runs")
    assert await world.upsert(["2026-09-15"]) == BOOM

  async def test_surfaces_a_register_lookup_failure_as_internal_error(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [])
    await fail_reads(session, "salary_absence_days")
    assert await world.upsert(["2026-09-15"]) == BOOM


@pytest.mark.asyncio
class TestPlanRegisterUpsertLateDays:
  async def test_refuses_a_new_day_on_a_date_a_booked_run_read_and_names_the_run_it_goes_to(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER, DRAFT_DECEMBER])
    assert await world.upsert(["2026-10-19", "2026-10-20"]) == {
      "ok": False,
      "code": LOCKED,
      "details": {
        "salary_run_id": "run-oct",
        "status": "booked",
        "period_year": 2026,
        "period_month": 10,
        "deviation_period_start": "2026-10-01",
        "deviation_period_end": "2026-10-31",
        "locked_dates": ["2026-10-19", "2026-10-20"],
        "settled": True,
        "reason": "late_day_needs_later_run",
        "later_salary_run": NOVEMBER_REF,
      },
    }

  async def test_a_run_with_its_agi_filed_is_settled_even_before_it_is_paid(self, session: AsyncSession, user: User) -> None:
    filed = {**BOOKED_OCTOBER, "status": "approved", "agi_submitted_at": datetime(2026, 11, 9, 16, 33, 59, tzinfo=UTC)}
    world = await World.make(session, user, [filed, DRAFT_NOVEMBER])
    assert refused(await world.upsert(["2026-10-19"]), settled=True, reason="late_day_needs_later_run")

  async def test_names_no_later_run_when_the_company_has_none_yet(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER])
    assert refused(await world.upsert(["2026-10-19"]), later_salary_run=None)

  async def test_carries_the_late_days_to_the_next_draft_run_with_the_employee_on_it(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid=["run-nov", "run-oct"])
    async with reads(session) as tables:
      result = await world.upsert(["2026-10-19", "2026-10-20", "2026-11-02"], carried_to="run-nov")
    # November's own day is read by November's window: no carry.
    assert carried(result, {"2026-10-19": "run-nov", "2026-10-20": "run-nov", "2026-11-02": None})
    assert result["readers"] == ["run-nov"]
    # One read: the payslips on the runs that could take the days and on the run that read them.
    assert tables == ["salary_runs", "salary_absence_days", "salary_run_employees", "company_settings"]

  async def test_ignores_the_later_run_for_days_that_are_not_late(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [DRAFT_NOVEMBER])
    async with reads(session) as tables:
      assert carried(await world.upsert(["2026-11-02"], carried_to="run-dec"), {"2026-11-02": None})
    assert tables == ["salary_runs", "salary_absence_days"]

  async def test_carries_to_a_correction_draft_named_for_it_while_the_periods_agi_is_not_at_skatteverket(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, UNDER_CORRECTION, paid=["run-oct", "run-nov", "run-nov-correction", "run-dec"])
    await _declare(world, "generated")
    await _agi_deadline(world, is_completed=False)
    # Another month's filed declaration and finished deadline say nothing about November's.
    await _declare(world, "submitted", month=10)
    await _agi_deadline(world, is_completed=True, period="2026-10")
    await _hand_deduction(world)
    result = await world.upsert(["2026-10-19"], carried_to="run-nov-correction")
    assert carried(result, {"2026-10-19": "run-nov-correction"})

    # Never the default: unnamed, the days go to the next ordinary run.
    assert refused(await world.upsert(["2026-10-19"]), later_salary_run={"salary_run_id": "run-dec"})

  @pytest.mark.parametrize("paid_slip", ["no hand-typed line at all", "only a recurring deduction", "a positive correction", "no payslip on the paid run"])
  async def test_refuses_a_correction_draft_when_the_paid_run_it_replaces_has_no_hand_deduction_for_the_employee(
    self, session: AsyncSession, user: User, paid_slip: str
  ) -> None:
    paid = ["run-oct", "run-nov-correction", "run-dec"] + (["run-nov"] if paid_slip != "no payslip on the paid run" else [])
    world = await World.make(session, user, UNDER_CORRECTION, paid=paid)
    if paid_slip == "only a recurring deduction":
      recurring = await insert_row(
        session,
        "employee_recurring_lines",
        {
          "employee_id": world.employee,
          "company_id": world.company,
          "user_id": user.id,
          "item_type": "gross_deduction_other",
          "description": "Avdrag",
          "amount": -500,
          "valid_from": date(2026, 1, 1),
        },
      )
      await insert_line_item(session, world.company, world.slips["run-nov"], item_type="gross_deduction_other", amount=-500, source_recurring_line_id=recurring)
    elif paid_slip == "a positive correction":
      await insert_line_item(session, world.company, world.slips["run-nov"], item_type="correction", amount=500)
    result = await world.upsert(["2026-10-19"], carried_to="run-nov-correction")
    assert refused(result, LATE_REFUSED, reason="correction_without_hand_deduction", later_salary_run={"salary_run_id": "run-dec"})

  async def test_takes_a_negative_korrigering_as_the_hand_typed_line_and_never_late_hours_into_a_correction(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, UNDER_CORRECTION, paid=["run-oct", "run-nov", "run-nov-correction"])
    await insert_line_item(session, world.company, world.slips["run-nov"], item_type="correction", amount=Decimal("-1200.00"))
    vab = await world.upsert(["2026-10-19"], carried_to="run-nov-correction", absence_type="vab")
    assert carried(vab, {"2026-10-19": "run-nov-correction"})

    # Refused before the period is read.
    async with reads(session) as tables:
      hours = await world.upsert(["2026-10-19"], carried_to="run-nov-correction", kind="worked")
    assert refused(hours, LATE_REFUSED, reason="correction_without_hand_deduction")
    assert "agi_declarations" not in tables

  @pytest.mark.parametrize("filed", ["awaits signature", "is filed", "was filed outside the app (deadline done)"])
  async def test_refuses_a_correction_draft_whose_periods_agi_is_at_skatteverket(self, session: AsyncSession, user: User, filed: str) -> None:
    world = await World.make(session, user, UNDER_CORRECTION, paid=["run-oct", "run-nov", "run-nov-correction", "run-dec"])
    await _hand_deduction(world)
    if filed == "was filed outside the app (deadline done)":
      await _agi_deadline(world, is_completed=True)
    else:
      await _declare(world, "pending_signature" if filed == "awaits signature" else "submitted")
    result = await world.upsert(["2026-10-19"], carried_to="run-nov-correction")
    assert refused(result, LATE_REFUSED, reason="correction_period_filed", later_salary_run={"salary_run_id": "run-dec"})

  @pytest.mark.parametrize(
    ("reason", "runs", "target"),
    [
      ("not_found", [BOOKED_OCTOBER, DRAFT_NOVEMBER], "run-missing"),
      ("not_draft", [BOOKED_OCTOBER, {**DRAFT_NOVEMBER, "status": "review"}], "run-nov"),
      ("not_later", [BOOKED_OCTOBER, DRAFT_SEPTEMBER], "run-sep-draft"),
      ("not_next", [BOOKED_OCTOBER, DRAFT_NOVEMBER, DRAFT_DECEMBER], "run-dec"),
    ],
  )
  async def test_refuses_a_later_run_that_cannot_take_the_days(self, session: AsyncSession, user: User, reason: str, runs: list[RunSpec], target: str) -> None:
    world = await World.make(session, user, runs)
    if reason == "not_found":
      world.runs[target] = uuid4()
    result = await world.upsert(["2026-10-19"], carried_to=target)
    assert refused(result, LATE_REFUSED, carried_to_run_id=target, reason=reason, late_dates=["2026-10-19"])
    if reason == "not_next":
      assert result["details"]["later_salary_run"] == NOVEMBER_REF

  async def test_a_correction_of_a_declared_run_takes_no_late_day_its_agi_is_a_rattelse_so_the_day_goes_to_the_next_run(
    self, session: AsyncSession, user: User
  ) -> None:
    declared = [BOOKED_OCTOBER, {**CORRECTED_NOVEMBER, "agi_submitted_at": FILED_AT}, NOVEMBER_CORRECTION, DRAFT_DECEMBER]
    world = await World.make(session, user, declared, paid=["run-oct", "run-nov-correction", "run-dec"])
    unnamed = await world.upsert(["2026-10-19"])
    assert refused(unnamed, salary_run_id="run-oct", reason="late_day_needs_later_run", later_salary_run=DECEMBER_REF)

    # The receipt on the corrected run settles it without a query.
    async with reads(session) as tables:
      to_correction = await world.upsert(["2026-10-19"], carried_to="run-nov-correction")
    assert refused(to_correction, LATE_REFUSED, reason="correction_period_filed", later_salary_run=DECEMBER_REF)
    assert "agi_declarations" not in tables

    assert carried(await world.upsert(["2026-10-19"], carried_to="run-dec"), {"2026-10-19": "run-dec"})

  async def test_a_correction_chain_is_followed_to_the_receipt_on_its_first_run(self, session: AsyncSession, user: User) -> None:
    first, *rest = CORRECTION_CHAIN
    world = await World.make(session, user, [BOOKED_OCTOBER, {**first, "agi_submitted_at": FILED_AT}, *rest])
    result = await world.upsert(["2026-10-19"], carried_to="run-nov-c2")
    assert refused(result, LATE_REFUSED, reason="correction_period_filed", later_salary_run={"salary_run_id": "run-dec"})

  async def test_a_new_day_in_the_window_of_a_declared_run_under_correction_is_a_late_day_of_the_next_run(self, session: AsyncSession, user: User) -> None:
    runs = [{**CORRECTED_NOVEMBER, "agi_submitted_at": FILED_AT}, NOVEMBER_CORRECTION, DRAFT_DECEMBER]
    world = await World.make(session, user, runs, paid=["run-nov", "run-dec"])
    unnamed = await world.upsert(["2026-11-10"])
    assert unnamed == {
      "ok": False,
      "code": LOCKED,
      "details": {
        "salary_run_id": "run-nov",
        "status": "corrected",
        "period_year": 2026,
        "period_month": 11,
        "deviation_period_start": "2026-11-01",
        "deviation_period_end": "2026-11-30",
        "locked_dates": ["2026-11-10"],
        "settled": True,
        "reason": "late_day_needs_later_run",
        "later_salary_run": DECEMBER_REF,
      },
    }
    assert "lönekörning 2026-11 (rättad)" in (register_refusal_message_sv(LOCKED, unnamed["details"], "dashboard") or "")

    assert carried(await world.upsert(["2026-11-10"], carried_to="run-dec"), {"2026-11-10": "run-dec"})

    # A day already registered there stays the correction's to rework.
    await world.register("2026-11-10")
    assert carried(await world.upsert(["2026-11-10"]), {"2026-11-10": None})

  async def test_a_new_day_in_the_window_of_a_corrected_run_not_yet_declared_is_late_too_its_pay_went_out(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [CORRECTED_NOVEMBER, NOVEMBER_CORRECTION, DRAFT_DECEMBER], paid=["run-nov"])
    result = await world.upsert(["2026-11-10"])
    assert refused(result, salary_run_id="run-nov", reason="late_day_needs_later_run", later_salary_run={"salary_run_id": "run-dec"})

    # Named, its own correction does not come after the day.
    assert refused(await world.upsert(["2026-11-10"], carried_to="run-nov-correction"), LATE_REFUSED, reason="not_later")

  @pytest.mark.parametrize(
    "november",
    [
      pytest.param(BOOKED_NOVEMBER, id="booked"),
      pytest.param({**DRAFT_NOVEMBER, "status": "paid"}, id="paid"),
      pytest.param({**DRAFT_NOVEMBER, "status": "approved", "agi_submitted_at": FILED_AT}, id="declared"),
      pytest.param(CORRECTED_NOVEMBER, id="corrected"),
    ],
  )
  async def test_a_named_run_that_is_settled_answers_not_next_with_the_run_that_takes_the_days(
    self, session: AsyncSession, user: User, november: RunSpec
  ) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, november, DRAFT_DECEMBER])
    result = await world.upsert(["2026-10-19"], carried_to="run-nov")
    assert refused(result, LATE_REFUSED, reason="not_next", later_salary_run={"salary_run_id": "run-dec"})

  @pytest.mark.parametrize("absence_type", ["vab", "parental"])
  async def test_refuses_a_late_day_of_an_hourly_employee(self, session: AsyncSession, user: User, absence_type: str) -> None:
    # The draft's payslip still says monthly: the employee's own pay type decides.
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid={"run-nov": "monthly", "run-oct": "hourly"}, employee_type="hourly")
    async with reads(session) as tables:
      result = await world.upsert(["2026-10-19"], carried_to="run-nov", absence_type=absence_type)
    assert refused(result, LATE_REFUSED, reason="hourly_pay")
    assert "company_settings" not in tables

  async def test_takes_an_hourly_employees_late_sick_day_and_hours_sjuklon_and_timlon_are_owed(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid={"run-nov": "hourly", "run-oct": "hourly"}, employee_type="hourly")
    assert carried(await world.upsert(["2026-10-19"], carried_to="run-nov", absence_type="sick"), {"2026-10-19": "run-nov"})
    assert carried(await world.upsert(["2026-10-19"], carried_to="run-nov", kind="worked"), {"2026-10-19": "run-nov"})

  @pytest.mark.parametrize(
    ("then", "now", "absence_type"),
    [
      pytest.param("monthly", "hourly", "sick", id="monthly then, hourly now: sjuklön on top of a full salary"),
      pytest.param("hourly", "monthly", "vab", id="hourly then, monthly now: a deduction from hours never paid"),
      pytest.param("monthly", "hourly", None, id="monthly then, hourly now: hours the salary already paid"),
    ],
  )
  async def test_refuses_a_late_day_priced_under_another_pay_type_than_its_period_paid(
    self, session: AsyncSession, user: User, then: str, now: str, absence_type: str | None
  ) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid={"run-nov": now, "run-oct": then}, employee_type=now)
    kind: dict[str, Any] = {"absence_type": absence_type} if absence_type else {"kind": "worked"}
    result = await world.upsert(["2026-10-19"], carried_to="run-nov", **kind)
    october = {"salary_run_id": "run-oct", "status": "booked", "period_year": 2026, "period_month": 10}
    assert refused(result, LATE_REFUSED, reason="pay_type_changed", period_salary_run=october)

  async def test_refuses_late_absence_from_a_period_that_paid_the_employee_nothing_and_takes_the_hours_worked_then(
    self, session: AsyncSession, user: User
  ) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid=["run-nov"])
    absent = await world.upsert(["2026-10-19"], carried_to="run-nov")
    assert refused(absent, LATE_REFUSED, reason="not_paid_then", period_salary_run={"salary_run_id": "run-oct"})
    assert carried(await world.upsert(["2026-10-19"], carried_to="run-nov", kind="worked"), {"2026-10-19": "run-nov"})

  async def test_surfaces_a_failed_read_of_the_payslips_as_internal_error(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER])
    await fail_reads(session, "salary_run_employees")
    assert await world.upsert(["2026-10-19"], carried_to="run-nov") == BOOM

  async def test_skips_a_run_without_the_employee_and_a_run_past_draft_for_the_first_draft_that_pays_the_employee(
    self, session: AsyncSession, user: User
  ) -> None:
    # The TS has two ordinary November runs; the schema's one-run-per-period index would refuse the second.
    await session.execute(text("DROP INDEX idx_salary_runs_period_unique"))
    extra = {**DRAFT_NOVEMBER, "id": "run-nov-extra"}
    runs = [BOOKED_OCTOBER, {**DRAFT_NOVEMBER, "status": "approved"}, extra, DRAFT_DECEMBER]
    # November (approved) and December pay the employee; the extra November draft does not.
    world = await World.make(session, user, runs, paid=["run-oct", "run-nov", "run-dec"])
    assert refused(await world.upsert(["2026-10-19"]), later_salary_run={"salary_run_id": "run-dec"})
    assert carried(await world.upsert(["2026-10-19"], carried_to="run-dec"), {"2026-10-19": "run-dec"})
    to_extra = await world.upsert(["2026-10-19"], carried_to="run-nov-extra")
    assert refused(to_extra, LATE_REFUSED, reason="not_next", later_salary_run={"salary_run_id": "run-dec"})

  async def test_without_a_draft_that_pays_the_employee_names_the_run_to_revert_then_the_draft_to_add_them_to(self, session: AsyncSession, user: User) -> None:
    to_revert = await World.make(session, user, [BOOKED_OCTOBER, {**DRAFT_NOVEMBER, "status": "review"}, DRAFT_DECEMBER], paid=["run-nov"])
    assert refused(await to_revert.upsert(["2026-10-19"]), later_salary_run={"salary_run_id": "run-nov", "status": "review"})

    to_add = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER, DRAFT_DECEMBER])
    assert refused(await to_add.upsert(["2026-10-19"]), later_salary_run={"salary_run_id": "run-nov"})

  async def test_a_booked_november_does_not_hold_the_day_back_it_goes_to_the_first_run_not_yet_paid(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, BOOKED_NOVEMBER, DRAFT_DECEMBER], paid=["run-dec", "run-oct"])
    assert carried(await world.upsert(["2026-10-19"], carried_to="run-dec"), {"2026-10-19": "run-dec"})

  async def test_refuses_a_later_run_without_the_employee_on_it(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid=["run-oct"])
    assert refused(await world.upsert(["2026-10-19"], carried_to="run-nov"), LATE_REFUSED, reason="employee_not_on_run")

  async def test_refuses_a_late_parental_day_when_the_company_prices_long_leave_per_calendar_day(self, session: AsyncSession, user: User) -> None:
    policy = '{"long_leave": "calendar_after_five_workdays"}'
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid=["run-nov", "run-oct"], policy=policy)
    assert refused(await world.upsert(["2026-10-19"], carried_to="run-nov"), LATE_REFUSED, reason="calendar_long_leave")

  async def test_a_late_vab_day_and_late_worked_hours_never_read_the_calculation_policy(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER], paid=["run-nov", "run-oct"])
    async with reads(session) as tables:
      assert (await world.upsert(["2026-10-19"], carried_to="run-nov", absence_type="vab"))["ok"]
      assert (await world.upsert(["2026-10-19"], carried_to="run-nov", kind="worked"))["ok"]
    assert "company_settings" not in tables
    assert "salary_worked_days" in tables


async def _declare(world: World, status: str, month: int = 11) -> None:
  values = {"company_id": world.company, "user_id": world.user.id, "period_year": 2026, "period_month": month, "xml_content": "<x/>", "status": status}
  await world.session.execute(
    text(f"INSERT INTO agi_declarations ({', '.join(values)}, individuppgifter) VALUES ({', '.join(':' + c for c in values)}, '[]')"), values
  )


async def _agi_deadline(world: World, *, is_completed: bool, period: str = "2026-11") -> None:
  await insert_row(
    world.session,
    "deadlines",
    {
      "company_id": world.company,
      "user_id": world.user.id,
      "title": "AGI",
      "due_date": date(2026, 12, 12),
      "deadline_type": "tax",
      "tax_deadline_type": "arbetsgivardeklaration",
      "tax_period": period,
      "is_completed": is_completed,
    },
  )


async def _hand_deduction(world: World) -> None:
  """The paid November's payslip carries a deduction typed by hand: what a correction may replace."""
  await insert_line_item(world.session, world.company, world.slips["run-nov"], item_type="gross_deduction_other", amount=-6000)


GAP_RUNS = [BOOKED_OCTOBER_READS_SEPTEMBER, BOOKED_NOVEMBER, DRAFT_DECEMBER]
LEFT_OFF_BY_CORRECTION = [
  {**BOOKED_OCTOBER_READS_SEPTEMBER, "status": "corrected"},
  {**BOOKED_OCTOBER_READS_SEPTEMBER, "id": "run-oct-c1", "corrects_run_id": "run-oct"},
  BOOKED_NOVEMBER,
  DRAFT_DECEMBER,
]


@pytest.mark.asyncio
class TestPlanRegisterUpsertDaysBetweenTwoWindows:
  async def test_a_day_no_window_read_behind_a_booked_run_is_a_late_day_of_the_next_run_october_between_september_and_november(
    self, session: AsyncSession, user: User
  ) -> None:
    days = ["2026-10-19", "2026-10-20", "2026-10-21"]
    world = await World.make(session, user, GAP_RUNS, paid=["run-dec", "run-oct"])
    # October's pay went out in full: the days belong to its period.
    assert refused(
      await world.upsert(days, absence_type="vab"),
      salary_run_id="run-oct",
      locked_dates=days,
      settled=True,
      reason="late_day_needs_later_run",
      later_salary_run=DECEMBER_REF,
    )
    result = await world.upsert(days, absence_type="vab", carried_to="run-dec")
    assert carried(result, dict.fromkeys(days, "run-dec"))
    assert result["readers"] == ["run-dec"]

  async def test_leaves_an_hourly_employees_absence_between_the_windows_as_before(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, GAP_RUNS, paid={"run-dec": "hourly", "run-oct": "hourly"}, employee_type="hourly")
    assert carried(await world.upsert(["2026-10-19"], absence_type="vab"), {"2026-10-19": None})

  async def test_leaves_hours_worked_between_the_windows_as_before(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, GAP_RUNS, paid=["run-dec", "run-oct"])
    async with reads(session) as tables:
      assert carried(await world.upsert(["2026-10-19"], kind="worked", carried_to="run-dec"), {"2026-10-19": None})
    assert "salary_run_employees" not in tables

  async def test_leaves_absence_between_the_windows_as_before_when_october_paid_the_employee_nothing(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, GAP_RUNS, paid=["run-dec"])
    assert carried(await world.upsert(["2026-10-19"], absence_type="vab", carried_to="run-dec"), {"2026-10-19": None})

  async def test_carries_a_day_registered_between_the_windows_before_november_settled_when_the_later_run_is_named(
    self, session: AsyncSession, user: User
  ) -> None:
    world = await World.make(session, user, GAP_RUNS, paid=["run-dec", "run-oct"])
    await world.register("2026-10-19", absence_type="vab")
    async with reads(session) as tables:
      assert carried(await world.upsert(["2026-10-19"], absence_type="vab"), {"2026-10-19": None})
    assert "salary_run_employees" not in tables
    assert carried(await world.upsert(["2026-10-19"], absence_type="vab", carried_to="run-dec"), {"2026-10-19": "run-dec"})

  async def test_leaves_history_before_a_first_window_that_starts_inside_its_pay_month_free(self, session: AsyncSession, user: User) -> None:
    first_october = _run("run-oct", "booked", 10, ("2026-10-16", "2026-10-31"))
    world = await World.make(session, user, [first_october, BOOKED_NOVEMBER, DRAFT_DECEMBER], paid=["run-dec", "run-oct"])
    assert carried(await world.upsert(["2026-10-05"], absence_type="sick"), {"2026-10-05": None})

  async def test_leaves_a_day_free_that_a_later_run_can_still_read_no_run_after_it_is_paid_or_declared(self, session: AsyncSession, user: User) -> None:
    no_november = await World.make(session, user, [BOOKED_OCTOBER_READS_SEPTEMBER], paid=["run-oct"])
    # A November draft reading November can still be made again to read October.
    draft_november = await World.make(session, user, [BOOKED_OCTOBER_READS_SEPTEMBER, DRAFT_NOVEMBER], paid=["run-oct", "run-nov"])
    async with reads(session) as tables:
      assert carried(await no_november.upsert(["2026-10-19"], absence_type="vab"), {"2026-10-19": None})
      assert carried(await draft_november.upsert(["2026-10-19"], absence_type="vab", carried_to="run-nov"), {"2026-10-19": None})
    assert "salary_run_employees" not in tables

  async def test_leaves_a_day_a_draft_run_s_window_holds_to_that_run_even_behind_a_booked_one(self, session: AsyncSession, user: User) -> None:
    # Not a TS case: _gap_period_run's "no window holds the day".
    november = _run("run-nov", "draft", 11, ("2026-10-01", "2026-11-30"))
    december = {**DRAFT_DECEMBER, "status": "booked"}
    world = await World.make(session, user, [BOOKED_OCTOBER_READS_SEPTEMBER, november, december], paid=["run-oct", "run-nov", "run-dec"])
    assert carried(await world.upsert(["2026-10-19"], absence_type="vab"), {"2026-10-19": None})

  async def test_leaves_a_day_free_in_a_month_the_company_ran_no_payroll_for_a_month_without_a_run_paid_nobody(self, session: AsyncSession, user: User) -> None:
    booked_september = _run("run-sep", "booked", 9, ("2026-09-01", "2026-09-30"))
    world = await World.make(session, user, [booked_september, BOOKED_NOVEMBER, DRAFT_DECEMBER], paid=["run-sep", "run-nov", "run-dec"])
    assert carried(await world.upsert(["2026-10-19"], absence_type="vab", carried_to="run-dec"), {"2026-10-19": None})

  async def test_leaves_history_before_the_first_run_free_sick_days_registered_for_the_lookback(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, GAP_RUNS, paid=["run-oct", "run-nov", "run-dec"])
    assert carried(await world.upsert(["2026-06-10", "2026-08-31"], absence_type="sick"), {"2026-06-10": None, "2026-08-31": None})

  async def test_takes_the_last_version_of_the_month_that_paid_a_corrected_october_under_its_correction(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, LEFT_OFF_BY_CORRECTION, paid=["run-dec", "run-oct-c1"])
    assert carried(await world.upsert(["2026-10-19"], absence_type="vab", carried_to="run-dec"), {"2026-10-19": "run-dec"})

  # A booked correction of the month left the employee off.
  async def test_refuses_the_day_when_the_original_paid_a_monthly_salary_the_correction_paid_nothing_to_deduct_from(
    self, session: AsyncSession, user: User
  ) -> None:
    world = await World.make(session, user, LEFT_OFF_BY_CORRECTION, paid=["run-dec", "run-oct"])
    assert await world.upsert(["2026-10-19"], absence_type="vab", carried_to="run-dec") == {
      "ok": False,
      "code": LATE_REFUSED,
      "details": {
        "carried_to_run_id": "run-dec",
        "reason": "not_paid_then",
        "late_dates": ["2026-10-19"],
        "salary_run": DECEMBER_REF,
        "period_salary_run": {"salary_run_id": "run-oct-c1", "status": "booked", "period_year": 2026, "period_month": 10},
      },
    }

    # Without a later run named the write is refused as a late day, as in a window: never stored unread.
    plain = await world.upsert(["2026-10-19"], absence_type="vab")
    assert refused(plain, salary_run_id="run-oct-c1", reason="late_day_needs_later_run", later_salary_run={"salary_run_id": "run-dec"})

  async def test_leaves_the_day_as_before_when_no_version_of_the_month_paid_the_employee(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, LEFT_OFF_BY_CORRECTION, paid=["run-dec"])
    async with reads(session) as tables:
      assert carried(await world.upsert(["2026-10-19"], absence_type="vab", carried_to="run-dec"), {"2026-10-19": None})
    assert tables.count("salary_run_employees") == 1

  async def test_leaves_the_day_as_before_when_the_original_paid_the_employee_by_the_hour(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, LEFT_OFF_BY_CORRECTION, paid={"run-dec": "hourly", "run-oct": "hourly"}, employee_type="hourly")
    assert carried(await world.upsert(["2026-10-19"], absence_type="vab", carried_to="run-dec"), {"2026-10-19": None})


@pytest.mark.asyncio
class TestPlanRegisterUpsertDaysAlreadyRegistered:
  async def test_does_not_rewrite_a_day_a_booked_run_read_even_with_a_later_run_named(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER])
    await world.register("2026-10-19")
    assert refused(await world.upsert(["2026-10-19"], carried_to="run-nov"), salary_run_id="run-oct", reason="read_by_settled_run", settled=True)

  async def test_keeps_the_carry_of_a_late_day_already_carried_to_a_draft_whatever_window_holds_its_date(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER])
    await world.register("2026-10-19", "run-nov")
    assert await world.upsert(["2026-10-19"]) == {"ok": True, "carried_to": {"2026-10-19": "run-nov"}, "readers": ["run-nov"]}

  @pytest.mark.parametrize(("status", "reason"), [("review", "run_not_settled"), ("booked", "read_by_settled_run")])
  async def test_locks_a_late_day_once_the_run_it_is_carried_to_is_past_draft(self, session: AsyncSession, user: User, status: str, reason: str) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, {**DRAFT_NOVEMBER, "status": status}])
    await world.register("2026-10-19", "run-nov")
    assert refused(await world.upsert(["2026-10-19"]), salary_run_id="run-nov", reason=reason)

  async def test_a_late_day_carried_to_a_corrected_run_is_read_by_its_correction(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, CORRECTED_NOVEMBER, NOVEMBER_CORRECTION])
    await world.register("2026-10-19", "run-nov")
    assert await world.upsert(["2026-10-19"]) == {"ok": True, "carried_to": {"2026-10-19": "run-nov"}, "readers": ["run-nov-correction"]}


@pytest.mark.asyncio
class TestCheckRegisterRangeDelete:
  async def test_a_range_with_nothing_registered_deletes_nothing_and_reads_no_runs(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER])
    async with reads(session) as tables:
      assert await world.delete("2026-10-01", "2026-10-31") == {"ok": True, "carried_reader_run_ids": []}
    assert tables == ["salary_absence_days"]

  async def test_refuses_rows_a_booked_run_read_naming_their_dates(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER])
    await world.register("2026-10-05")
    await world.register("2026-10-06")
    result = await world.delete("2026-10-01", "2026-10-31")
    assert refused(result, salary_run_id="run-oct", locked_dates=["2026-10-05", "2026-10-06"], reason="read_by_settled_run")

  async def test_deletes_a_late_day_carried_to_a_draft_inside_a_booked_window(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, DRAFT_NOVEMBER])
    await world.register("2026-10-19", "run-nov", kind="worked")
    assert await world.delete("2026-10-19", "2026-10-19", "worked") == {"ok": True, "carried_reader_run_ids": ["run-nov"]}

  async def test_refuses_a_late_day_whose_run_is_booked(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER, BOOKED_NOVEMBER])
    await world.register("2026-10-19", "run-nov")
    assert refused(await world.delete("2026-10-19", "2026-10-19"), salary_run_id="run-nov", reason="read_by_settled_run")

  async def test_reads_a_long_range_whole_before_judging_it_a_lock_past_the_first_1_000_rows_still_refuses(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [BOOKED_OCTOBER])
    await session.execute(
      text(
        "INSERT INTO salary_absence_days (company_id, employee_id, absence_date, absence_type) "
        + "SELECT :c, :e, DATE '2020-01-01' + n, 'sick' FROM generate_series(0, 999) n"
      ),
      {"c": world.company, "e": world.employee},
    )
    await world.register("2026-10-05")
    result = await world.delete("2020-01-01", "2026-10-31")
    assert refused(result, salary_run_id="run-oct", locked_dates=["2026-10-05"], reason="read_by_settled_run")

  async def test_passes_a_lookup_failure_through_as_internal_error(self, session: AsyncSession, user: User) -> None:
    world = await World.make(session, user, [])
    await fail_reads(session, "salary_absence_days")
    assert await world.delete("2026-10-01", "2026-10-31") == BOOM


class TestRegisterRefusalMessageSv:
  @pytest.fixture(autouse=True)
  def _holidays(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_if_stubbed(monkeypatch, tax_service, "is_swedish_holiday_iso", is_swedish_holiday_iso)

  late_lock: dict[str, Any] = {
    "salary_run_id": "run-oct",
    "status": "booked",
    "period_year": 2026,
    "period_month": 10,
    "deviation_period_start": "2026-10-01",
    "deviation_period_end": "2026-10-31",
    "locked_dates": ["2026-10-19", "2026-10-30"],
    "settled": True,
    "reason": "late_day_needs_later_run",
    "later_salary_run": NOVEMBER_REF,
  }

  def test_tells_the_dashboard_to_register_a_late_day_from_the_next_run_an_api_caller_to_name_it(self) -> None:
    dashboard = register_refusal_message_sv(LOCKED, self.late_lock, "dashboard") or ""
    # Two dates with working days between them are two dates, not a span.
    assert "Dagarna 2026-10-19, 2026-10-30 hör till" in dashboard
    span = register_refusal_message_sv(LOCKED, {**self.late_lock, "locked_dates": ["2026-10-19", "2026-10-20"]}, "dashboard") or ""
    assert "Dagarna 2026-10-19 till 2026-10-20 hör till" in span
    assert "2026-10 (bokförd)" in dashboard
    assert "2026-11 (utkast)" in dashboard
    assert "kalendern på lönebeskedet" in dashboard
    assert "run-nov" not in dashboard

    api = register_refusal_message_sv(LOCKED, self.late_lock, "api") or ""
    assert "carried_to_run_id" in api
    assert "run-nov" in api
    assert "rättelse" not in api

  def test_words_a_run_to_revert_and_a_day_already_paid(self) -> None:
    revert = register_refusal_message_sv(LOCKED, {**self.late_lock, "status": "review", "reason": "run_not_settled"}, "dashboard") or ""
    assert "Återställ den till utkast" in revert
    paid = register_refusal_message_sv(LOCKED, {**self.late_lock, "reason": "read_by_settled_run"}, "dashboard") or ""
    assert "egen rad på nästa lönebesked" in paid

  def test_words_every_refused_later_run(self) -> None:
    for reason in (
      "not_found",
      "not_draft",
      "not_later",
      "not_next",
      "correction_period_filed",
      "employee_not_on_run",
      "calendar_long_leave",
      "hourly_pay",
      "pay_type_changed",
      "not_paid_then",
    ):
      details = {"carried_to_run_id": "run-x", "reason": reason, "late_dates": ["2026-10-19"], "salary_run": NOVEMBER_REF}
      assert register_refusal_message_sv(LATE_REFUSED, details, "dashboard"), reason

  def test_says_why_an_hourly_employees_late_vab_or_parental_day_has_no_later_run(self) -> None:
    details = {"carried_to_run_id": "run-x", "reason": "hourly_pay", "late_dates": ["2026-10-19", "2026-10-20"]}
    assert register_refusal_message_sv(LATE_REFUSED, details, "api") == (
      "Den anställde har timlön, så VAB och föräldraledighet 2026-10-19 till 2026-10-20 drar inget från lönen i en senare körning. "
      + "Frånvaron påverkade lönen i perioden då den var, och frånvarouppgiften hör inte till en senare arbetsgivardeklaration."
    )

  def test_names_the_run_that_takes_the_days_instead_of_a_correction_of_a_filed_period(self) -> None:
    details = {
      "carried_to_run_id": "run-nov-correction",
      "reason": "correction_period_filed",
      "late_dates": ["2026-10-19"],
      "salary_run": {**NOVEMBER_REF, "salary_run_id": "run-nov-correction"},
      "later_salary_run": DECEMBER_REF,
    }
    assert register_refusal_message_sv(LATE_REFUSED, details, "dashboard") == (
      "Lönekörning 2026-11 (utkast) rättar en period vars arbetsgivardeklaration redan finns hos Skatteverket, "
      + "och en rättelse kan inte ta emot nya frånvarouppgifter. Dagarna 2026-10-19 dras i lönekörning 2026-12 (utkast)."
    )

  def test_names_the_period_whose_pay_type_or_payslip_stops_a_late_day(self) -> None:
    october = {"salary_run_id": "run-oct", "status": "booked", "period_year": 2026, "period_month": 10}
    base = {"carried_to_run_id": "run-nov", "late_dates": ["2026-10-19"], "salary_run": NOVEMBER_REF, "period_salary_run": october}
    assert register_refusal_message_sv(LATE_REFUSED, {**base, "reason": "pay_type_changed"}, "dashboard") == (
      "Den anställde hade en annan lönetyp (månadslön eller timlön) i lönekörning 2026-10 (bokförd) än på lönekörning 2026-11 (utkast). "
      + "Dagarna 2026-10-19 kan då inte räknas om i en senare körning: lägg in skillnaden som en egen rad på lönebeskedet."
    )
    assert register_refusal_message_sv(LATE_REFUSED, {**base, "reason": "not_paid_then"}, "dashboard") == (
      "Den anställde fick ingen lön i lönekörning 2026-10 (bokförd), så det finns inget utbetalt för dagarna 2026-10-19 att dra av i efterhand."
    )

  def test_is_none_for_any_other_code(self) -> None:
    assert register_refusal_message_sv("VALIDATION_ERROR", {"field": "x"}, "api") is None
    assert register_refusal_message_sv(LOCKED, None, "api") is None
