"""The record of a filed momsdeklaration, as the app knows it (src/lib/vat/filing-record.ts, issues #2746, #2786).

There is no vat_declarations table. What exists is the period's moms deadline (`deadlines`, tax_deadline_type moms_monthly /
moms_quarterly / moms_yearly): the Skatteverket kvittens cron completes it when a signed declaration is observed at
Skatteverket (status 'confirmed'), the generator preserves completed rows across regeneration, and the VAT view already read
a completed row as "the period is filed". Marking a period as filed by hand therefore completes the same row (status
'submitted'), so both filing paths leave one record that every reader agrees on.

This module is the pure half: the period <-> tax_period key mapping, the record shape, and the reference-in-notes
convention; the reads and writes live in filing_record_store.py.

A period is `{ period_type, year, period }` for every cadence. Monthly and quarterly periods are calendar periods by law (SFL
26 kap). A yearly (helårsmoms) period is the räkenskapsår, keyed like every yearly VAT period in the app: `year` is the
calendar year the räkenskapsår ENDS in and `period` is always 1. Where the räkenskapsår ends is a company fact, not part of
the key, so the functions that place a period in time (its tax_period label and its dates) also take the fiscal-year end
month of the year it names (fiscal_year_end_month_in in api.tax.deadline_config, the deadline generator's own years, so the
filing record and the deadline row can never disagree on a label). Monthly and quarterly ignore it.
"""

import re
from calendar import monthrange
from collections.abc import Iterable, Mapping
from typing import Any, Literal, TypedDict

from api.common.dates import has_ended
from api.common.zod import js_trim
from api.tax.deadline_config import get_fiscal_year_label

type VatFilingPeriodType = Literal["monthly", "quarterly", "yearly"]
type VatFilingDateProblem = Literal["VAT_FILING_PERIOD_NOT_ENDED", "VAT_FILING_DATE_BEFORE_PERIOD_END", "VAT_FILING_DATE_IN_FUTURE"]

# Deadline rows that represent a momsdeklaration, one type per cadence.
VAT_FILING_DEADLINE_TYPES: tuple[str, ...] = ("moms_monthly", "moms_quarterly", "moms_yearly")


class VatFilingRecord(TypedDict):
  deadline_id: str  # The completed deadline row that carries the record.
  period_type: VatFilingPeriodType
  year: int  # Calendar year of the period; for yearly, the year the räkenskapsår ends.
  period: int  # 1-12 for monthly, 1-4 for quarterly, 1 for yearly.
  tax_period: str  # `deadlines.tax_period`: `YYYY-MM`, `YYYY-QN`, or `YYYY` / `YYYY-1/YYYY` yearly.
  period_start: str  # First day of the declared period, `YYYY-MM-DD`.
  period_end: str  # Last day of the declared period, `YYYY-MM-DD`.
  filed_on: str  # Swedish calendar date the declaration was filed, `YYYY-MM-DD`.
  # 'skatteverket' when the kvittens cron confirmed the filing at Skatteverket (deadline status 'confirmed'); 'manual' for a
  # filing recorded by a person (the momsdeklaration page, the deadlines page, the API or MCP).
  source: Literal["skatteverket", "manual"]
  reference: str | None  # Skatteverket's reference (kvittensnummer) as typed by the user, if any.


class VatFilingPeriodKey(TypedDict):
  period_type: VatFilingPeriodType
  year: int
  period: int


def vat_filing_tax_period(period_type: VatFilingPeriodType, year: int, period: int, fiscal_year_end_month: int) -> str:
  """vatFilingTaxPeriod: `deadlines.tax_period` for a VAT period, in the deadline generator's format: `YYYY-MM` monthly,
  `YYYY-QN` quarterly, and the räkenskapsår label yearly (`YYYY`, or `YYYY-1/YYYY` for a broken year)."""
  if period_type == "monthly":
    return f"{year}-{period:02d}"
  if period_type == "quarterly":
    return f"{year}-Q{period}"
  return get_fiscal_year_label(fiscal_year_end_month, year)


def vat_filing_deadline_type(period_type: VatFilingPeriodType) -> str:
  if period_type == "monthly":
    return "moms_monthly"
  return "moms_quarterly" if period_type == "quarterly" else "moms_yearly"


_QUARTERLY = re.compile(r"([0-9]{4})-Q([1-4])")
_MONTHLY = re.compile(r"([0-9]{4})-(0[1-9]|1[0-2])")
_CALENDAR_YEAR = re.compile(r"[0-9]{4}")
_BROKEN_YEAR = re.compile(r"([0-9]{4})/([0-9]{4})")


def vat_filing_period_from_tax_period(tax_period: str | None) -> VatFilingPeriodKey | None:
  """vatFilingPeriodFromTaxPeriod: inverse of vat_filing_tax_period; None for any other tax_period label. The formats of the
  three cadences never overlap, so the label alone names the period. A yearly label names the year the räkenskapsår ends
  in."""
  if not tax_period:
    return None
  if quarterly := _QUARTERLY.fullmatch(tax_period):
    return {"period_type": "quarterly", "year": int(quarterly[1]), "period": int(quarterly[2])}
  if monthly := _MONTHLY.fullmatch(tax_period):
    return {"period_type": "monthly", "year": int(monthly[1]), "period": int(monthly[2])}
  if _CALENDAR_YEAR.fullmatch(tax_period):
    return {"period_type": "yearly", "year": int(tax_period), "period": 1}
  broken_year = _BROKEN_YEAR.fullmatch(tax_period)
  if broken_year and int(broken_year[2]) == int(broken_year[1]) + 1:
    return {"period_type": "yearly", "year": int(broken_year[2]), "period": 1}
  return None


