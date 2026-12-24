"""Builders for salary-run fixtures (port of src/lib/salary/__tests__/payroll-fixtures.ts): rows shaped like the real
tables, with defaults a test overrides per case, plus a stand-in for Skatteverket's tax table API that serves the
bundled 2026 tables.

Accounted kept its rows in payroll-fake-db.ts. PayrollDb writes them to Postgres instead: every id a fixture names
("emp-anna") is stored as the uuid derived from it, and read back under its name, so a test and the golden fixture
spell the same ids as the TS.
"""

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
import pytest
import structlog
from api.common import fetch as fetch_module
from api.models import Model
from api.models.user import User
from api.salary import run_calculation
from api.salary.personnummer import decrypt_personnummer, encrypt_personnummer
from api.salary.rows import insert_returning, json_rows, select_rows, update_returning
from api.salary.run_calculation import RunSalaryCalculationResult, run_salary_calculation
from api.salary.tax_tables import clear_tax_table_cache
from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLES
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary.conftest import next_created_at
from api.tests.salary.owner_fakes import is_swedish_holiday_iso
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]


async def skatteverket_fetch(url: str, init: Any = None) -> httpx.Response:
  """Skatteverket's rowstore API, served from the bundled tables."""
  params = {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}
  year, table = params["år"], params["tabellnr"]
  percent_section = params["antal dgr"] == "30%"
  offset, limit = int(params.get("_offset", 0)), int(params.get("_limit", 500))
  rows = [r for r in FALLBACK_TAX_TABLES.get(int(year), {}).get(int(table), []) if (r[8] == 1) == percent_section]
  results = [
    {
      "år": year,
      "tabellnr": table,
      "inkomst fr.o.m.": str(r[0]),
      "inkomst t.o.m.": "" if r[1] == 0 else str(r[1]),
      **{f"kolumn {column}": str(r[column + 1]) for column in range(1, 7)},
    }
    for r in rows[offset : offset + limit]
  ]
  return httpx.Response(200, content=json.dumps({"results": results, "resultCount": len(rows)}), request=httpx.Request("GET", "https://skatteverket.test"))


def serve_tax_tables(monkeypatch: pytest.MonkeyPatch) -> None:
  """Skatteverket answers, and tax's holiday calendar is the TS's own while its stub stands."""
  clear_tax_table_cache()
  monkeypatch.setattr(fetch_module, "fetch", skatteverket_fetch)
  fake_if_stubbed(monkeypatch, tax_service, "is_swedish_holiday_iso", is_swedish_holiday_iso)


def employee(emp_id: str, **overrides: Any) -> Row:
  return {
    "id": emp_id,
    "first_name": emp_id,
    "last_name": "Testsson",
    "personnummer": "198504120000",
    "salary_type": "monthly",
    "employment_type": "employee",
    "employment_degree": 100,
    "employment_start": "2019-03-01",
    "monthly_salary": 30000,
    "hourly_rate": None,
    "hours_per_week": 40,
    "workdays_per_week": 5,
    "f_skatt_status": "a_skatt",
    "is_sidoinkomst": False,
    "tax_table_number": 33,
    "tax_column": 1,
    "vacation_rule": "procentregeln",
    "vacation_days_per_year": 25,
    "semestertillagg_rate": 0.0043,
    "vaxa_stod_eligible": False,
    "is_active": True,
    **overrides,
  }


def roster_row(run_id: str, emp: Row, **overrides: Any) -> Row:
  return {
    "id": f"sre-{run_id}-{emp['id']}",
    "salary_run_id": run_id,
    "employee_id": emp["id"],
    "employment_degree": emp["employment_degree"],
    "monthly_salary": emp["monthly_salary"] if emp["salary_type"] == "monthly" else 0,
    "salary_type": emp["salary_type"],
    "avgifter_rate": 0.3142,
    "tax_table_number": emp["tax_table_number"],
    "tax_column": emp["tax_column"],
    **overrides,
  }


def line(sre_id: str, line_id: str, item_type: str, description: str, amount: float, **fields: Any) -> Row:
  return {
    "id": line_id,
    "salary_run_employee_id": sre_id,
    "item_type": item_type,
    "description": description,
    "amount": amount,
    "is_taxable": True,
    "is_avgift_basis": True,
    "is_vacation_basis": True,
    "is_gross_deduction": False,
    "is_net_deduction": False,
    "sort_order": 0,
    **fields,
  }


def draft_run(run_id: str, period_year: int, period_month: int, payment_date: str, **fields: Any) -> Row:
  return {"id": run_id, "status": "draft", "period_year": period_year, "period_month": period_month, "payment_date": payment_date, **fields}


def absence(employee_id: str, rows: Sequence[tuple[Any, ...]]) -> list[Row]:
  """(date, type[, hours]) per day, 8 hours unless given."""
  return [{"employee_id": employee_id, "absence_date": day, "absence_type": kind, "hours": hours[0] if hours else 8} for day, kind, *hours in rows]


def worked(employee_id: str, rows: Sequence[tuple[Any, ...]]) -> list[Row]:
  """(date, hours[, start, end]) per day."""
  return [
    {"employee_id": employee_id, "work_date": day, "hours": hours, "start_time": times[0] if times else None, "end_time": times[1] if times else None}
    for day, hours, *times in rows
  ]


def benefit(benefit_id: str, employee_id: str, benefit_type: str, description: str, monthly_value: float, **fields: Any) -> Row:
  return {
    "id": benefit_id,
    "employee_id": employee_id,
    "benefit_type": benefit_type,
    "description": description,
    "monthly_value": monthly_value,
    "is_active": True,
    "valid_from": "2026-01-01",
    "created_at": "2026-01-02T08:00:00Z",
    **fields,
  }


