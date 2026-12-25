"""What the ports of deadline-generator.test.ts share. The TS recorded what the generator sent a mocked Supabase; here the
generator writes to the database and `World` keeps the set it replaced with (`replacements`), the statements it ran and the
clock its time budgets read."""

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

import pytest
from api.models.user import User
from api.tax import deadline_generator
from api.tax.deadline_config import CompanySettingsForDeadlines, DeadlineFiscalYear, fiscal_year_end_key
from api.tax.deadline_generator import get_expected_upcoming_deadline_keys
from api.tests.tax.deadline_settings_helpers import make_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from api.tests.tax.conftest import Clock, Database

type Row = dict[str, Any]

SETTINGS = make_settings(moms_period="monthly", pays_salaries=True)
YEARS = [2026, 2027]
"""The clock's year and the next."""
PERIOD = "2026-12"
"""Next month on the test clock (17 November 2026): always inside the horizon."""

_DERIVED = ("fiscal_years", "tax_assessment_notices", "salaried_employee_since", "eu_trade_fiscal_year_ends")


def changed(settings: Mapping[str, Any], **over: Any) -> CompanySettingsForDeadlines:
  return cast(CompanySettingsForDeadlines, {**settings, **over})


def columns_of(settings: Mapping[str, Any]) -> Row:
  """The company_settings columns, without the keys the generator derives."""
  return {key: value for key, value in settings.items() if key not in _DERIVED}


def key_of(row: Mapping[str, Any]) -> str:
  return f"{row['tax_deadline_type']}:{row['tax_period']}"


def dated_key_of(row: Mapping[str, Any]) -> str:
  return f"{key_of(row)}:{row['due_date']}"


def by_key(rows: Iterable[Row]) -> dict[str, Row]:
  return {key_of(row): row for row in rows}


def yearly(rows: Iterable[Mapping[str, Any]]) -> list[str]:
  """The helårsmoms rows as `period:due date`."""
  return [f"{row['tax_period']}:{row['due_date']}" for row in rows if row["tax_deadline_type"] == "moms_yearly"]


def rows_for(company_id: str, keys: Iterable[str], *, is_completed: bool = False, dismissed_at: str | None = None) -> list[Row]:
  """Stored rows as the repair's detection reads them, from `type:period:due date` keys (a notice's period has a colon)."""
  rows: list[Row] = []
  for key in sorted(keys):
    tax_type, rest = key.split(":", 1)
    period, due_date = rest.rsplit(":", 1)
    row = {"company_id": company_id, "tax_deadline_type": tax_type, "tax_period": period, "due_date": due_date}
    rows.append({**row, "is_completed": is_completed, "dismissed_at": dismissed_at})
  return rows


def stored_rows(company_id: UUID | str, settings: CompanySettingsForDeadlines) -> list[Row]:
  """The rows a company holds when its set is exactly what the settings expect today."""
  return rows_for(str(company_id), get_expected_upcoming_deadline_keys(settings))


