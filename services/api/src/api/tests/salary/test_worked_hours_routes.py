"""Ports of src/app/api/salary/employees/[id]/worked-hours/__tests__/route.test.ts (15 cases) and
worked-hours/batch/__tests__/route.test.ts (18 cases). __tests__/recording-supabase.ts, the TS's recording Supabase
double, is replaced by the database itself: what it recorded is read back from salary_worked_days, and the insert
order from an AFTER INSERT log trigger.

The double also recorded writes the database refused; a refused upsert here is rolled back with its savepoint, so the
cases that counted attempted writes assert the rows that landed instead. Queued write errors are a trigger raising that
SQLSTATE.
"""

from datetime import date, time
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.salary.shift_premium_engine import compute_premium_lines
from api.tests.salary.conftest import anonymous, as_viewer, insert_employee, insert_row, insert_run, insert_run_employee, refuse, rename_table, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNKNOWN = "00000000-0000-4000-8000-000000000001"


async def start_log(session: AsyncSession) -> None:
  """Log every row that lands in salary_worked_days, in order."""
  await session.execute(text("CREATE TEMP TABLE wd_log (n serial, r jsonb)"))
  await session.execute(
    text(
      "CREATE OR REPLACE FUNCTION pg_temp.wd_log_fn() RETURNS trigger LANGUAGE plpgsql AS $$ "
      + "BEGIN INSERT INTO wd_log (r) VALUES (to_jsonb(NEW)); RETURN NEW; END $$"
    )
  )
  await session.execute(text("CREATE TRIGGER wd_log_trg AFTER INSERT ON salary_worked_days FOR EACH ROW EXECUTE FUNCTION pg_temp.wd_log_fn()"))


async def inserted_rows(session: AsyncSession) -> list[dict[str, Any]]:
  return [r for (r,) in (await session.execute(text("SELECT r FROM wd_log ORDER BY n"))).all()]


async def stored(session: AsyncSession, employee_id: UUID) -> dict[str, dict[str, Any]]:
  rows = (await session.execute(text("SELECT * FROM salary_worked_days WHERE employee_id = :e ORDER BY work_date"), {"e": employee_id})).mappings().all()
  return {r["work_date"].isoformat(): dict(r) for r in rows}


async def refuse_batch_rows(session: AsyncSession, work_date: str, message: str, errcode: str) -> None:
  """Refuse the batch's rows (hours = 8) on `work_date`."""
  await session.execute(
    text(
      "CREATE OR REPLACE FUNCTION pg_temp.wd_refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
      + f"IF NEW.work_date = DATE '{work_date}' AND NEW.hours = 8 THEN RAISE EXCEPTION '{message}' USING ERRCODE = '{errcode}'; END IF; "
      + "RETURN NEW; END $$"
    )
  )
  await session.execute(text("CREATE TRIGGER wd_refuse_trg BEFORE INSERT OR UPDATE ON salary_worked_days FOR EACH ROW EXECUTE FUNCTION pg_temp.wd_refuse()"))


async def worked_day(session: AsyncSession, company: UUID, employee_id: UUID, work_date: str, **values: Any) -> UUID:
  return await insert_row(
    session, "salary_worked_days", {"company_id": company, "employee_id": employee_id, "work_date": date.fromisoformat(work_date), "hours": 8, **values}
  )


