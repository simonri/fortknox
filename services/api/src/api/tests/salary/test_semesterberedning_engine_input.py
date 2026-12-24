"""Port of src/lib/salary/__tests__/semesterberedning.engine-input.test.ts (5 cases).

Posting port, step 2c: what the semesterårsavslut hands the engine, recorded call by call and compared with Accounted's
committed fixture (fixtures/semesterberedning.engine-input.json, copied verbatim), taken before the producer went through
the port. commit_vacation_year_close books the drift between the computed semesterlöneskuld and the booked 2920/2940
balances as one verifikat; every argument is recorded, so an extra argument or a changed input fails here.

The TS answered its reads from fixed tables; here the roster, ledger and period are real rows (one company per scenario)
and the ids recorded are mapped to the fixture's. As in the TS the engine call, the trial balance, the period-lock verdict
and the ledger sync are replaced. The scenarios also run with POSTING_EVENTS=shadow and strict: the engine gets the same
arguments plus only the event link, a refused event write still posts under shadow and stops the posting under strict.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import engine
from api.models.user import User
from api.public_v1 import service as public_v1
from api.reports import service as reports
from api.salary import semesterberedning
from api.salary.semesterberedning import commit_vacation_year_close
from api.settings import settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.engine_input import event_inserts, event_links_of, left_out, record_engine_call, without_event_links
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.salary.conftest import insert_employee, insert_row
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "semesterberedning.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"


def closure_id(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


# The TS rows have no personnummer (the standard avgift rate); the column is NOT NULL here, so both are of standard-rate age.
ANNA = {"personnummer": "199006151234", "first_name": "Anna", "personnel_category": "tjansteman", "monthly_salary": 30000}
BO = {"personnummer": "198506151234", "first_name": "Bo", "personnel_category": "arbetare", "monthly_salary": 28000}

# roster: each employee with the days taken of the closing year's 25.
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "one tjänsteman, booked liability below the computed one: 7290/2920 and 7519/2940",
    "roster": [(ANNA, 15)],
    "booked": (10000, 3142),
  },
  {
    "name": "an arbetare and a tjänsteman: the 2920 drift split over 7090 and 7290",
    "roster": [(ANNA, 15), (BO, 20)],
    "booked": (12000, 3770.4),
  },
  {
    "name": "booked liability above the computed one: the drift released back to 7290 and 7519",
    "roster": [(ANNA, 22)],
    "booked": (40000, 12568),
  },
]


def _as_recorded(value: Any, ids: dict[str, str]) -> Any:
  """The call as JSON records it (amounts as numbers), with this run's ids as the fixture's."""
  recorded = json.dumps(value, default=lambda v: float(v) if isinstance(v, Decimal) else str(v), ensure_ascii=False)
  for real, fixture in ids.items():
    recorded = recorded.replace(real, fixture)
  return json.loads(recorded)


async def run_scenario(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch, index: int) -> dict[str, Any]:
  """One close in a company of its own: the engine's calls, the result, the employee ids and the event inserts sent."""
  scenario = SCENARIOS[index]
  company = await make_company(session, user)
  await session.execute(
    text("INSERT INTO company_settings (company_id) VALUES (:c) ON CONFLICT (company_id) DO NOTHING"),
    {"c": company},
  )
  await session.execute(text("UPDATE company_settings SET salary_vacation_year_basis = 'calendar' WHERE company_id = :c"), {"c": company})
  period = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
  # closure.adjustment_entry_id references a verifikat: the one the replaced engine answers.
  entry, _ = await insert_entry(session, company, user.id, period, [("7290", 1, 0), ("2920", 0, 1)], entry_date=date(2025, 12, 31))
  employees: list[str] = []
  for values, taken in scenario["roster"]:
    employee = await insert_employee(
      session,
      company,
      user.id,
      employment_type="employee",
      vacation_rule="sammaloneregeln",
      vacation_days_per_year=25,
      salary_type="monthly",
      employment_degree=100,
      hours_per_week=40,
      workdays_per_week=5,
      employment_start=date(2024, 1, 1),
      **values,
    )
    employees.append(str(employee))
    await insert_row(
      session,
      "employee_vacation_balances",
      {"company_id": company, "employee_id": employee, "vacation_year_start": date(2025, 1, 1), "entitled_days": 25, "accrued_days": 0, "taken_days": taken},
    )

  calls: list[list[Any]] = []

  async def create(*args: Any) -> dict[str, Any]:
    calls.append(record_engine_call(left_out(args)))
    return {"id": entry}

  async def trial_balance(*_: Any, **__: Any) -> dict[str, Any]:
    return {"rows": [{"account_number": a, "closing_credit": c, "closing_debit": 0} for a, c in zip(("2920", "2940"), scenario["booked"], strict=True)]}

  async def period_lock(*_: Any) -> dict[str, Any]:
    return {"locked": False}

  async def sync(*_: Any) -> dict[str, Any]:
    return {"ok": True}

  monkeypatch.setattr(engine, "create_journal_entry", create)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  monkeypatch.setattr(public_v1, "check_period_lock", period_lock)
  monkeypatch.setattr(semesterberedning, "sync_vacation_ledger_for_employees", sync)
  with event_inserts((await session.connection()).sync_connection) as inserts:
    result = await commit_vacation_year_close(session, company, user.id, "2025-01-01", book_adjustment=True)
  closure = str((await session.execute(text("SELECT id FROM vacation_year_closures WHERE company_id = :c"), {"c": company})).scalar_one())
  ids = {str(company): COMPANY, str(user.id): USER, str(period): PERIOD, closure: closure_id(index), str(entry): f"je-adjust-{index + 1}"}
  return {
    "name": scenario["name"],
    "calls": _as_recorded(calls, ids),
    "result": _as_recorded(result, ids),
    "employees": employees,
    "event_inserts": len(inserts),
  }


