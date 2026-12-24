"""The räkenskapsår whose books show trade with other EU countries, for the helårsmoms due date
(CompanySettingsForDeadlines.eu_trade_fiscal_year_ends). Port of src/lib/tax/fiscal-year-eu-trade.ts, ported early by
tax.api.01.

Helårsmoms is due earlier for a year with EU trade (helarsmoms_has_eu_trade). The deadline rows once read only the
setting "Handel med andra EU-länder", so a company that bought or sold within the EU with the setting off got the later
date on the deadline list, in the calendar, the reminders, Betala via banken and the cash forecast, while the VAT close
check named the earlier one.

The nightly pass (deadline_generator.align_yearly_vat_deadlines_with_books) answers it from the books the way the
momsdeklaration does: the period's own rutor (load_vat_declaration_ledger) and the EU-trade boxes in them (has_eu_trade),
and writes each period it read to vat_eu_trade_fiscal_years, with the answer and when. The generator, the repair job's
detection and the filing record read only the periods recorded with EU trade, so they agree with each other and none of
them reads the books.

The TS read a missing table as nothing recorded (code deployed before its migration); migrations run first here.
"""

import calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.reports import service as reports
from api.tax.deadline_config import DeadlineFiscalYear, fiscal_year_end_key


def needs_eu_trade_evidence(settings: Mapping[str, Any]) -> bool:
  """Only a VAT-registered yearly filer that has not said it trades within the EU has a date the books can move: with the
  setting on it is the earlier date already, and no other period's date depends on EU trade."""
  return settings.get("vat_registered") is True and settings.get("moms_period") == "yearly" and settings.get("vat_has_eu_trade") is not True


def _last_day_iso(fy: DeadlineFiscalYear) -> str:
  return f"{fy.end_year}-{fy.end_month:02d}-{calendar.monthrange(fy.end_year, fy.end_month)[1]:02d}"


async def fiscal_years_with_eu_trade(session: AsyncSession, company_id: UUID | str, periods: Sequence[DeadlineFiscalYear], today: str) -> list[str]:
  """The keys (fiscal_year_end_key) of the given helårsmoms periods whose rutor hold EU trade, read from each period's
  first day through its last. A period that has not started yet is not read: nothing is booked in it."""
  found: list[str] = []
  for period in periods:
    if period.start > today:
      continue
    ledger = await reports.load_vat_declaration_ledger(session, company_id, period.start, _last_day_iso(period))
    if reports.has_eu_trade(ledger["rutor"]):
      found.append(fiscal_year_end_key(period))
  return found


_COLUMNS = "company_id::text AS company_id, fiscal_year_end, has_eu_trade, checked_at"


async def read_recorded_eu_trade_years(session: AsyncSession, company_id: UUID | str | None = None) -> dict[str, list[str]]:
  """Every company's periods recorded with EU trade (or one company's), keyed like eu_trade_fiscal_year_ends."""
  scope = "" if company_id is None else "AND company_id = CAST(CAST(:c AS text) AS uuid)"
  rows = await session.execute(
    text(f"SELECT {_COLUMNS} FROM vat_eu_trade_fiscal_years WHERE has_eu_trade {scope} ORDER BY company_id, fiscal_year_end"),
    {} if company_id is None else {"c": str(company_id)},
  )
  by_company: dict[str, list[str]] = {}
  for row in rows.mappings():
    by_company.setdefault(row["company_id"], []).append(row["fiscal_year_end"])
  return by_company


@dataclass(slots=True)
class EuTradeChecks:
  """What the nightly pass knows per company: the periods with EU trade, and when each period read was made."""

  recorded: dict[str, list[str]] = field(default_factory=dict)
  checked_at: dict[str, dict[str, datetime]] = field(default_factory=dict)


async def read_eu_trade_checks(session: AsyncSession) -> EuTradeChecks:
  """Every row, for the nightly pass: which periods are settled and which were read longest ago."""
  checks = EuTradeChecks()
  rows = await session.execute(text(f"SELECT {_COLUMNS} FROM vat_eu_trade_fiscal_years ORDER BY company_id, fiscal_year_end"))
  for row in rows.mappings():
    checks.checked_at.setdefault(row["company_id"], {})[row["fiscal_year_end"]] = row["checked_at"]
    if row["has_eu_trade"]:
      checks.recorded.setdefault(row["company_id"], []).append(row["fiscal_year_end"])
  return checks


async def record_eu_trade_checks(session: AsyncSession, company_id: UUID | str, checks: Mapping[str, bool], now: datetime | None = None) -> None:
  """Write what one read of the books found for each period (key: whether it has EU trade). A period with EU trade is
  recorded for good. A period without is written as checked, and never over a yes, so a later read that misses the trade
  cannot undo one that saw it. A no also stands for a read that failed: it only orders the pass's queue, and the next
  read decides."""
  if not checks:
    return
  await session.execute(
    text("""
      INSERT INTO vat_eu_trade_fiscal_years AS y (company_id, fiscal_year_end, has_eu_trade, checked_at)
      VALUES (CAST(CAST(:c AS text) AS uuid), :key, :eu, :at)
      ON CONFLICT (company_id, fiscal_year_end) DO UPDATE SET has_eu_trade = EXCLUDED.has_eu_trade, checked_at = EXCLUDED.checked_at
        WHERE EXCLUDED.has_eu_trade OR NOT y.has_eu_trade
    """),
    [{"c": str(company_id), "key": key, "eu": eu_trade, "at": now or datetime.now(UTC)} for key, eu_trade in checks.items()],
  )