async def hourly_employee(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_employee(session, company, user.id, salary_type="hourly", hourly_rate=200)


def make_rule(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "rule-1",
    "company_id": "company-1",
    "name": "OB natt",
    "item_type": "ob_night",
    "day_of_week": [1, 2, 3, 4, 5, 6, 7],
    "start_time": "22:00",
    "end_time": "06:00",
    "premium_percent": 70,
    "priority": 0,
    "applies_to_all_employees": True,
    "applies_to_employee_ids": [],
    "is_active": True,
    **overrides,
  }


class TestPostWorkedHours:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    assert (await anonymous(app, "POST", f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01", "hours": 8})).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01", "hours": 8})).status_code == 403

  async def test_returns_400_when_only_one_half_of_the_shift_window_is_given(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    res = await client.post(f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01", "hours": 8, "start_time": "22:00"})
    assert res.status_code == 400
    assert await stored(session, eid) == {}

  async def test_upserts_a_worked_day(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    res = await client.post(f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01", "hours": 8})
    assert res.status_code == 201, res.text
    assert res.json()["data"]["id"] == str((await stored(session, eid))["2026-07-01"]["id"])

  async def test_takes_one_scheduled_day_of_the_employee_when_the_hours_are_left_out(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id, hours_per_week=40, workdays_per_week=4)
    res = await client.post(f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01"})
    assert res.status_code == 201
    assert float((await stored(session, eid))["2026-07-01"]["hours"]) == 10

  async def test_returns_404_when_the_employee_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(f"/salary/employees/{UNKNOWN}/worked-hours", json={"work_date": "2026-07-01", "hours": 8})).status_code == 404

  async def test_returns_409_when_a_calculated_run_already_read_the_date(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    await worked_day(session, company, eid, "2026-07-01", hours=4)
    run_id = await insert_run(session, company, user.id, status="review")
    res = await client.post(f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01", "hours": 8})
    assert res.status_code == 409
    body = res.json()
    assert body["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
    assert "Återställ den till utkast" in body["error"]
    assert body["details"]["salary_run_id"] == str(run_id)
    assert body["details"]["locked_dates"] == ["2026-07-01"]
    # Nothing was touched: the stored day keeps its hours.
    assert float((await stored(session, eid))["2026-07-01"]["hours"]) == 4

  async def test_writes_start_time_and_end_time_to_the_database(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    res = await client.post(f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01", "hours": 8, "start_time": "22:00", "end_time": "06:00"})
    assert res.status_code == 201
    days = await stored(session, eid)
    assert len(days) == 1
    day = days["2026-07-01"]
    assert (float(day["hours"]), day["start_time"], day["end_time"]) == (8, time(22, 0), time(6, 0))

  async def test_stores_null_times_when_the_caller_omits_the_shift_window(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    await client.post(f"/salary/employees/{eid}/worked-hours", json={"work_date": "2026-07-01", "hours": 8})
    day = (await stored(session, eid))["2026-07-01"]
    assert (day["start_time"], day["end_time"]) == (None, None)

  async def _priced(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, body: dict[str, Any], rule: dict[str, Any]) -> list:
    eid = await hourly_employee(session, company, user)
    await client.post(f"/salary/employees/{eid}/worked-hours", json=body)
    day = (await stored(session, eid))[body["work_date"]]
    return compute_premium_lines(
      employee_id="emp-1",
      base_hourly_rate=200,
      worked_days=[
        {
          "work_date": day["work_date"].isoformat(),
          "hours": float(day["hours"]),
          "start_time": day["start_time"].strftime("%H:%M:%S") if day["start_time"] else None,
          "end_time": day["end_time"].strftime("%H:%M:%S") if day["end_time"] else None,
        }
      ],
      rules=[rule],
    )

  @pytest.mark.needs_stub("api.tax.service.is_swedish_holiday_iso")
  async def test_makes_a_night_shift_trigger_ob_natt(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    lines = await self._priced(client, session, user, company, {"work_date": "2026-07-01", "hours": 8, "start_time": "22:00", "end_time": "06:00"}, make_rule())
    assert len(lines) == 1
    assert lines[0]["itemType"] == "ob_night"
    assert lines[0]["hours"] == 8
    assert lines[0]["amount"] == 1120

  @pytest.mark.needs_stub("api.tax.service.is_swedish_holiday_iso")
  async def test_prices_a_saturday_evening_shift_on_its_real_hours(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    rule = make_rule(id="rule-weekend", name="OB helg", item_type="ob_weekend", day_of_week=[6, 7], start_time="00:00", end_time="00:00", premium_percent=100)
    lines = await self._priced(client, session, user, company, {"work_date": "2026-07-04", "hours": 5, "start_time": "18:00", "end_time": "23:00"}, rule)
    assert len(lines) == 1
    assert lines[0]["itemType"] == "ob_weekend"
    assert lines[0]["hours"] == 5
    assert lines[0]["amount"] == 1000


class TestGetWorkedHours:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    assert (await anonymous(app, "GET", f"/salary/employees/{eid}/worked-hours?from=2026-07-01&to=2026-07-31")).status_code == 401

  async def test_returns_404_when_the_employee_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(f"/salary/employees/{UNKNOWN}/worked-hours?from=2026-07-01&to=2026-07-31")).status_code == 404

  async def test_returns_400_when_the_range_is_inverted(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    assert (await client.get(f"/salary/employees/{eid}/worked-hours?from=2026-07-31&to=2026-07-01")).status_code == 400

  async def test_selects_the_shift_window_back_and_returns_it(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    await worked_day(session, company, eid, "2026-07-01", start_time=time(22, 0), end_time=time(6, 0))
    res = await client.get(f"/salary/employees/{eid}/worked-hours?from=2026-07-01&to=2026-07-31")
    assert res.status_code == 200
    body = res.json()
    assert body["data"][0]["start_time"] == "22:00:00"
    assert body["data"][0]["end_time"] == "06:00:00"
    assert body["total_hours"] == 8


VALID_BATCH = {"dates": ["2026-07-01", "2026-07-02"], "hours": 8}


class TestBatch:
  async def _post(self, client: httpx.AsyncClient, eid: UUID, body: dict[str, Any]) -> httpx.Response:
    return await client.post(f"/salary/employees/{eid}/worked-hours/batch", json=body)

  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    assert (await anonymous(app, "POST", f"/salary/employees/{eid}/worked-hours/batch", json=VALID_BATCH)).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    await as_viewer(session, company, user)
    assert (await self._post(client, eid, VALID_BATCH)).status_code == 403

  async def test_returns_400_for_an_empty_date_list(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    assert (await self._post(client, eid, {"dates": [], "hours": 8})).status_code == 400
    assert await stored(session, eid) == {}

  async def test_returns_400_when_only_one_half_of_the_shift_window_is_given(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    assert (await self._post(client, eid, {**VALID_BATCH, "end_time": "06:00"})).status_code == 400
    assert await stored(session, eid) == {}

  async def test_writes_every_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    res = await self._post(client, eid, VALID_BATCH)
    assert res.status_code == 201
    assert res.json()["data"] == {"inserted": 2, "conflicts": []}
    assert sorted(await stored(session, eid)) == ["2026-07-01", "2026-07-02"]

  async def test_takes_one_scheduled_day_when_the_hours_are_left_out_and_clears_the_calculation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await insert_employee(session, company, user.id, salary_type="hourly", hourly_rate=200, hours_per_week=40, workdays_per_week=4)
    slip = await insert_run_employee(session, company, await insert_run(session, company, user.id), eid)
    await session.execute(text("UPDATE salary_run_employees SET calculation_breakdown = '{}'::jsonb WHERE id = :id"), {"id": slip})
    res = await self._post(client, eid, {"dates": ["2026-07-02", "2026-07-01"]})
    assert res.status_code == 201
    assert [float(d["hours"]) for d in (await stored(session, eid)).values()] == [10, 10]
    assert (await row(session, "salary_run_employees", slip))["calculation_breakdown"] is None

  async def test_returns_404_when_the_employee_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(f"/salary/employees/{UNKNOWN}/worked-hours/batch", json=VALID_BATCH)).status_code == 404

  async def test_returns_409_when_a_calculated_run_already_read_a_date(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    run_id = await insert_run(session, company, user.id, status="review")
    await start_log(session)
    res = await self._post(client, eid, VALID_BATCH)
    assert res.status_code == 409
    body = res.json()
    assert body["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
    assert "Återställ den till utkast" in body["error"]
    assert body["details"]["salary_run_id"] == str(run_id)
    assert body["details"]["locked_dates"] == ["2026-07-01", "2026-07-02"]
    assert await inserted_rows(session) == []

  async def test_keeps_each_day_its_own_note(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    await worked_day(session, company, eid, "2026-07-01", notes="Inventering lager")
    await worked_day(session, company, eid, "2026-07-02", notes="Kundbesök Göteborg")
    assert (await self._post(client, eid, VALID_BATCH)).status_code == 201
    days = await stored(session, eid)
    assert days["2026-07-01"]["notes"] == "Inventering lager"
    assert days["2026-07-02"]["notes"] == "Kundbesök Göteborg"

  async def test_lets_an_explicit_batch_note_override(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    await worked_day(session, company, eid, "2026-07-01", notes="Inventering lager")
    await self._post(client, eid, {**VALID_BATCH, "notes": "Projektvecka"})
    days = await stored(session, eid)
    assert days["2026-07-01"]["notes"] == "Projektvecka"
    assert days["2026-07-02"]["notes"] == "Projektvecka"

  async def test_writes_the_shift_window_when_the_batch_supplies_one(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    await self._post(client, eid, {**VALID_BATCH, "start_time": "22:00", "end_time": "06:00"})
    for day in (await stored(session, eid)).values():
      assert (day["start_time"], day["end_time"]) == (time(22, 0), time(6, 0))

  async def test_keeps_a_stored_shift_window_when_the_batch_supplies_none(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    await worked_day(session, company, eid, "2026-07-01", start_time=time(22, 0), end_time=time(6, 0))
    await self._post(client, eid, VALID_BATCH)
    days = await stored(session, eid)
    assert (days["2026-07-01"]["start_time"], days["2026-07-01"]["end_time"]) == (time(22, 0), time(6, 0))
    assert (days["2026-07-02"]["start_time"], days["2026-07-02"]["end_time"]) == (None, None)

  async def test_keeps_a_stored_salary_run_employee_id(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    run_id = await insert_run(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid)
    await worked_day(session, company, eid, "2026-07-01", salary_run_employee_id=sre)
    await self._post(client, eid, VALID_BATCH)
    days = await stored(session, eid)
    assert days["2026-07-01"]["salary_run_employee_id"] == sre
    assert days["2026-07-02"]["salary_run_employee_id"] is None

  async def test_upserts_each_date_and_never_deletes(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await hourly_employee(session, company, user)
    previous = await worked_day(session, company, eid, "2026-07-01", hours=5, notes="Halvdag", start_time=time(8, 0), end_time=time(13, 0))
    await refuse(session, "salary_worked_days", "BEFORE DELETE")
    assert (await self._post(client, eid, VALID_BATCH)).status_code == 201
    day = (await stored(session, eid))["2026-07-01"]
    assert (day["id"], float(day["hours"]), day["notes"], day["start_time"]) == (previous, 8, "Halvdag", time(8, 0))

  async def test_reports_a_date_the_24h_cap_refuses_as_a_conflict_and_leaves_its_stored_row_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    sre = await insert_run_employee(session, company, await insert_run(session, company, user.id), eid)
    await worked_day(session, company, eid, "2026-07-01", hours=5, notes="Halvdag", salary_run_employee_id=sre, start_time=time(8, 0), end_time=time(13, 0))
    before = (await stored(session, eid))["2026-07-01"]
    await refuse_batch_rows(session, "2026-07-01", "Total tid över 24h", "23514")
    res = await self._post(client, eid, VALID_BATCH)
    assert res.status_code == 207
    data = res.json()["data"]
    assert data["inserted"] == 1
    assert [c["date"] for c in data["conflicts"]] == ["2026-07-01"]
    days = await stored(session, eid)
    assert days["2026-07-01"] == before
    assert float(days["2026-07-02"]["hours"]) == 8

  async def test_stops_at_an_unexpected_error_leaving_the_dates_after_it_untouched(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    await worked_day(session, company, eid, "2026-07-03", hours=6, notes="Kundbesök")
    await refuse_batch_rows(session, "2026-07-02", "disk full", "53100")
    res = await self._post(client, eid, {"dates": ["2026-07-01", "2026-07-02", "2026-07-03"], "hours": 8})
    assert res.status_code == 500
    assert res.json()["inserted"] == 1
    assert {d: float(v["hours"]) for d, v in (await stored(session, eid)).items()} == {"2026-07-01": 8, "2026-07-03": 6}

  async def test_aborts_without_writing_anything_when_the_register_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    await worked_day(session, company, eid, "2026-07-01", hours=4)
    await rename_table(session, "salary_worked_days")
    res = await self._post(client, eid, VALID_BATCH)
    assert res.status_code == 500
    await session.execute(text("ALTER TABLE salary_worked_days_gone RENAME TO salary_worked_days"))
    days = await stored(session, eid)
    assert list(days) == ["2026-07-01"]
    assert float(days["2026-07-01"]["hours"]) == 4

  async def test_carries_hours_on_a_booked_runs_dates_registered_from_a_draft_payslip_to_that_payslips_run(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await hourly_employee(session, company, user)
    await insert_run(session, company, user.id, period_month=7, status="booked")
    august = await insert_run(session, company, user.id, period_month=8)
    slip = await insert_run_employee(session, company, august, eid, salary_type="hourly")
    res = await self._post(client, eid, {**VALID_BATCH, "salary_run_employee_id": str(slip)})
    assert res.status_code == 201, res.text
    assert [d["carried_to_run_id"] for d in (await stored(session, eid)).values()] == [august, august]
