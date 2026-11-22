"""POST /salary/runs/{id}/calculate (port of src/app/api/salary/runs/[id]/calculate/route.ts over
api.salary.run_calculation), and src/lib/salary/__tests__/run-calculation-missing-rates.test.ts (2 cases).

The route had no TS test of its own: these cases pin its envelope (`{ data, warnings }`, the structured error with
result.status), its write requirement and what the calculation writes. Skatteverket's API is offline in every test
(tests/salary/conftest.py), so 2026 tables come from the bundled fallback, as during an outage.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog
from api.models.user import User
from api.salary import run_calculation
from api.salary.payroll_config import PayrollConfigMissingError
from api.salary.run_calculation import run_salary_calculation
from api.salary.tax_tables import _fallback_rates, lookup_tax_amount
from api.tests.salary.conftest import anonymous, as_viewer, insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNKNOWN = "00000000-0000-4000-8000-000000000001"
FALLBACK_WARNING = (
  "Skatteverkets skattetabell-API är inte nåbart: beräkningen använder lokal reservdata för 2026. "
  + "Kontrollera att Skatteverket inte publicerat ändringar innan lönekörningen bokförs."
)
DEFAULT_POLICY = {
  "partial_month": "workdays",
  "sick_rate": "daily_divisor",
  "long_leave": "workdays",
  "leave_context": "all_registered",
  "net_rounding": "up",
  "one_off_tax_rounding": "truncate",
}


async def draft(session: AsyncSession, company: UUID, user: User, *, employee: dict[str, Any] | None = None, **run: Any) -> tuple[UUID, UUID, UUID]:
  """A draft July 2026 run with one monthly employee (30 000 kr, table 33 column 1, born 1990)."""
  run_id = await insert_run(session, company, user.id, **run)
  eid = await insert_employee(
    session, company, user.id, personnummer="199001011234", monthly_salary=30000, tax_table_number=33, tax_column=1, **(employee or {})
  )
  sre = await insert_run_employee(session, company, run_id, eid)
  await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=1, sort_order=0)
  return run_id, eid, sre


async def line_items(session: AsyncSession, sre: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM salary_line_items WHERE salary_run_employee_id = :s ORDER BY sort_order, item_type"), {"s": sre})
  return [dict(r) for r in rows.mappings()]


class TestCalculateRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    res = await anonymous(app, "POST", f"/salary/runs/{run_id}/calculate")
    assert res.status_code == 401

  async def test_requires_write_access(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, sre = await draft(session, company, user)
    await as_viewer(session, company, user)
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    assert res.status_code == 403
    assert (await row(session, "salary_run_employees", sre))["gross_salary"] in (None, 0)

  async def test_returns_404_for_an_unknown_or_malformed_run(self, client: httpx.AsyncClient, company: UUID) -> None:
    for run_id in (UNKNOWN, "not-a-uuid"):
      res = await client.post(f"/salary/runs/{run_id}/calculate")
      assert res.status_code == 404
      assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"

  async def test_refuses_a_run_that_is_not_a_draft(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="review")
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    assert res.status_code == 500
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("SALARY_RUN_CALCULATE_FAILED", {"currentStatus": "review", "reason": "not_draft"})

  async def test_calculates_a_draft_run_on_the_fallback_tables(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, sre = await draft(session, company, user)
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    assert res.status_code == 200
    body = res.json()

    tax = lookup_tax_amount(33, 1, 30000, _fallback_rates(2026, 33, 1) or [])
    assert tax == 5878
    assert body["warnings"] == [FALLBACK_WARNING]
    data = body["data"]
    assert data["id"] == str(run_id)
    assert data["status"] == "draft"
    # 30 000 gross, avgifter 31.42 %, procentregeln 12 % and the avgifter on it.
    assert (data["total_gross"], data["total_tax"], data["total_net"]) == (30000, tax, 30000 - tax)
    assert (data["total_avgifter"], data["total_vacation_accrual"], data["total_employer_cost"]) == (9426, 3600, 44157.12)
    assert data["calculation_params"]["salary_calculation_policy"] == DEFAULT_POLICY
    assert data["calculation_params"]["avgifterTotal"] == 0.3142

    emp = await row(session, "salary_run_employees", sre)
    assert (float(emp["gross_salary"]), float(emp["tax_withheld"]), float(emp["net_salary"])) == (30000, tax, 30000 - tax)
    assert (emp["avgifter_category"], emp["tax_table_year"], emp["tax_table_number"], emp["tax_column"]) == ("standard", 2026, 33, 1)
    assert (float(emp["ytd_gross"]), float(emp["ytd_tax"]), float(emp["ytd_net"])) == (30000, tax, 30000 - tax)
    labels = [step["label"] for step in emp["calculation_breakdown"]["steps"]]
    assert labels[0] == "Grundlön"
    assert "Skatteavdrag (tabell 33, kolumn 1)" in labels
    table_step = next(s for s in emp["calculation_breakdown"]["steps"] if s["label"] == "Skatteavdrag (tabell 33, kolumn 1)")
    assert table_step["formula"] == "skattetabell 33, kolumn 1, inkomst 30 000 kr"
    # The display row of the base salary is refreshed to the engine's Step 1.
    assert [float(li["amount"]) for li in await line_items(session, sre) if li["item_type"] == "monthly_salary"] == [30000]

  async def test_derives_absence_rows_and_rounds_the_net_when_the_company_says_so(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, eid, sre = await draft(session, company, user)
    await session.execute(text("UPDATE company_settings SET salary_net_rounding = true WHERE company_id = :c"), {"c": company})
    await insert_row(session, "salary_absence_days", {"company_id": company, "employee_id": eid, "absence_date": _d("2026-07-07"), "absence_type": "vab", "hours": 8})
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    assert res.status_code == 200

    rows = await line_items(session, sre)
    vab = [li for li in rows if li["item_type"] == "vab"]
    # One VAB day at 30 000 / 21 = 1 428,57.
    assert [(li["description"], float(li["amount"]), li["sort_order"], li["account_number"]) for li in vab] == [("VAB (1 dagar)", -1428.57, 100, "7210")]
    emp = await row(session, "salary_run_employees", sre)
    assert float(emp["gross_salary"]) == 28571.43
    assert emp["vab_days"] == 1
    rounding = [li for li in rows if li["item_type"] == "oresavrundning"]
    assert len(rounding) == 1
    assert float(emp["net_salary"]) == float(int(float(emp["net_salary"])))
    assert 0 < float(rounding[0]["amount"]) < 1

  async def test_recalculating_replaces_the_derived_rows(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid, sre = await draft(session, company, user)
    await insert_row(session, "salary_absence_days", {"company_id": company, "employee_id": eid, "absence_date": _d("2026-07-07"), "absence_type": "vab", "hours": 8})
    assert (await client.post(f"/salary/runs/{run_id}/calculate")).status_code == 200
    assert (await client.post(f"/salary/runs/{run_id}/calculate")).status_code == 200
    assert [li["item_type"] for li in await line_items(session, sre)] == ["monthly_salary", "vab"]

  async def test_refuses_a_stored_policy_that_does_not_parse(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, _ = await draft(session, company, user)
    # A JSON null passes the table's CHECK (->> is NULL) but not the schema: only direct SQL can store it.
    await session.execute(
      text("UPDATE company_settings SET salary_calculation_policy = CAST(:p AS jsonb) WHERE company_id = :c"), {"p": '{"sick_rate": null}', "c": company}
    )
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    error = res.json()["error"]
    assert (res.status_code, error["code"]) == (400, "VALIDATION_ERROR")
    assert error["details"] == {
      "reason": "salary_calculation_policy_invalid",
      "issues": ['sick_rate: Invalid option: expected one of "daily_divisor"|"annual_hourly"'],
    }

  async def test_names_every_employee_missing_calculation_data(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, eid, _ = await draft(session, company, user)
    await session.execute(text("UPDATE employees SET tax_table_number = NULL WHERE id = :e"), {"e": eid})
    hourly = await insert_employee(session, company, user.id, first_name="Bo", last_name="Berg", salary_type="hourly", tax_table_number=33)
    await insert_run_employee(session, company, run_id, hourly, salary_type="hourly")
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    error = res.json()["error"]
    assert (res.status_code, error["code"]) == (400, "VALIDATION_ERROR")
    assert error["details"]["reason"] == "employee_data_incomplete"
    assert sorted(error["details"]["issues"]) == ["Anna Andersson: Skattetabell saknas (krävs för A-skatt)", "Bo Berg: Timlön saknas eller är 0"]

  async def test_answers_503_when_no_source_has_the_years_tax_table(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _, _ = await draft(session, company, user)
    # Point the run at 2025, a year with config (copied) but no bundled tables.
    await session.execute(
      text(
        "INSERT INTO salary_payroll_config SELECT gen_random_uuid(), 2025, avgifter_total, avgifter_alderspension, avgifter_sjukforsakring, "
        "avgifter_foraldraforsakring, avgifter_efterlevandepension, avgifter_arbetsmarknad, avgifter_arbetsskada, avgifter_allman_loneavgift, "
        "avgifter_reduced_65plus, avgifter_youth_rate, avgifter_youth_salary_cap, avgifter_vaxa_stod_rate, avgifter_vaxa_stod_cap, "
        "avgifter_minimum_annual, egenavgifter_total, slp_rate, prisbasbelopp, inkomstbasbelopp, max_pgi, sgi_ceiling, statlig_skatt_brytpunkt, "
        "traktamente_heldag, traktamente_halvdag, traktamente_natt, milersattning_egen_bil, milersattning_formansbil_fossil, "
        "milersattning_formansbil_el, kostforman_heldag, kostforman_lunch, kostforman_frukost, friskvard_cap, bilforman_slr, sjuklon_rate, "
        "karensavdrag_factor, max_karensavdrag_per_year, reduced_avgift_age, now() FROM salary_payroll_config WHERE config_year = 2026"
      )
    )
    await session.execute(text("UPDATE salary_runs SET payment_date = '2025-12-24', period_year = 2025, period_month = 12 WHERE id = :r"), {"r": run_id})
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    error = res.json()["error"]
    assert (res.status_code, error["code"]) == (503, "SALARY_RUN_TAX_TABLE_MISSING")
    assert (error["details"]["paymentYear"], error["details"]["tableNumbers"]) == (2025, [33])
    assert error["details"]["reason"].startswith("Kunde inte hämta skattetabell 33 kolumn 1 för 2025 från Skatteverket (network down).")
    assert error["details"]["reason"].endswith("Ingen lokal reservdata finns för året 2025 (reservdata finns för: 2026).")

  async def test_answers_the_payroll_config_missing_error_for_a_year_without_rates(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id, period_year=2030, period_month=1)
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("SALARY_PAYROLL_CONFIG_MISSING", {"paymentYear": 2030})

  async def test_calculates_an_empty_roster_to_zero_totals(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    res = await client.post(f"/salary/runs/{run_id}/calculate")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["total_gross"], data["total_employer_cost"]) == (0, 0)
    assert res.json()["warnings"] == []


def _d(value: str) -> Any:
  from datetime import date

  return date.fromisoformat(value)


class TestRunCalculationWithoutThePaymentYearsRates:
  """run-calculation-missing-rates.test.ts: a run paid in a year without payroll rates answers a named failure."""

  async def test_answers_salary_payroll_config_missing_with_the_payment_year(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    years: list[int] = []

    async def missing(_session: AsyncSession, year: int) -> Any:
      years.append(year)
      raise PayrollConfigMissingError(2027)

    monkeypatch.setattr(run_calculation, "load_payroll_config", missing)
    run_id = await insert_run(session, company, user.id, period_year=2027, period_month=1)
    result = await run_salary_calculation(session, company_id=company, salary_run_id=str(run_id), log=structlog.get_logger(), request_id="req_test")
    assert (result.ok, result.code, result.details, result.status) == (False, "SALARY_PAYROLL_CONFIG_MISSING", {"paymentYear": 2027}, None)
    assert years == [2027]

  async def test_lets_any_other_failure_propagate(self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    db_error = RuntimeError("connection terminated unexpectedly")

    async def broken(_session: AsyncSession, year: int) -> Any:
      raise db_error

    monkeypatch.setattr(run_calculation, "load_payroll_config", broken)
    run_id = await insert_run(session, company, user.id, period_month=9)
    with pytest.raises(RuntimeError) as err:
      await run_salary_calculation(session, company_id=company, salary_run_id=str(run_id), log=structlog.get_logger(), request_id="req_test")
    assert err.value is db_error