async def run_scenarios(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  runs = [await run_scenario(session, user, monkeypatch, index) for index in range(len(SCENARIOS))]
  for run in runs:
    assert run["result"]["ok"] is True, run
  return runs


async def event_of(session: AsyncSession, run: dict[str, Any]) -> dict[str, Any]:
  [link] = event_links_of(run["calls"][0])
  rows = await session.execute(
    text("SELECT *, occurred_on::text AS occurred, party_id::text AS party FROM business_events WHERE id = CAST(:id AS uuid)"), {"id": link["id"]}
  )
  return dict(rows.mappings().one())


def fixture() -> list[dict[str, Any]]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


class TestSemesterarsavslutEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(session, user, monkeypatch)
    recorded = [{"name": r["name"], "calls": r["calls"], "outcome": {k: r["result"]["data"][k] for k in ("closure_id", "adjustment_entry_id")}} for r in runs]
    assert recorded == fixture()
    assert [(len(r["calls"]), r["event_inserts"]) for r in runs] == [(1, 0)] * len(SCENARIOS)

  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    for run, off in zip(await run_scenarios(session, user, monkeypatch), fixture(), strict=True):
      [call] = run["calls"]
      # The adapter's commit_method and rubric_version positions, absent as before, then the link.
      assert call[0] == 7, run["name"]
      assert call[5:7] == ["<undefined>", "<undefined>"], run["name"]
      assert without_event_links(call) == off["calls"][0], run["name"]
      assert run["event_inserts"] == 1, run["name"]
      event = await event_of(session, run)
      assert call[7] == {"businessEvent": {"id": str(event["id"]), "role": "produced", "onFailure": "log"}}, run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    refused = await run_scenarios(session, user, monkeypatch)
    assert [run["calls"] for run in refused] == [run["calls"] for run in fixture()]
    assert [run["event_inserts"] for run in refused] == [1] * len(SCENARIOS)

  async def test_with_posting_events_strict_a_refused_event_write_books_no_adjustment(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    run = await run_scenario(session, user, monkeypatch, 0)
    result = run["result"]
    assert (result["ok"], result["code"], result["details"]["closure_id"]) == (False, "VACATION_CLOSE_ADJUSTMENT_FAILED", closure_id(0))
    assert run["calls"] == []

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, user, monkeypatch)
    events = [await event_of(session, run) for run in runs]
    expected = {
      "kind": "payroll.vacation_liability_adjusted",
      "category": "expense.personnel",
      "occurred": "2025-12-31",
      "subject_type": None,
      "subject_id": None,
      # One employee in the close: that employee, by type and id only.
      "party_type": "employee",
      "party": runs[0]["employees"][0],
      "currency": None,
      "amount": None,
      "amount_sek": None,
      "jurisdiction": "SE",
      "idempotency_key": None,
    }
    assert {k: events[0][k] for k in expected} == expected
    assert events[0]["evidence"]["link_basis"] == "user_created"
    assert events[0]["mapping_version"].startswith("se.vacation-year-close@")
    assert (events[1]["party_type"], events[1]["party"]) == (None, None)
    for event in events:
      assert "Anna" not in json.dumps(event["evidence"], ensure_ascii=False)