def vat_filing_label_fiscal_year_end_month(tax_period: str, fiscal_year_end_month: int) -> int:
  """vatFilingLabelFiscalYearEndMonth: the fiscal-year end month a stored yearly label was written under. A `YYYY` label is a
  calendar räkenskapsår whatever the company says today; a `YYYY-1/YYYY` label takes the end month of the year it names, the
  only source there is (the label does not carry it)."""
  return 12 if _CALENDAR_YEAR.fullmatch(tax_period) else fiscal_year_end_month


def vat_filing_key(period_type: VatFilingPeriodType, year: int, period: int) -> str:
  """vatFilingKey: the map key for a period, `{period_type}:{year}:{period}`."""
  return f"{period_type}:{year}:{period}"


def index_vat_filings(records: Iterable[VatFilingRecord]) -> dict[str, VatFilingRecord]:
  """indexVatFilings: a filings list by period key. The newest filing wins when a period somehow carries two completed
  rows."""
  by_period: dict[str, VatFilingRecord] = {}
  for record in records:
    key = vat_filing_key(record["period_type"], record["year"], record["period"])
    existing = by_period.get(key)
    if existing is None or existing["filed_on"] < record["filed_on"]:
      by_period[key] = record
  return by_period


def vat_filing_period_range(period_type: VatFilingPeriodType, year: int, period: int, fiscal_year_end_month: int) -> dict[str, str]:
  """vatFilingPeriodRange: first and last calendar day of the period as `{start, end}`. A yearly period spans the twelve
  months ending in `fiscal_year_end_month` of `year`. A first or changed räkenskapsår may be longer or shorter (BFL 3 kap 3
  §): the filing record puts the recorded year's own first day on it, where the years are at hand
  (filing_record_store.py); the end is right either way."""
  end_month = period if period_type == "monthly" else period * 3 if period_type == "quarterly" else fiscal_year_end_month
  months = 1 if period_type == "monthly" else 3 if period_type == "quarterly" else 12
  # Month arithmetic rolls the year over, as the TS's Date did.
  start_year, start_month = divmod(year * 12 + end_month - months, 12)
  last_year, last_month = divmod(year * 12 + end_month - 1, 12)
  return {
    "start": f"{start_year}-{start_month + 1:02d}-01",
    "end": f"{last_year}-{last_month + 1:02d}-{monthrange(last_year, last_month + 1)[1]:02d}",
  }


def vat_filing_period_end(period_type: VatFilingPeriodType, year: int, period: int, fiscal_year_end_month: int) -> str:
  """vatFilingPeriodEnd: last calendar day of the period as `YYYY-MM-DD`."""
  return vat_filing_period_range(period_type, year, period, fiscal_year_end_month)["end"]


def vat_filing_date_problem(filing: Mapping[str, Any], today_iso: str, fiscal_year_end_month: int) -> VatFilingDateProblem | None:
  """vatFilingDateProblem: why a manual filing date (`{periodType, year, period, filedOn}`) cannot be recorded, or None when
  it can. Pure so the dry run, the store and the dialog validate identically: a declaration is filed after its period ends
  and never in the future (`today_iso` is the Swedish calendar date, all strings `YYYY-MM-DD`)."""
  period_end = vat_filing_period_end(filing["periodType"], filing["year"], filing["period"], fiscal_year_end_month)
  if not has_ended(period_end, today_iso):
    return "VAT_FILING_PERIOD_NOT_ENDED"
  if filing["filedOn"] <= period_end:
    return "VAT_FILING_DATE_BEFORE_PERIOD_END"
  if filing["filedOn"] > today_iso:
    return "VAT_FILING_DATE_IN_FUTURE"
  return None


# The reference rides in the deadline's free-text `notes` on its own line, behind a fixed prefix, so it survives on the
# deadlines page as readable text and can still be read back verbatim here. Only lines we wrote are ever parsed or removed;
# the user's own notes are left alone.
VAT_FILING_REFERENCE_PREFIX = "Skatteverkets referens: "


class _Keep:
  """The TS's `undefined` reference: keep whatever line is there."""


KEEP_REFERENCE = _Keep()


def parse_vat_filing_reference(notes: str | None) -> str | None:
  for line in (notes or "").split("\n"):
    if line.startswith(VAT_FILING_REFERENCE_PREFIX):
      return js_trim(line[len(VAT_FILING_REFERENCE_PREFIX) :]) or None
  return None


def with_vat_filing_reference(notes: str | None, reference: str | None | _Keep) -> str | None:
  """withVatFilingReference: rewrite the reference line inside `notes`. KEEP_REFERENCE (the TS's undefined) keeps whatever
  line is there, None (or an empty string) removes it, a string replaces it."""
  if isinstance(reference, _Keep):
    return notes
  kept = [line for line in (notes or "").split("\n") if not line.startswith(VAT_FILING_REFERENCE_PREFIX)]
  trimmed = js_trim(reference or "")
  if trimmed:
    kept.append(f"{VAT_FILING_REFERENCE_PREFIX}{trimmed}")
  return js_trim("\n".join(kept)) or None