class World:
  def __init__(self, session: AsyncSession, db: "Database", user: User, clock: "Clock", monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.db = db
    self.user = user
    self.clock = clock
    self.replacements: list[Row] = []
    self.statements: list[str] = []
    self.now_ms = 1_800_000_000_000.0
    self.after_replacement: Callable[[], None] | None = None
    replace = deadline_generator.replace_system_tax_deadlines
    execute = session.execute

    async def recording_replace(session: AsyncSession, company_id: Any, rows: Sequence[Row], *, from_date: str, to_date: str) -> dict[str, int]:
      self.replacements.append({"company_id": str(company_id), "rows": list(rows), "from_date": from_date, "to_date": to_date})
      result = await replace(session, company_id, rows, from_date=from_date, to_date=to_date)
      if self.after_replacement is not None:
        self.after_replacement()
      return result

    async def recording_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      self.statements.append(str(statement))
      return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(deadline_generator, "replace_system_tax_deadlines", recording_replace)
    monkeypatch.setattr(deadline_generator, "now_ms", lambda: self.now_ms)
    monkeypatch.setattr(session, "execute", recording_execute)

  def reads_of(self, table: str) -> int:
    return sum(f"FROM {table}" in statement for statement in self.statements)

  async def generate(self, company_id: UUID, settings: CompanySettingsForDeadlines, years: Sequence[int] = ()) -> list[Row]:
    """The rows the company's set was replaced with, now in the database."""
    self.statements.clear()
    result = await deadline_generator.generate_tax_deadlines_for_user(self.session, company_id, settings, years)
    rows = self.replacements[-1]["rows"]
    assert result["created"] == len(rows)
    return cast(list[Row], rows)

  async def companies(self, *settings: Mapping[str, Any], entity_type: str = "aktiebolag") -> list[UUID]:
    """A company for each of the settings, in the order the passes take them."""
    made = [await make_company(self.session, self.user, name=f"Bolag {n}", entity_type=entity_type, active=False) for n in range(len(settings))]
    made.sort(key=str)
    for company_id, row in zip(made, settings, strict=True):
      await self.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company_id})
      await self.db.settings(company_id, **columns_of(row))
    return made

  async def hold(self, company_id: UUID, rows: Iterable[Mapping[str, Any]]) -> None:
    """The company's stored deadlines."""
    for row in rows:
      await self.db.system_deadline(company_id, row["tax_deadline_type"], row["tax_period"], row["due_date"])

  async def notice(self, company_id: UUID, payment_due_date: str, decision_type: str = "final") -> str:
    period = await self.db.fiscal_period(company_id, "2025-01-01", "2025-12-31", "2025")
    values = {"decision_type": decision_type, "decision_date": "2026-09-01", "payment_due_date": payment_due_date}
    return await self.db.insert("tax_assessment_notices", company_id=company_id, user_id=self.user.id, fiscal_period_id=period, **values)

  async def employee(self, company_id: UUID, **over: Any) -> None:
    person = {"first_name": "Anna", "last_name": "Andersson", "personnummer": f"enc-{company_id}", "personnummer_last4": "1234"}
    values = {**person, "is_active": True, "employment_start": "2026-03-01", "monthly_salary": 30000, "hourly_rate": None, **over}
    await self.db.insert("employees", company_id=company_id, user_id=self.user.id, **values)

  async def kvittens(self, company_id: UUID, **over: Any) -> None:
    values: Row = {"period_year": 2026, "period_month": 10, "signerad_tid": "2026-11-07T09:15:00Z", "recorded_at": "2026-11-07T12:00:00Z", **over}
    values |= {"uuid_kvittens": f"kvittens-{len(self.statements)}", "receipt": {}, "recorded_by": "cron"}
    await self.db.insert("agi_kvittenser", company_id=company_id, **values)

  async def declaration(self, company_id: UUID, **over: Any) -> None:
    values: Row = {"period_year": 2026, "period_month": 10, "status": "submitted", "submitted_at": "2026-11-07T09:15:00Z", **over}
    await self.db.insert("agi_declarations", company_id=company_id, user_id=self.user.id, xml_content="<xml/>", individuppgifter=[], **values)

  async def recorded(self, company_id: UUID, fiscal_year_end: str, *, has_eu_trade: bool = True, checked_at: str = "2026-11-01T02:00:00Z") -> None:
    """What the nightly pass read of a helårsmoms period."""
    values = {"fiscal_year_end": fiscal_year_end, "has_eu_trade": has_eu_trade, "checked_at": checked_at}
    await self.db.insert("vat_eu_trade_fiscal_years", company_id=company_id, **values)

  async def checks(self, company_id: UUID) -> dict[str, bool]:
    rows = await self.db.rows("vat_eu_trade_fiscal_years", company_id, order="fiscal_year_end")
    return {row["fiscal_year_end"]: row["has_eu_trade"] for row in rows}


class Books:
  """The books' answer on EU trade: none unless a test says otherwise. Every read is kept."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.trade: dict[UUID, list[str]] = {}
    self.error: Exception | None = None
    self.reads: list[tuple[str, list[DeadlineFiscalYear]]] = []
    read: Callable[..., Awaitable[list[str]]] = self._read
    monkeypatch.setattr(deadline_generator, "fiscal_years_with_eu_trade", read)

  async def _read(self, _session: AsyncSession, company_id: Any, periods: Sequence[DeadlineFiscalYear], _today: str) -> list[str]:
    self.reads.append((str(company_id), list(periods)))
    if self.error is not None:
      raise self.error
    trade = self.trade.get(UUID(str(company_id)), [])
    return [key for key in map(fiscal_year_end_key, periods) if key in trade]

  def periods_read(self) -> list[tuple[str, list[str]]]:
    return [(company_id, [fiscal_year_end_key(period) for period in periods]) for company_id, periods in self.reads]
