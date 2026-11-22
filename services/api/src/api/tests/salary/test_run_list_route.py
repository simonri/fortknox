"""GET/POST /salary/runs (port of src/app/api/salary/runs/route.ts) and src/app/api/salary/runs/__tests__/route.test.ts
(12 cases, POST one-click creation).

The TS mocked createSalaryRunWithEmployees and runSalaryCalculation to assert the route's wiring. Here the real lib
and calculation run against rows (Skatteverket is offline, 2026 tables come from the bundled fallback); the two race
cases and the failed calculation fake the lib in the endpoint module, as the TS did. GET had no TS test: its cases pin
the list shape (PostgREST's embedded employee_count) and the year filter.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.events.bus import event_bus
from api.models.user import User
from api.salary import create_run, run_calculation, run_list_endpoints
from api.salary.create_run import SalaryRunExistsError
from api.salary.run_calculation import RunSalaryCalculationResult
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_run, insert_run_employee, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs"


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  events: list[dict[str, Any]] = []
  original = event_bus.emit

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> Any:
    events.append({"type": evt.type, "payload": evt.payload.to_wire()})
    return await original(evt, *args, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


async def settings(session: AsyncSession, company: UUID, **values: Any) -> None:
  sets = ", ".join(f"{k} = :{k}" for k in values)
  await session.execute(text(f"UPDATE company_settings SET {sets} WHERE company_id = :c"), {"c": company, **values})


async def no_settings(session: AsyncSession, company: UUID) -> None:
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})


async def staff(session: AsyncSession, company: UUID, user: User, n: int) -> None:
  """n active monthly employees at 35 000 kr on table 33, column 1."""
  for i in range(n):
    await insert_employee(
      session, company, user.id, personnummer=f"19900101{1000 + i}", monthly_salary=35000, tax_table_number=33, tax_column=1, salary_type="monthly"
    )


async def run_for(session: AsyncSession, company: UUID, year: int, month: int) -> dict[str, Any] | None:
  found = (
    (
      await session.execute(
        text("SELECT * FROM salary_runs WHERE company_id = :c AND period_year = :y AND period_month = :m AND status <> 'corrected'"),
        {"c": company, "y": year, "m": month},
      )
    )
    .mappings()
    .first()
  )
  return dict(found) if found else None


class TestPostOneClickCreation:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json={})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(URL, json={})).status_code == 403

  async def test_rejects_an_invalid_body_with_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(URL, json={"period_month": 13})
    assert res.status_code == 400
    assert await count(session, "SELECT count(*) FROM salary_runs WHERE company_id = :c", c=company) == 0

  async def test_resolves_defaults_from_settings_and_the_latest_run_when_body_is_empty(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list[dict[str, Any]]
  ) -> None:
    await settings(session, company, salary_pay_day=27)
    await session.execute(
      text("UPDATE company_settings SET default_voucher_series_per_source_type = CAST(:m AS jsonb) WHERE company_id = :c"),
      {"c": company, "m": '{"salary_payment": "L"}'},
    )
    await insert_run(session, company, user.id, period_month=6, status="booked")
    await staff(session, company, user, 3)

    res = await client.post(URL, json={})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["employee_count"] == 3
    assert body["calculation"]["ok"] is True
    # The calculation succeeded, so the recalculated row is returned.
    assert body["data"]["total_gross"] == 105000

    created = await run_for(session, company, 2026, 7)
    assert created is not None
    assert (str(created["payment_date"]), created["voucher_series"], created["notes"]) == ("2026-07-27", "L", None)
    assert body["data"]["id"] == str(created["id"])
    assert [e["payload"] for e in emitted if e["type"] == "salary_run.created"] == [
      {"salaryRunId": str(created["id"]), "periodYear": 2026, "periodMonth": 7, "userId": str(user.id), "companyId": str(company)}
    ]

  async def test_rolls_december_forward_into_january_of_the_next_year(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await no_settings(session, company)
    await insert_run(session, company, user.id, period_month=12, status="booked")
    res = await client.post(URL, json={})
    assert res.status_code == 201, res.text
    created = await run_for(session, company, 2027, 1)
    assert created is not None
    assert (str(created["payment_date"]), created["voucher_series"]) == ("2027-01-25", "A")

  async def test_starts_with_the_current_month_when_the_company_has_no_run_yet(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await no_settings(session, company)
    monkeypatch.setattr(run_list_endpoints, "_now", lambda: datetime(2026, 9, 21, 12, 0))
    res = await client.post(URL, json={})
    assert res.status_code == 201, res.text
    created = await run_for(session, company, 2026, 9)
    assert created is not None
    assert str(created["payment_date"]) == "2026-09-25"

  async def test_explicit_body_fields_win_over_defaults(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await settings(session, company, salary_pay_day=27)
    res = await client.post(URL, json={"period_year": 2026, "period_month": 3, "payment_date": "2026-03-24", "voucher_series": "B"})
    assert res.status_code == 201, res.text
    created = await run_for(session, company, 2026, 3)
    assert created is not None
    assert (str(created["payment_date"]), created["voucher_series"]) == ("2026-03-24", "B")

  async def test_passes_explicit_deviation_period_dates_through_to_the_lib(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    res = await client.post(
      URL,
      json={
        "period_year": 2026,
        "period_month": 9,
        "payment_date": "2026-09-25",
        "deviation_period_start": "2026-08-01",
        "deviation_period_end": "2026-08-31",
      },
    )
    assert res.status_code == 201, res.text
    created = await run_for(session, company, 2026, 9)
    assert created is not None
    assert (str(created["deviation_period_start"]), str(created["deviation_period_end"])) == ("2026-08-01", "2026-08-31")

  async def test_maps_an_overlapping_avvikelseperiod_to_409_with_the_conflicting_run(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    august = await insert_run(session, company, user.id, period_month=8)
    calculated: list[str] = []
    original = run_calculation.run_salary_calculation

    async def spy(*args: Any, **kwargs: Any) -> Any:
      calculated.append(kwargs["salary_run_id"])
      return await original(*args, **kwargs)

    monkeypatch.setattr(run_calculation, "run_salary_calculation", spy)
    res = await client.post(
      URL,
      json={
        "period_year": 2026,
        "period_month": 9,
        "payment_date": "2026-09-25",
        "deviation_period_start": "2026-08-01",
        "deviation_period_end": "2026-08-31",
      },
    )
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "SALARY_RUN_DEVIATION_PERIOD_OVERLAP"
    assert error["details"]["conflicting_run_id"] == str(august)
    assert calculated == []
    assert await run_for(session, company, 2026, 9) is None

  async def test_returns_409_with_existing_id_when_an_active_run_exists_for_the_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    existing = await insert_run(session, company, user.id, period_month=6)
    res = await client.post(URL, json={"period_year": 2026, "period_month": 6, "payment_date": "2026-06-25"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "CONFLICT"
    assert error["details"] == {"reason": "salary_run_exists_for_period", "existingId": str(existing), "periodYear": 2026, "periodMonth": 6}
    assert await count(session, "SELECT count(*) FROM salary_runs WHERE company_id = :c", c=company) == 1

  async def test_maps_a_create_race_lib_message_to_409(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def race(*args: Any, **kwargs: Any) -> Any:
      raise RuntimeError("Salary run already exists for this period")

    monkeypatch.setattr(create_run, "create_salary_run_with_employees", race)
    res = await client.post(URL, json={"period_year": 2026, "period_month": 6, "payment_date": "2026-06-25"})
    assert res.status_code == 409
    assert res.json()["error"]["details"] == {"reason": "salary_run_exists_for_period", "periodYear": 2026, "periodMonth": 6}

  async def test_puts_the_existing_run_id_in_the_409_when_the_lib_names_the_race_winner(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def race(*args: Any, **kwargs: Any) -> Any:
      raise SalaryRunExistsError("run-winner", "draft")

    monkeypatch.setattr(create_run, "create_salary_run_with_employees", race)
    res = await client.post(URL, json={"period_year": 2026, "period_month": 6, "payment_date": "2026-06-25"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "CONFLICT"
    assert (error["details"]["existingId"], error["details"]["existingStatus"]) == ("run-winner", "draft")

  async def test_still_returns_201_when_the_chained_calculation_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failing(*args: Any, **kwargs: Any) -> RunSalaryCalculationResult:
      return RunSalaryCalculationResult(ok=False, code="SALARY_RUN_TAX_TABLE_MISSING")

    monkeypatch.setattr(run_calculation, "run_salary_calculation", failing)
    res = await client.post(URL, json={"period_year": 2026, "period_month": 6, "payment_date": "2026-06-25"})
    assert res.status_code == 201
    body = res.json()
    created = await run_for(session, company, 2026, 6)
    assert created is not None
    assert body["data"]["id"] == str(created["id"])
    assert body["calculation"] == {"ok": False, "code": "SALARY_RUN_TAX_TABLE_MISSING"}


class TestCreateSalaryRunWithEmployees:
  """api.salary.create_run beyond the route's wiring: the base lines it seeds and the employments it skips."""

  async def test_seeds_a_base_line_per_overlapping_employment_and_skips_the_rest(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    from datetime import date

    part_time = await insert_employee(
      session, company, user.id, personnummer="199001011001", monthly_salary=40000, employment_degree=50, tax_table_number=33, tax_column=1
    )
    hourly = await insert_employee(session, company, user.id, personnummer="199001011002", salary_type="hourly", hourly_rate=200, monthly_salary=None)
    await insert_employee(session, company, user.id, personnummer="199001011003", employment_start=date(2026, 8, 1))
    await insert_employee(session, company, user.id, personnummer="199001011004", employment_end=date(2026, 6, 30))
    await insert_employee(session, company, user.id, personnummer="199001011005", is_active=False)

    result = await create_run.create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=7, payment_date="2026-07-25")
    assert result.employee_count == 2
    assert (result.deviation_window.start, result.deviation_window.end) == ("2026-07-01", "2026-07-31")
    lines = (
      (
        await session.execute(
          text("""
            SELECT sre.employee_id, li.item_type, li.description, li.amount, li.account_number FROM salary_line_items li
            JOIN salary_run_employees sre ON sre.id = li.salary_run_employee_id WHERE sre.salary_run_id = :r ORDER BY li.amount DESC
          """),
          {"r": result.run["id"]},
        )
      )
      .mappings()
      .all()
    )
    assert [(r["employee_id"], r["item_type"], r["description"], float(r["amount"]), r["account_number"]) for r in lines] == [
      (part_time, "monthly_salary", "Grundlön", 20000, "7210"),
      (hourly, "hourly_salary", "Timlön", 0, "7210"),
    ]

  async def test_a_failing_seed_deletes_the_run_again(self, session: AsyncSession, user: User, company: UUID) -> None:
    from api.tests.salary.conftest import refuse

    await insert_employee(session, company, user.id, monthly_salary=30000)
    await refuse(session, "salary_line_items", "BEFORE INSERT", message="line refused")
    with pytest.raises(RuntimeError, match="Failed to add base line for employee .*: line refused"):
      await create_run.create_salary_run_with_employees(session, company, user.id, period_year=2026, period_month=7, payment_date="2026-07-25")
    assert await run_for(session, company, 2026, 7) is None

  async def test_a_unique_violation_names_the_live_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    existing = await insert_run(session, company, user.id, period_month=7, status="review")
    # The overlap guard would refuse first: a window of its own lets the insert reach the partial unique index.
    with pytest.raises(SalaryRunExistsError) as raised:
      await create_run.create_salary_run_with_employees(
        session,
        company,
        user.id,
        period_year=2026,
        period_month=7,
        payment_date="2026-07-25",
        deviation_period_start="2026-09-01",
        deviation_period_end="2026-09-30",
      )
    await session.execute(text("SELECT 1"))
    assert (raised.value.existing_id, raised.value.existing_status) == (str(existing), "review")
    assert str(raised.value) == f"Salary run already exists for this period (id {existing}, status review)"


class TestGetList:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_lists_newest_period_first_with_the_embedded_employee_count(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    june = await insert_run(session, company, user.id, period_month=6, status="booked")
    july = await insert_run(session, company, user.id, period_month=7)
    old = await insert_run(session, company, user.id, period_year=2025, period_month=12, status="booked")
    for pnr in ("199001011001", "199001011002"):
      eid = await insert_employee(session, company, user.id, personnummer=pnr)
      await insert_run_employee(session, company, july, eid)

    res = await client.get(URL)
    assert res.status_code == 200
    data = res.json()["data"]
    assert [r["id"] for r in data] == [str(july), str(june), str(old)]
    assert [r["employee_count"] for r in data] == [[{"count": 2}], [{"count": 0}], [{"count": 0}]]
    assert data[0]["status"] == "draft"
    assert data[0]["period_month"] == 7
    assert (await row(session, "salary_runs", july))["company_id"] == company

  async def test_filters_by_year(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_run(session, company, user.id, period_month=6)
    old = await insert_run(session, company, user.id, period_year=2025, period_month=12)
    res = await client.get(URL, params={"year": "2025"})
    assert res.status_code == 200
    assert [r["id"] for r in res.json()["data"]] == [str(old)]
