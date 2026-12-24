"""The filed momsdeklaration a date lies in (src/lib/vat/filed-period-for-date.ts).

Filing freezes nothing (filed_period_changes.py): while the period is open, a verifikat dated inside a filed period still
posts, and the declaration Skatteverket holds then differs from the books until a corrected one is filed. A door that books
on a date asks here before it books, so the person or the agent is told while the date can still be changed. What they do
about it is their call.

A record declares its own range (a helårsmoms record spans its räkenskapsår), so the record holding the date answers for
every cadence. Where two records hold one date (a period marked by hand under two cadences), the one filed last answers: it
is the newest declaration on record for that day.
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class FiledVatPeriod(TypedDict):
  """What a warning names about a filed period."""

  tax_period: str  # `deadlines.tax_period`: `YYYY-MM`, `YYYY-QN`, or the yearly label.
  period_start: str
  period_end: str
  filed_on: str  # Swedish calendar date the declaration was filed, `YYYY-MM-DD`.


def filed_vat_period_of_date(filings: Sequence[Mapping[str, Any]], date: str) -> FiledVatPeriod | None:
  """filedVatPeriodOfDate: the filed period holding `date` (`YYYY-MM-DD`), or None when none does."""
  found: Mapping[str, Any] | None = None
  for filing in filings:
    if not filing["period_start"] <= date <= filing["period_end"]:
      continue
    if found is None or filing["filed_on"] > found["filed_on"]:
      found = filing
  if found is None:
    return None
  return {"tax_period": found["tax_period"], "period_start": found["period_start"], "period_end": found["period_end"], "filed_on": found["filed_on"]}


async def filed_vat_periods_of_dates(session: AsyncSession, company_id: UUID | str, dates: Sequence[str]) -> dict[str, FiledVatPeriod]:
  """filedVatPeriodsOfDates: the filed period of each date that lies in one, in one read of the filing record. A date
  outside every filed period has no entry. Raises when the record cannot be read: the caller decides whether that stops its
  door."""
  from api.vat.filing_record_store import list_vat_filings

  wanted = [date for date in dict.fromkeys(dates) if date]
  if not wanted:
    return {}
  filings = await list_vat_filings(session, company_id)
  return {date: period for date in wanted if (period := filed_vat_period_of_date(filings, date)) is not None}


def distinct_filed_vat_periods(found: Mapping[str, FiledVatPeriod]) -> list[FiledVatPeriod]:
  """distinctFiledVatPeriods: the distinct filed periods a set of dates lies in, earliest period first: what a door that
  writes on several dates names to its user."""
  by_period: dict[str, FiledVatPeriod] = {}
  for period in found.values():
    by_period.setdefault(period["tax_period"], period)
  return sorted(by_period.values(), key=lambda period: period["period_start"])
