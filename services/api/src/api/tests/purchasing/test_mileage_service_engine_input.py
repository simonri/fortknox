"""Port of src/lib/mileage/__tests__/mileage-service.engine-input.test.ts (4 cases).

Posting port, step 2: what book_mileage_period hands the engine, recorded call by call and compared with Accounted's
committed fixture (fixtures/mileage_service.engine-input.json, copied verbatim), taken before the producer went through the
port. With POSTING_EVENTS=shadow the engine must get the same arguments plus only the event link, and a refused event write
must still post.

The company, its employee, period and trips are real rows and only the engine is replaced: it answers a posted verifikat of
the company (the trips' foreign key). The ids the database draws are recorded as the fixture's, the rates are the TS's CONFIG
and each scenario runs in a savepoint of its own. The operation being approved is answered through committing_operation_id:
run_in_operation_commit is agent's and not ported yet.
"""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent import commit_scope
from api.bookkeeping import engine
from api.expenses.mileage_service import book_mileage_period
from api.models.user import User
from api.salary import service as salary_service
from api.settings import settings
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of, matches
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_inserts, left_out, record_engine_call, seed_recorded_company
from api.tests.purchasing.test_mileage_routes import insert_employee, insert_trip
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "mileage_service.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
EMPLOYEE = "00000000-0000-4000-8000-00000000e001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
OPERATION = "00000000-0000-4000-8000-0000000000f1"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

OWNER_TRIPS = "owner trips of an aktiebolag on the default counter account"
EMPLOYEE_TRIPS = "employee trips in two vehicle types on 2820, the motpart named"
FIRMA_TRIPS = "enskild firma owner trips on the insättning account"
STAGED_TRIPS = "owner trips paid from the bank, approved from a staged operation with the trip set frozen"


def trip_id(n: int) -> str:
  return f"00000000-0000-4000-8000-0000000a{n:04d}"


# (name, entity type, trips, params, the operation being approved): EMPLOYEE stands for the company's own row. The trips lie
# in their period, where the TS mocked the read and left every trip in May.
SCENARIOS: list[tuple[str, str, list[dict[str, Any]], dict[str, Any], str | None]] = [
  (
    OWNER_TRIPS,
    "aktiebolag",
    [{"id": trip_id(1), "distance_km": 100}, {"id": trip_id(2), "distance_km": 42.5}],
    {"from_": "2026-05-01", "to": "2026-05-31", "entry_date": "2026-05-31"},
    None,
  ),
  (
    EMPLOYEE_TRIPS,
    "aktiebolag",
    [
      {"id": trip_id(3), "distance_km": 100, "employee_id": EMPLOYEE},
      {"id": trip_id(4), "distance_km": 60, "employee_id": EMPLOYEE, "vehicle_type": "company_car_electric", "vehicle_registration": "ABC123"},
    ],
    {"from_": "2026-06-01", "to": "2026-06-30", "entry_date": "2026-06-30", "employee_id": EMPLOYEE, "counter_account": "2820"},
    None,
  ),
  (
    FIRMA_TRIPS,
    "enskild_firma",
    [{"id": trip_id(5), "distance_km": 230}],
    {"from_": "2026-07-01", "to": "2026-07-31", "entry_date": "2026-07-31"},
    None,
  ),
  (
    STAGED_TRIPS,
    "aktiebolag",
    [{"id": trip_id(6), "distance_km": 18}],
    {
      "from_": "2026-08-01",
      "to": "2026-08-31",
      "entry_date": "2026-08-31",
      "counter_account": "1930",
      "created_via": "mcp",
      "expected_trip_ids": [trip_id(6)],
    },
    OPERATION,
  ),
]


