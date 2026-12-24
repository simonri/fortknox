"""Port of src/lib/tax/__tests__/fiscal-year-eu-trade.test.ts. Its missing-table case (code deployed before its migration)
has no counterpart: migrations run before the code here."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.reports import service as reports
from api.tax.deadline_config import DeadlineFiscalYear
from api.tax.fiscal_year_eu_trade import (
  fiscal_years_with_eu_trade,
  needs_eu_trade_evidence,
  read_eu_trade_checks,
  read_recorded_eu_trade_years,
  record_eu_trade_checks,
)
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

EARLIER, LATER = datetime(2026, 11, 1, 3, tzinfo=UTC), datetime(2026, 11, 17, 3, tzinfo=UTC)
CALENDAR_2025 = DeadlineFiscalYear(end_year=2025, end_month=12, start="2025-01-01")
BROKEN_2026 = DeadlineFiscalYear(end_year=2026, end_month=2, start="2025-03-01")


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], Any]:
  """The rutor by period; a read adds its period."""
  rutor: dict[tuple[str, str], Any] = {}

  async def load(_session: Any, _company_id: Any, start: str, end: str) -> dict[str, Any]:
    found = rutor.setdefault((start, end), {})
    if isinstance(found, Exception):
      raise found
    return {"rutor": found}

  monkeypatch.setattr(reports, "load_vat_declaration_ledger", load)
  monkeypatch.setattr(reports, "has_eu_trade", lambda r: any(r.get(key) for key in ("ruta20", "ruta21", "ruta35", "ruta37", "ruta38", "ruta39")))
  return rutor


@pytest.mark.asyncio
class TestFiscalYearsWithEuTrade:
  async def test_reads_each_year_from_its_start_through_the_last_day_of_its_end_month(
    self, session: AsyncSession, company: UUID, ledger: dict[tuple[str, str], Any]
  ) -> None:
    ledger[("2025-03-01", "2026-02-28")] = {"ruta21": 448.41}
    assert await fiscal_years_with_eu_trade(session, company, [CALENDAR_2025, BROKEN_2026], "2026-11-17") == ["2026-02"]
    assert list(ledger) == [("2025-03-01", "2026-02-28"), ("2025-01-01", "2025-12-31")]

  async def test_does_not_read_a_year_that_has_not_started(self, session: AsyncSession, company: UUID, ledger: dict[tuple[str, str], Any]) -> None:
    year = DeadlineFiscalYear(end_year=2027, end_month=12, start="2027-01-01")
    assert await fiscal_years_with_eu_trade(session, company, [year], "2026-12-31") == []
    assert ledger == {}

  async def test_raises_on_a_failed_read(self, session: AsyncSession, company: UUID, ledger: dict[tuple[str, str], Any]) -> None:
    ledger[("2025-01-01", "2025-12-31")] = RuntimeError("statement timeout")
    with pytest.raises(RuntimeError, match="statement timeout"):
      await fiscal_years_with_eu_trade(session, company, [CALENDAR_2025], "2026-11-17")


def test_only_a_vat_registered_yearly_filer_that_has_not_said_it_trades_within_the_eu_needs_the_books() -> None:
  filer = {"vat_registered": True, "moms_period": "yearly", "vat_has_eu_trade": False}
  assert needs_eu_trade_evidence(filer) is True
  for over in ({"vat_has_eu_trade": True}, {"moms_period": "quarterly"}, {"moms_period": None}, {"vat_registered": False}):
    assert needs_eu_trade_evidence({**filer, **over}) is False


@pytest.mark.asyncio
class TestTheRecordedYears:
  async def test_reads_the_periods_recorded_with_eu_trade_grouped_by_company_or_one_companys(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    await record_eu_trade_checks(session, company, {"2025-12": True, "2024-12": True, "2026-12": False}, EARLIER)
    await record_eu_trade_checks(session, other, {"2026-06": True}, EARLIER)
    recorded = {str(company): ["2024-12", "2025-12"], str(other): ["2026-06"]}
    assert await read_recorded_eu_trade_years(session) == recorded
    assert await read_recorded_eu_trade_years(session, company) == {str(company): recorded[str(company)]}

  async def test_raises_when_the_read_fails(self, session: AsyncSession, broken_statement: Callable[[str], None]) -> None:
    broken_statement("vat_eu_trade_fiscal_years")
    with pytest.raises(DBAPIError):
      async with session.begin_nested():
        await read_recorded_eu_trade_years(session)

  async def test_gives_the_pass_every_period_read_with_and_without_eu_trade_and_when(self, session: AsyncSession, company: UUID) -> None:
    await record_eu_trade_checks(session, company, {"2025-12": True}, EARLIER)
    await record_eu_trade_checks(session, company, {"2026-12": False}, LATER)
    checks = await read_eu_trade_checks(session)
    assert checks.recorded == {str(company): ["2025-12"]}
    assert checks.checked_at == {str(company): {"2025-12": EARLIER, "2026-12": LATER}}


@pytest.mark.asyncio
class TestRecordEuTradeChecks:
  async def rows(self, session: AsyncSession, company: UUID) -> list[tuple[Any, ...]]:
    result = await session.execute(
      text("SELECT fiscal_year_end, has_eu_trade, checked_at FROM vat_eu_trade_fiscal_years WHERE company_id = :c ORDER BY 1"), {"c": company}
    )
    return [tuple(row) for row in result]

  async def test_records_a_period_with_eu_trade_for_good_over_an_earlier_no(self, session: AsyncSession, company: UUID) -> None:
    await record_eu_trade_checks(session, company, {"2026-12": False}, EARLIER)
    await record_eu_trade_checks(session, company, {"2026-12": True}, LATER)
    assert await self.rows(session, company) == [("2026-12", True, LATER)]

  async def test_writes_a_period_without_eu_trade_as_read_and_never_over_a_yes(self, session: AsyncSession, company: UUID) -> None:
    await record_eu_trade_checks(session, company, {"2025-12": True, "2026-12": False}, EARLIER)
    await record_eu_trade_checks(session, company, {"2025-12": False, "2026-12": False}, LATER)
    assert await self.rows(session, company) == [("2025-12", True, EARLIER), ("2026-12", False, LATER)]

  async def test_writes_nothing_for_no_periods(self, session: AsyncSession, company: UUID, broken_statement: Callable[[str], None]) -> None:
    broken_statement("vat_eu_trade_fiscal_years")
    await record_eu_trade_checks(session, company, {})

  async def test_raises_on_a_failed_write(self, session: AsyncSession, company: UUID, broken_statement: Callable[[str], None]) -> None:
    broken_statement("vat_eu_trade_fiscal_years")
    with pytest.raises(DBAPIError):
      async with session.begin_nested():
        await record_eu_trade_checks(session, company, {"2026-12": True})
