"""One employee's semesterlöneskuld on real rows, with a fixed valuation: what the reconcile service and its doors are
tested over (test_vacation_liability_reconcile.py, test_vacation_liability_routes.py)."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.models.user import User
from api.salary import vacation_liability_remeasure
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.salary.conftest import insert_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class Books:
  """Anna owes 14 000 + 4 398.80 computed; the ledger holds 10 000 on 2920 and 3 142 on 2940."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.valued: list[str] = []
    self.computed = (14000.0, 4398.8)
    self.today = today_iso_stockholm()

  async def seed(self) -> None:
    session, company, user = self.session, self.company, self.user
    year = date.fromisoformat(self.today).year
    self.employee = await insert_employee(session, company, user.id)
    self.period = await insert_period(session, company, user.id, start=date(year, 1, 1), end=date(year, 12, 31))
    for number in ("1930", "7290", "2920", "7519", "2940"):
      await insert_account(session, company, user.id, number)
    accrued = [("7290", 10000, 0), ("2920", 0, 10000), ("7519", 3142, 0), ("2940", 0, 3142)]
    await insert_entry(session, company, user.id, self.period, accrued, entry_date=date(year, 1, 1))

  async def valuation(self, session: AsyncSession, company_id: Any, as_of: str, *, in_flight_run_id: str | None = None) -> dict[str, Any]:
    self.valued.append(as_of)
    liability, avgifter = self.computed
    return {
      "as_of_date": as_of,
      "basis": "calendar",
      "vacation_year_start": "2026-01-01",
      "day_value_policy": "daily_divisor",
      "settlement_year": 2026,
      "rows": [
        {
          "employee_id": str(self.employee),
          "employee_name": "Anna Andersson",
          "vacation_rule": "sammaloneregeln",
          "liability_change_account": "7290",
          "default_dimensions": None,
          "days": {"current_year_days": 10, "saved_days": 0, "earning_days": 0, "unclosed_year_days": 0, "total_days": 10},
          "day_value_sek": liability / 10,
          "valued_days": 10,
          "earning_sek": 0,
          "day_value_basis": "current_pay",
          "variable_vacation_pay_sek": 0,
          "computed_liability_sek": liability,
          "avgifter_rate": 0.3142,
          "computed_avgifter_sek": avgifter,
        }
      ],
      "totals": {"computed_liability": liability, "computed_avgifter": avgifter},
    }

  async def ledger(self, session: AsyncSession, company_id: Any, as_of: str) -> dict[str, Any]:
    """booked_vacation_balances over the posted lines (its trial balance is reports')."""
    sql = (
      "SELECT coalesce(sum(l.credit_amount - l.debit_amount), 0) FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id "
      + "WHERE e.company_id = :c AND e.status = 'posted' AND l.account_number = :a AND e.entry_date <= CAST(:d AS date)"
    )
    held = {a: float((await session.execute(text(sql), {"c": company_id, "a": a, "d": date.fromisoformat(as_of)})).scalar_one()) for a in ("2920", "2940")}
    return {"ok": True, "data": {"booked2920": held["2920"], "booked2940": held["2940"]}}


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  books = Books(session, company, user)
  await books.seed()
  monkeypatch.setattr(vacation_liability_remeasure, "compute_vacation_liability", books.valuation)
  monkeypatch.setattr(vacation_liability_remeasure, "booked_vacation_balances", books.ledger)
  return books