class Books:
  """The fixture's company, its employee and what the engine was handed."""

  def __init__(self, session: AsyncSession, user: User, employee: str) -> None:
    self.session = session
    self.user = user
    self.company = UUID(COMPANY)
    self.employee = employee
    self.creates: list[list[Any]] = []

  def as_fixture(self, value: Any) -> Any:
    """`value` with the employee's own id as the fixture's."""
    if isinstance(value, dict):
      return {key: self.as_fixture(item) for key, item in value.items()}
    if isinstance(value, list):
      return [self.as_fixture(item) for item in value]
    return EMPLOYEE if value == self.employee else value

  def own(self, values: dict[str, Any]) -> dict[str, Any]:
    return {key: self.employee if value == EMPLOYEE else value for key, value in values.items()}


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  await seed_recorded_company(session, COMPANY, USER)
  user = await session.get_one(User, UUID(USER))
  await session.execute(
    text("INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end) VALUES (:id, :u, :c, '2026', '2026-01-01', '2026-12-31')"),
    {"id": PERIOD, "u": USER, "c": COMPANY},
  )
  books = Books(session, user, str(await insert_employee(session, UUID(COMPANY), user, "Sofie", "Persson")))

  async def create_journal_entry(session_: AsyncSession, *args: Any) -> dict[str, Any]:
    books.creates.append([session_, *args])
    return {**args[2], "id": str(await posted_entry(session, books.company, user)), "voucher_number": 1, "voucher_series": "A"}

  async def load_payroll_config(*_args: Any) -> dict[str, Any]:
    return {"milersattningEgenBil": 25, "milersattningFormansbilFossil": 12, "milersattningFormansbilEl": 9.5}

  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(salary_service, "load_payroll_config", load_payroll_config)
  return books


async def run_scenarios(books: Books, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  out = []
  for name, entity_type, trips, params, operation_id in SCENARIOS:
    books.creates.clear()
    savepoint = await books.session.begin_nested()
    await books.session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": entity_type, "c": books.company})
    for trip in trips:
      await insert_trip(books.session, books.company, books.user, trip_date=date.fromisoformat(params["from_"]).replace(day=10), **books.own(trip))
    with monkeypatch.context() as scope, event_inserts((await books.session.connection()).sync_connection) as attempts:
      scope.setattr(commit_scope, "committing_operation_id", lambda operation_id=operation_id: operation_id)
      result = await book_mileage_period(books.session, COMPANY, USER, **books.own(params))
    assert result.ok, (name, result)
    ids = (await books.session.execute(text("SELECT id::text FROM business_events WHERE company_id = :c"), {"c": books.company})).scalars().all()
    out.append(
      {
        "name": name,
        "calls": [books.as_fixture(as_recorded(record_engine_call(left_out(call)))) for call in books.creates],
        "events": books.as_fixture(await events_of(books.session, list(ids))),
        "attempts": len(attempts),
      }
    )
    await savepoint.rollback()
  return out


class TestBookMileagePeriodEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(books, monkeypatch)
    assert [{"name": r["name"], "calls": r["calls"]} for r in runs] == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [event for r in runs for event in r["events"]] == []

  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(books, monkeypatch)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    for run, before_run in zip(await run_scenarios(books, monkeypatch), off, strict=True):
      [before], [call], [event] = before_run["calls"], run["calls"], run["events"]
      assert UUID_RE.match(event["id"]), run["name"]
      assert call[0] == 7, run["name"]
      assert call[1:5] == before[1:5], run["name"]
      assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], run["name"]
      assert call[7] == {"businessEvent": {"id": event["id"], "role": "produced", "onFailure": "log"}}, run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(books, monkeypatch)
    await refuse_writes(books.session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    refused = await run_scenarios(books, monkeypatch)
    assert [r["calls"] for r in refused] == [r["calls"] for r in off]
    assert [r["attempts"] for r in refused] == [1] * len(refused)

  async def test_records_what_happened_in_business_terms(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    events = {r["name"]: r["events"][0] for r in await run_scenarios(books, monkeypatch)}
    matches(
      events[OWNER_TRIPS],
      {
        "kind": "expense.mileage_allowance",
        "category": "expense.personnel",
        "occurred_on": "2026-05-31",
        "subject_type": None,
        "party_type": None,
        "party_id": None,
        "currency": "SEK",
        "amount": 356.25,
        "amount_sek": 356.25,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert re.match(r"^se\.mileage-allowance@", events[OWNER_TRIPS]["mapping_version"])
    matches(events[EMPLOYEE_TRIPS], {"party_type": "employee", "party_id": EMPLOYEE, "amount": 307})
    # Inside a staged operation's approval the operation is named.
    matches(
      events[STAGED_TRIPS],
      {
        "pending_operation_id": OPERATION,
        "evidence": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
      },
    )
