"""Port of src/lib/mileage/__tests__/mileage-service.test.ts (purchasing.api.04, purchasing.delta.09) over api.expenses.mileage_service.

The TS mocked fetchAllRows, createJournalEntry, loadPayrollConfig and resolvePeriodStatusForDate, and answered every
update with a queued Supabase chain. Here the service runs against trip, salary-run and chart rows: a mocked answer is
the state that produces it (a trip another booking claimed first, a locked period, a refused insert). loadPayrollConfig
is answered with the TS's CONFIG, as the TS mocked it; the engine is real except where a case needs it to fail or to
lose a link, which wraps the real call."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.expenses import mileage_service
from api.expenses.mileage_service import (
  MileageInputError,
  MileageSalaryPushError,
  book_mileage_period,
  create_trip,
  push_mileage_to_salary_run,
  rate_per_mil,
  summarize_trips,
)
from api.models.user import User
from api.salary import service as salary_service
from api.tests.banking.conftest import refuse
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.integrity.test_pg_utlagg_via_lon import insert_run, insert_sre
from api.tests.ledger.conftest import insert_period
from api.tests.purchasing.test_mileage_routes import insert_employee, insert_trip
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CONFIG: dict[str, Any] = {"milersattningEgenBil": 25, "milersattningFormansbilFossil": 12, "milersattningFormansbilEl": 9.5}


def trip(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "trip-1",
    "company_id": "company-1",
    "user_id": "user-1",
    "employee_id": None,
    "trip_date": "2026-05-10",
    "vehicle_type": "own_car",
    "vehicle_registration": None,
    "odometer_start": None,
    "odometer_end": None,
    "distance_km": 100,
    "from_location": "Kontoret",
    "to_location": "Kunden",
    "purpose": "Kundbesök",
    "visited": None,
    "is_round_trip": False,
    "status": "draft",
    "journal_entry_id": None,
    "salary_run_id": None,
    "notes": None,
    "created_via": "manual",
    "created_at": "2026-05-10T00:00:00Z",
    "updated_at": "2026-05-10T00:00:00Z",
    **overrides,
  }


@pytest.fixture
def payroll_config(monkeypatch: pytest.MonkeyPatch) -> list[int]:
  """loadPayrollConfig answers CONFIG; the years it was asked for."""
  years: list[int] = []

  async def load(_session: Any, year: int) -> dict[str, Any]:
    years.append(year)
    return CONFIG

  monkeypatch.setattr(salary_service, "load_payroll_config", load)
  return years


async def trip_rows(session: AsyncSession, company: UUID) -> dict[str, dict[str, Any]]:
  rows = (await session.execute(text("SELECT * FROM mileage_trips WHERE company_id = :c"), {"c": company})).mappings().all()
  return {str(r["id"]): dict(r) for r in rows}


async def count(session: AsyncSession, table: str, company: UUID) -> int:
  return int((await session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": company})).scalar_one())


class TestRatePerMil:
  def test_maps_every_vehicle_type_to_its_config_rate(self) -> None:
    assert rate_per_mil(CONFIG, "own_car") == 25
    assert rate_per_mil(CONFIG, "company_car_fossil") == 12
    assert rate_per_mil(CONFIG, "company_car_electric") == 9.5


class TestSummarizeTrips:
  def test_converts_km_to_mil_and_applies_the_schablon_rate(self) -> None:
    [summary] = summarize_trips([trip(distance_km=100)], CONFIG)
    assert summary == {"vehicle_type": "own_car", "trip_count": 1, "total_km": 100, "total_mil": 10, "rate_per_mil": 25, "amount": 250}

  def test_keeps_ore_precision_without_drift_32_3_km_gives_80_75_kr(self) -> None:
    [summary] = summarize_trips([trip(distance_km=32.3)], CONFIG)
    assert summary["total_mil"] == 3.23
    assert summary["amount"] == 80.75

  def test_groups_by_vehicle_type_and_sums_per_group(self) -> None:
    summaries = summarize_trips([trip(distance_km=40), trip(distance_km=60), trip(distance_km=50, vehicle_type="company_car_electric")], CONFIG)
    assert len(summaries) == 2
    own = next(s for s in summaries if s["vehicle_type"] == "own_car")
    el = next(s for s in summaries if s["vehicle_type"] == "company_car_electric")
    assert (own["trip_count"], own["total_km"], own["amount"]) == (2, 100, 250)
    assert (el["trip_count"], el["total_km"], el["amount"]) == (1, 50, 47.5)

  def test_tolerates_numeric_as_string_distances_from_postgres(self) -> None:
    [summary] = summarize_trips([trip(distance_km="12.5")], CONFIG)
    assert summary["total_km"] == 12.5
    assert summary["amount"] == 31.25


@pytest.mark.asyncio
class TestCreateTrip:
  async def test_rejects_a_formansbil_trip_without_vehicle_registration_before_any_write(self, session: AsyncSession, company: UUID, user: User) -> None:
    with pytest.raises(MileageInputError, match="registreringsnummer"):
      await create_trip(
        session,
        company,
        user.id,
        {
          "trip_date": "2026-05-10",
          "vehicle_type": "company_car_electric",
          "distance_km": 10,
          "from_location": "A",
          "to_location": "B",
          "purpose": "Kundbesök",
        },
      )
    assert await count(session, "mileage_trips", company) == 0


PUSH = {"from_": "2026-05-01", "to": "2026-05-31"}


@pytest.mark.asyncio
class TestPushMileageToSalaryRun:
  async def test_reverts_the_claimed_trips_and_inserts_nothing_when_the_calculation_cannot_be_cleared(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    employee = await insert_employee(session, company, user)
    run = await insert_run(session, company, user.id, month=5)
    sre = await insert_sre(session, run, employee, company)
    t1 = await insert_trip(session, company, user, employee_id=employee, distance_km=100)
    async with refuse(session, "salary_run_employees", "UPDATE", "boom"):
      with pytest.raises(MileageSalaryPushError, match="Failed to invalidate the salary run's calculation: boom"):
        await push_mileage_to_salary_run(session, company, run_id=str(run), employee_id=str(employee), **PUSH)
    assert (await session.execute(text("SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": sre})).scalar_one() == 0
    row = (await trip_rows(session, company))[str(t1)]
    assert (row["status"], row["salary_run_id"]) == ("draft", None)

  async def test_maps_missing_run_wrong_status_missing_employee_to_their_codes(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    employee = str(await insert_employee(session, company, user))
    missing = await push_mileage_to_salary_run(session, company, run_id=str(uuid4()), employee_id=employee, **PUSH)
    assert (missing.ok, missing.code) == (False, "RUN_NOT_FOUND")

    booked = await insert_run(session, company, user.id, status="booked", month=4)
    not_editable = await push_mileage_to_salary_run(session, company, run_id=str(booked), employee_id=employee, **PUSH)
    assert (not_editable.ok, not_editable.code) == (False, "RUN_NOT_EDITABLE")

    draft = await insert_run(session, company, user.id, status="draft", month=5)
    no_sre = await push_mileage_to_salary_run(session, company, run_id=str(draft), employee_id=employee, **PUSH)
    assert (no_sre.ok, no_sre.code) == (False, "EMPLOYEE_NOT_IN_RUN")

  async def test_claims_trips_before_inserting_line_items_and_inserts_kostnadsersattning_flags(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    employee = await insert_employee(session, company, user)
    run = await insert_run(session, company, user.id, month=5)
    sre = await insert_sre(session, run, employee, company)
    t1 = await insert_trip(session, company, user, employee_id=employee, distance_km=100)
    # A run in review takes mileage too: its figures are stale until recalculated.
    await session.execute(text("UPDATE salary_runs SET status = 'review' WHERE id = :r"), {"r": run})
    await session.execute(text("UPDATE salary_run_employees SET calculation_breakdown = '{}' WHERE id = :s"), {"s": sre})

    statements: list[str] = []
    real_execute = session.execute

    async def recording_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      statements.append(str(statement))
      return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", recording_execute)
    result = await push_mileage_to_salary_run(session, company, run_id=str(run), employee_id=str(employee), **PUSH)
    monkeypatch.undo()

    assert (result.ok, result.trip_count, result.total_amount) == (True, 1, 250)
    item = (await session.execute(text("SELECT * FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": sre})).mappings().one()
    assert (item["item_type"], float(item["amount"]), item["account_number"]) == ("mileage_taxfree", 250.0, "7331")
    flags = ("is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction")
    assert [item[flag] for flag in flags] == [False] * 5
    breakdown = await session.execute(text("SELECT calculation_breakdown FROM salary_run_employees WHERE id = :s"), {"s": sre})
    assert breakdown.scalar_one() is None
    # The claim ran before the insert (a retry cannot double-pay).
    claim_at = next(i for i, s in enumerate(statements) if s.lstrip().startswith("UPDATE mileage_trips SET status = 'booked'"))
    insert_at = next(i for i, s in enumerate(statements) if "INSERT INTO salary_line_items" in s)
    cleared_at = next(i for i, s in enumerate(statements) if "SET calculation_breakdown = NULL" in s)
    assert claim_at < cleared_at < insert_at
    row = (await trip_rows(session, company))[str(t1)]
    assert (row["status"], row["salary_run_id"]) == ("booked", run)

  async def test_returns_claim_lost_and_reverts_when_another_booking_claimed_first(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    employee = await insert_employee(session, company, user)
    run = await insert_run(session, company, user.id, month=5)
    sre = await insert_sre(session, run, employee, company)
    t1 = await insert_trip(session, company, user, employee_id=employee)
    t2 = await insert_trip(session, company, user, employee_id=employee, trip_date=date(2026, 5, 11))
    real_list = mileage_service.list_trips

    async def list_then_lose_one(*args: Any, **kwargs: Any) -> Any:
      trips = await real_list(*args, **kwargs)
      # Another booking claims t2 between the read and this push's claim.
      await session.execute(text("UPDATE mileage_trips SET status = 'booked' WHERE id = :id"), {"id": t2})
      return trips

    monkeypatch.setattr(mileage_service, "list_trips", list_then_lose_one)
    result = await push_mileage_to_salary_run(session, company, run_id=str(run), employee_id=str(employee), **PUSH)
    assert (result.ok, result.code) == (False, "CLAIM_LOST")
    assert (await session.execute(text("SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": sre})).scalar_one() == 0
    # The partial claim was reverted, not left dangling.
    row = (await trip_rows(session, company))[str(t1)]
    assert (row["status"], row["salary_run_id"]) == ("draft", None)

  async def test_reverts_the_claim_when_the_line_item_insert_fails(self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]) -> None:
    employee = await insert_employee(session, company, user)
    run = await insert_run(session, company, user.id, month=5)
    await insert_sre(session, run, employee, company)
    t1 = await insert_trip(session, company, user, employee_id=employee)
    async with refuse(session, "salary_line_items", "INSERT", "insert failed"):
      with pytest.raises(MileageSalaryPushError, match="insert failed"):
        await push_mileage_to_salary_run(session, company, run_id=str(run), employee_id=str(employee), **PUSH)
    row = (await trip_rows(session, company))[str(t1)]
    assert (row["status"], row["salary_run_id"]) == ("draft", None)


BOOK = {"from_": "2026-05-01", "to": "2026-05-31", "entry_date": "2026-05-31", "counter_account": "2820"}


async def bookable(session: AsyncSession, company: UUID, user: User) -> UUID:
  period = await insert_period(session, company, user.id)
  await insert_accounts(session, company, user.id, "7331", "2820", "2893", "1930")
  return period


async def enskild_firma(session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  await insert_accounts(session, company, user.id, "2018")
  await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": company})


@pytest.mark.asyncio
class TestBookMileagePeriod:
  async def test_returns_no_trips_when_the_period_has_no_drafts(self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]) -> None:
    await bookable(session, company, user)
    result = await book_mileage_period(session, company, user.id, **BOOK)
    assert (result.ok, result.code) == (False, "NO_TRIPS")
    assert await count(session, "journal_entries", company) == 0

  async def test_loses_a_concurrent_race_cleanly_partial_claim_reverts_as_claim_lost(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await bookable(session, company, user)
    t1 = await insert_trip(session, company, user)
    t2 = await insert_trip(session, company, user, trip_date=date(2026, 5, 11))
    real_list = mileage_service.list_trips

    async def list_then_lose_one(*args: Any, **kwargs: Any) -> Any:
      trips = await real_list(*args, **kwargs)
      # Another booking claimed t2 first: our claim only gets t1.
      await session.execute(text("UPDATE mileage_trips SET status = 'booked' WHERE id = :id"), {"id": t2})
      return trips

    monkeypatch.setattr(mileage_service, "list_trips", list_then_lose_one)
    result = await book_mileage_period(session, company, user.id, **BOOK)
    assert (result.ok, result.code) == (False, "CLAIM_LOST")
    assert await count(session, "journal_entries", company) == 0
    assert (await trip_rows(session, company))[str(t1)]["status"] == "draft"

  async def test_fails_as_trips_changed_when_the_staged_trip_set_drifted_before_approval(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    await bookable(session, company, user)
    t1 = await insert_trip(session, company, user)
    await insert_trip(session, company, user, trip_date=date(2026, 5, 11))
    result = await book_mileage_period(session, company, user.id, **BOOK, expected_trip_ids=[str(t1), str(uuid4())])
    assert (result.ok, result.code) == (False, "TRIPS_CHANGED")
    assert await count(session, "journal_entries", company) == 0

  async def test_rejects_a_period_spanning_calendar_years(self, session: AsyncSession, company: UUID, user: User) -> None:
    with pytest.raises(MileageInputError, match="kalenderår"):
      await book_mileage_period(session, company, user.id, **{**BOOK, "from_": "2025-12-20", "to": "2026-01-10"})

  async def test_refuses_a_period_spanning_several_employees_bfl_motpart(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    await bookable(session, company, user)
    anna = await insert_employee(session, company, user)
    await insert_trip(session, company, user, employee_id=anna)
    await insert_trip(session, company, user)
    result = await book_mileage_period(session, company, user.id, **BOOK)
    assert (result.ok, result.code) == (False, "MIXED_EMPLOYEES")
    assert await count(session, "journal_entries", company) == 0

  async def test_returns_period_not_open_without_writing_when_the_entry_date_is_locked(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    await bookable(session, company, user)
    trip_id = await insert_trip(session, company, user)
    await session.execute(
      text(
        "INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, '2026-06-30')"
        + " ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through"
      ),
      {"c": company},
    )
    result = await book_mileage_period(session, company, user.id, **BOOK)
    assert (result.ok, result.code) == (False, "PERIOD_NOT_OPEN")
    assert await count(session, "journal_entries", company) == 0
    assert (await trip_rows(session, company))[str(trip_id)]["status"] == "draft"

  async def test_books_one_balanced_verifikat_and_stamps_the_trips(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await bookable(session, company, user)
    t1 = await insert_trip(session, company, user, distance_km=100)
    t2 = await insert_trip(session, company, user, distance_km=50, vehicle_type="company_car_electric", vehicle_registration="ABC123")
    inputs: list[dict[str, Any]] = []
    real_create = engine.create_journal_entry

    async def create(session_: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *rest: Any) -> Any:
      inputs.append(input_)
      return await real_create(session_, company_id, user_id, input_, *rest)

    monkeypatch.setattr(engine, "create_journal_entry", create)
    result = await book_mileage_period(session, company, user.id, **BOOK)

    assert result.ok is True
    assert (result.trip_count, result.total_amount, result.voucher_series) == (2, 297.5, "A")
    assert isinstance(result.voucher_number, int)
    [input_] = inputs
    assert str(input_["fiscal_period_id"]) == str(period)
    assert input_["source_type"] == "manual"
    debits = [line for line in input_["lines"] if line["debit_amount"] > 0]
    [credit] = [line for line in input_["lines"] if line["credit_amount"] > 0]
    assert len(debits) == 2
    assert all(line["account_number"] == "7331" for line in debits)
    assert credit["account_number"] == "2820"
    assert round(sum(line["debit_amount"] for line in debits) * 100) / 100 == credit["credit_amount"]
    rows = await trip_rows(session, company)
    for trip_id in (t1, t2):
      assert (rows[str(trip_id)]["status"], str(rows[str(trip_id)]["journal_entry_id"])) == ("booked", result.journal_entry_id)

  async def booked_lines(self, session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
    rows = await session.execute(
      text("""
        SELECT l.account_number, l.debit_amount::float8 AS debit_amount, l.credit_amount::float8 AS credit_amount, l.line_description
          FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id WHERE e.company_id = :c ORDER BY l.sort_order
      """),
      {"c": company},
    )
    return [dict(r) for r in rows.mappings()]

  async def test_credits_2018_by_default_for_an_enskild_firma_owners_own_trips(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    await enskild_firma(session, company, user)
    await insert_trip(session, company, user, distance_km=120)
    result = await book_mileage_period(session, company, user.id, **{**BOOK, "counter_account": None})
    assert (result.ok, result.total_amount) == (True, 300)
    debit, credit = await self.booked_lines(session, company)
    assert (credit["account_number"], credit["credit_amount"], credit["line_description"]) == ("2018", 300, "Milersättning, egen insättning")
    assert (debit["account_number"], debit["debit_amount"]) == ("7331", 300)

  async def test_refuses_skuld_till_anstallda_for_an_enskild_firma_owners_trips_before_claiming_them(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    await enskild_firma(session, company, user)
    t1 = await insert_trip(session, company, user)
    result = await book_mileage_period(session, company, user.id, **BOOK)
    assert (result.ok, result.code, result.allowed) == (False, "COUNTER_ACCOUNT_NOT_ALLOWED", ["2018", "1930"])
    assert (await trip_rows(session, company))[str(t1)]["status"] == "draft"
    assert await count(session, "journal_entries", company) == 0

  async def test_keeps_2820_for_an_employees_trips_in_an_enskild_firma(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    await enskild_firma(session, company, user)
    await insert_trip(session, company, user, employee_id=await insert_employee(session, company, user))
    result = await book_mileage_period(session, company, user.id, **{**BOOK, "counter_account": None})
    assert result.ok is True
    credit = (await self.booked_lines(session, company))[-1]
    assert (credit["account_number"], credit["line_description"]) == ("2820", "Milersättning att utbetala")

  async def test_refuses_the_enskild_firma_owner_account_in_an_aktiebolag(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int]
  ) -> None:
    await bookable(session, company, user)
    await insert_trip(session, company, user)
    result = await book_mileage_period(session, company, user.id, **{**BOOK, "counter_account": "2018"})
    assert (result.ok, result.code, result.allowed) == (False, "COUNTER_ACCOUNT_NOT_ALLOWED", ["2820", "2893", "1930"])
    assert await count(session, "journal_entries", company) == 0

  async def test_surfaces_stamp_failed_with_the_entry_id_when_the_entry_link_mismatches(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await bookable(session, company, user)
    await insert_trip(session, company, user)
    t2 = await insert_trip(session, company, user, trip_date=date(2026, 5, 11))
    real_create = engine.create_journal_entry

    async def create_then_lose_one(*args: Any) -> Any:
      entry = await real_create(*args)
      # The claim held both trips; the journal_entry_id backfill only lands on one row.
      await session.execute(text("UPDATE mileage_trips SET status = 'draft' WHERE id = :id"), {"id": t2})
      return entry

    monkeypatch.setattr(engine, "create_journal_entry", create_then_lose_one)
    result = await book_mileage_period(session, company, user.id, **BOOK)
    assert (result.ok, result.code) == (False, "STAMP_FAILED")
    entry_id = (await session.execute(text("SELECT id FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
    assert result.journal_entry_id == str(entry_id)

  async def test_reverts_the_claim_when_verifikat_creation_fails(
    self, session: AsyncSession, company: UUID, user: User, payroll_config: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await bookable(session, company, user)
    t1 = await insert_trip(session, company, user)
    statuses: list[str] = []

    async def fail(*_args: Any) -> Any:
      statuses.append((await trip_rows(session, company))[str(t1)]["status"])
      raise RuntimeError("period locked")

    monkeypatch.setattr(engine, "create_journal_entry", fail)
    with pytest.raises(RuntimeError, match="period locked"):
      await book_mileage_period(session, company, user.id, **BOOK)
    # Claimed (booked) when the verifikat was attempted, draft again after the failure.
    assert statuses == ["booked"]
    assert (await trip_rows(session, company))[str(t1)]["status"] == "draft"