def recurring(line_id: str, employee_id: str, item_type: str, description: str, amount: float, **fields: Any) -> Row:
  return {
    "id": line_id,
    "employee_id": employee_id,
    "item_type": item_type,
    "description": description,
    "amount": amount,
    "is_active": True,
    "valid_from": "2026-01-01",
    "created_at": "2026-01-02T08:00:00Z",
    **fields,
  }


def premium_rule(rule_id: str, name: str, days: list[int], start: str, end: str, percent: float | None, item_type: str, priority: int, **fields: Any) -> Row:
  return {
    "id": rule_id,
    "name": name,
    "applies_to_all_employees": True,
    "applies_to_employee_ids": [],
    "day_of_week": days,
    "start_time": start,
    "end_time": end,
    "premium_percent": percent,
    "item_type": item_type,
    "priority": priority,
    "is_active": True,
    **fields,
  }


# Parents before children.
_TABLES = (
  "employees",
  "salary_runs",
  "salary_run_employees",
  "employee_opening_balances",
  "salary_absence_days",
  "salary_worked_days",
  "shift_premium_rules",
  "employee_benefits",
  "employee_recurring_lines",
  "salary_line_items",
)
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class PayrollDb:
  """One company's payroll rows in Postgres, written and read under the names the fixture gives them. `engine_calls`
  holds each engine call of `calculate` as {input, line_items}."""

  def __init__(self, session: AsyncSession, user: User, company_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user, self.company_id = session, user, company_id
    self._names: dict[str, str] = {}
    self.engine_calls: list[Row] = []
    self._monkeypatch = monkeypatch

  @property
  def company_name(self) -> str:
    return self._names.get(str(self.company_id), str(self.company_id))

  @company_name.setter
  def company_name(self, name: str) -> None:
    self._names[str(self.company_id)] = name

  def _stored_id(self, name: str) -> str:
    stored = str(uuid5(NAMESPACE_URL, f"{self.company_id}/{name}"))
    self._names[stored] = name
    return stored

  def id_of(self, name: str) -> str:
    """The stored id of a row the fixture named."""
    return self._stored_id(name)

  def named(self, value: Any) -> Any:
    """The value with every id the fixture named spelled as the fixture spells it."""
    return json.loads(_UUID.sub(lambda m: self._names.get(m[0], m[0]), json.dumps(value)))

  async def seed(self, tables: dict[str, list[Row]]) -> None:
    ids = {row["id"]: self._stored_id(row["id"]) for rows in tables.values() for row in rows if "id" in row}
    for settings in tables.get("company_settings", []):
      saved = await update_returning(self.session, "company_settings", settings, {"company_id": self.company_id})
      assert saved.error is None and len(saved.rows) == 1
    for table in _TABLES:
      for row in tables.get(table, []):
        values = {
          key: [ids.get(v, v) for v in value] if isinstance(value, list) else ids.get(value, value) if isinstance(value, str) else value
          for key, value in row.items()
        }
        values["company_id"] = str(self.company_id)
        values.setdefault("created_at", next_created_at().isoformat())
        if "user_id" in Model.metadata.tables[table].columns:
          values["user_id"] = str(self.user.id)
        if table == "employees":
          values |= {"personnummer": encrypt_personnummer(row["personnummer"]), "personnummer_last4": row["personnummer"][-4:]}
        # A column left out keeps its default; TS rows spelled the nullable ones as null.
        inserted = await insert_returning(self.session, table, {key: value for key, value in values.items() if value is not None}, returning="company_id")
        assert inserted.error is None, inserted.error

  async def rows(self, table: str) -> list[Row]:
    result = await select_rows(self.session, table, {"company_id": self.company_id}, order="created_at, ctid")
    assert result.error is None
    return [self.named(row) for row in json_rows(result)]

  async def one(self, table: str, name: str) -> Row:
    return next(row for row in await self.rows(table) if row["id"] == name)

  async def lines(self, sre_id: str) -> list[Row]:
    return sorted((li for li in await self.rows("salary_line_items") if li["salary_run_employee_id"] == sre_id), key=lambda li: li["sort_order"])

  async def calculate(self, run_id: str) -> RunSalaryCalculationResult:
    engine: Callable[..., Row] = run_calculation.calculate_salary

    def record(input_: Row, config: Row, rates: list[Row]) -> Row:
      call = {key: value for key, value in input_.items() if key != "lineItems"}
      call |= {"personnummer": decrypt_personnummer(input_["personnummer"]), "taxRates": len(rates)}
      self.engine_calls.append({"input": call, "line_items": [dict(li) for li in input_["lineItems"]]})
      return engine(input_, config, rates)

    with self._monkeypatch.context() as patch:
      patch.setattr(run_calculation, "calculate_salary", record)
      return await run_salary_calculation(
        self.session, company_id=self.company_id, salary_run_id=self._stored_id(run_id), log=structlog.get_logger(), request_id="req_test"
      )


def hourly_line(rows: Sequence[Row]) -> list[Row]:
  return [li for li in rows if li["item_type"] == "hourly_salary"]


@pytest.fixture
def payroll_db(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> PayrollDb:
  """The test company as an empty payroll, with Skatteverket's tax tables reachable."""
  serve_tax_tables(monkeypatch)
  return PayrollDb(session, user, company, monkeypatch)


@pytest.fixture
def new_payroll(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Callable[[], Awaitable[PayrollDb]]:
  """Another empty payroll, for the tests that compare two calculations of the same rows."""

  async def make() -> PayrollDb:
    company_id = await make_company(session, user)
    await insert_returning(session, "company_settings", {"user_id": str(user.id), "company_id": str(company_id), "company_name": "Beta AB"}, returning="id")
    return PayrollDb(session, user, company_id, monkeypatch)

  return make
