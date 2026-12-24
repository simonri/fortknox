"""Static configuration of all Swedish tax deadlines (Skatteverket), on Skatteverket's official deadline schedule (port
of src/lib/tax/deadline-config.ts, ported early by tax.api.01).

The TS built local-time Dates that only ever hold whole days; calendar dates and ISO strings here. A DeadlineInstance
keeps the TS's 0-indexed month.
"""

import calendar
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Literal, NotRequired, TypedDict

from api.bookkeeping.suggest_fiscal_period import next_fiscal_year_range
from api.common.dates import add_days_iso
from api.companies.company_helpers import is_declared_first_fiscal_year_name
from api.companies.entity_type import files_income_return, fiscal_year_locked_to_calendar, is_entity_type, prepares_forenklat_arsbokslut
from api.reports.service import helarsmoms_has_eu_trade
from api.tax.annual_report_deadlines import ANNUAL_MEETING_MONTHS, BOLAGSVERKET_FILING_MONTHS, last_day_months_after_year_end
from api.tax.swedish_holidays import get_next_banking_day, is_banking_day


class TaxAssessmentNoticeForDeadline(TypedDict):
  id: str
  fiscal_period_name: str
  decision_type: Literal["final", "reassessment"]
  payment_due_date: str


class FiscalYearForDeadlines(TypedDict):
  """One fiscal_periods row: its first and last day, YYYY-MM-DD."""

  start: str
  end: str
  # The company was created in this räkenskapsår and said it was its first (is_declared_first_fiscal_year_name): no
  # year came before it, kept here or elsewhere.
  declared_first: NotRequired[bool]


class CompanySettingsForDeadlines(TypedDict):
  """The subset of company settings deadline generation needs, and what the generator derives. A derived key that is
  absent (the TS's undefined) is not resolved: the generator resolves it."""

  entity_type: str
  moms_period: Literal["monthly", "quarterly", "yearly"] | None
  f_skatt: bool
  preliminary_tax_monthly: Any
  # The first förfallodag of the debiterad preliminärskatt (YYYY-MM-DD), from Skatteverket's decision: the f_skatt rows
  # start in its month. None: every month gets its row.
  preliminary_tax_first_due_date: NotRequired[str | None]
  vat_registered: bool
  pays_salaries: bool
  # None = never attested; the generator falls back to pays_salaries, so rows saved before the registration flag
  # existed keep their deadlines.
  employer_registered: bool | None
  employer_seasonal: bool
  fiscal_year_start_month: int  # 1-12
  vat_taxable_base_over_40m: bool
  vat_has_eu_trade: bool
  vat_filing_method: Literal["electronic", "paper"]
  periodisk_sammanstallning_enabled: bool
  periodisk_sammanstallning_period: Literal["monthly", "quarterly"]
  periodisk_sammanstallning_filing_method: Literal["electronic", "paper"]
  kontrolluppgifter_enabled: bool
  rot_rut_enabled: bool
  oss_enabled: bool
  ioss_enabled: bool
  intrastat_enabled: bool
  punktskatt_enabled: bool
  fyllnadsinbetalning_enabled: bool
  # Derived: distinct years with paid ROT/RUT invoices (a begäran deadline for year Y only exists when Y actually has
  # ROT/RUT payments, Lag 2009:194 8 §). Absent in pure-settings contexts (backfill detection), where rot_rut_begaran
  # rows are simply never expected.
  rot_rut_payment_years: NotRequired[list[int]]
  # Derived from active tax_assessment_notices rows by the generator.
  tax_assessment_notices: NotRequired[list[TaxAssessmentNoticeForDeadline]]
  # Derived: the company's fiscal_periods. Where they exist they decide which räkenskapsår there are, and the years not
  # created yet chain from them (fiscal_years_ending_in). An empty list leaves the schedule to fiscal_year_start_month.
  fiscal_years: NotRequired[list[FiscalYearForDeadlines]]
  # Derived: the earliest employment_start (YYYY-MM-DD) among the company's active employees with a monthly salary or
  # hourly rate set; None when there is none. Employer evidence for the AGI rows while neither employer flag is attested.
  salaried_employee_since: NotRequired[str | None]
  # Derived: the helårsmoms periods the nightly job saw trade with other EU countries in, while the company has not said
  # so (vat_has_eu_trade), as vat_eu_trade_fiscal_years records them: keyed by the month the period ends (YYYY-MM,
  # fiscal_year_end_key of helarsmoms_period_of). Their helårsmoms takes the earlier EU-trade date.
  eu_trade_fiscal_year_ends: NotRequired[Sequence[str]]
  # Derived: the helårsmoms periods whose EU-trade date has passed, keyed like eu_trade_fiscal_year_ends, with the
  # EU-trade answer their open row was placed by. Once the earlier date has passed, no later answer moves the row (the
  # generator writes no row in the past): a row on that date stays the period's row, a row still ahead stays on the
  # later date. Read from the open rows by the generator and the repair's detection alike
  # (helarsmoms_settled_by_open_rows). Absent or None: none.
  helarsmoms_settled: NotRequired[Mapping[str, bool] | None]


@dataclass(frozen=True, slots=True)
class DeadlineInstance:
  """A specific instance of a deadline."""

  day: int
  month: int  # 0-indexed
  year: int
  period: str  # e.g. "2025-Q1", "2025-01", "2025"
  period_label: str  # human-readable, e.g. "Q1 2025", "januari 2025"
  tax_assessment_notice_id: str | None = None

  @property
  def raw_date(self) -> date:
    """`new Date(year, month, day)`."""
    return date(self.year, self.month + 1, 1) + timedelta(days=self.day - 1)


@dataclass(frozen=True, slots=True)
class DeadlineFiscalYear:
  """A räkenskapsår a yearly deadline is computed from."""

  end_year: int
  """Calendar year the räkenskapsår ends in."""
  end_month: int
  """Month (1-12) it ends in, on the month's last day (BFL 3 kap.)."""
  start: str
  """First day, YYYY-MM-DD."""


type GenerateDates = Callable[[int, CompanySettingsForDeadlines], list[DeadlineInstance]]


@dataclass(frozen=True, slots=True)
class TaxDeadlineConfig:
  """Configuration for a single tax deadline type."""

  type: str
  title_template: str
  description: str
  condition: Callable[[CompanySettingsForDeadlines], bool]
  priority: Literal["critical", "important", "normal"]
  # All instances for a year.
  generate_dates: GenerateDates
  # The report type the row links to.
  linked_report_type: str | None = None
  # EU-law deadlines (OSS/IOSS) do not move to the next banking day: the last day of the month stands even on weekends
  # and holidays. Also set for dates that are already computed as banking days (Intrastat).
  skip_banking_day_adjustment: bool = False


# ── employer evidence ────────────────────────────────────────────────────────────────────────────────────────


def is_agi_employer(settings: CompanySettingsForDeadlines) -> bool:
  """Whether the company gets the monthly AGI rows (and the storföretag payment row). An attested employer_registered
  decides in both directions: a registered employer files every month (SFL 26 kap. 3 §) and an explicit false is the
  user's own answer. Never attested, pays_salaries decides, and without it an active employee with a salary set does
  (crm#1790): the flags only follow the ledger once a salary run is booked, so a company that set up its first employee
  got no AGI reminder until then."""
  registered = settings.get("employer_registered")
  if registered is not None:
    return registered
  return bool(settings.get("pays_salaries")) or _employee_evidence_agi_start(settings) is not None


def _employee_evidence_agi_start(settings: CompanySettingsForDeadlines) -> str | None:
  """The first AGI period (YYYY-MM) when only an employee record, not a flag, makes the company an employer: no salary
  is paid for a month before anyone is employed, so the rows start at the earliest employment month. None when a flag
  decides (every period counts) or there is no such employee."""
  if settings.get("employer_registered") is not None or settings.get("pays_salaries"):
    return None
  since = settings.get("salaried_employee_since")
  return since[:7] if since else None


def _from_employee_evidence_start(instances: list[DeadlineInstance], settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  start = _employee_evidence_agi_start(settings)
  return instances if start is None else [i for i in instances if i.period >= start]


def fiscal_year_for_deadlines(row: Mapping[str, Any]) -> FiscalYearForDeadlines:
  """One fiscal_periods row (name, period_start, period_end; ISO dates) as the deadline schedule reads it."""
  year: FiscalYearForDeadlines = {"start": row["period_start"], "end": row["period_end"]}
  if is_declared_first_fiscal_year_name(row["name"]):
    year["declared_first"] = True
  return year


# ── the räkenskapsår ─────────────────────────────────────────────────────────────────────────────────────────


def _nth_banking_day_of_month(year: int, month: int, n: int) -> int:
  """Day-of-month of the nth Swedish banking day in a (0-indexed) month, 1-based n. Used for Intrastat, whose SCB
  reporting dates follow the ~10th working day of the month after the reference month."""
  count = 0
  for day in range(1, _last_day_of_month(year, month + 1) + 1):
    if is_banking_day(date(year, month + 1, day)):
      count += 1
      if count == n:
        return day
  # A month always has more than 10 banking days; never reached.
  return 28


def get_fiscal_year_label(fiscal_year_end_month: int, fiscal_year_end_year: int) -> str:
  """The räkenskapsår label a yearly deadline carries as its tax_period and title: `YYYY` for a calendar year,
  `YYYY-1/YYYY` for a broken one. Keyed by the calendar year the räkenskapsår ENDS in, like every yearly VAT period."""
  return f"{fiscal_year_end_year}" if fiscal_year_end_month == 12 else f"{fiscal_year_end_year - 1}/{fiscal_year_end_year}"


def _bound_to_calendar_year(settings: Mapping[str, Any]) -> bool:
  entity_type = settings.get("entity_type")
  return is_entity_type(entity_type) and fiscal_year_locked_to_calendar(entity_type)


def _fiscal_year_end_month_for(settings: Mapping[str, Any]) -> int | None:
  """Month (1-12) the company's räkenskapsår ends, or None when it cannot be known. A form bound to the calendar year
  (enskild firma, BFL 3 kap 1 §) ends in December whatever fiscal_year_start_month says; every other form ends the month
  before its configured start month.

  Helårsmoms is declared per beskattningsår, which is the räkenskapsår (SFL 26 kap 10-11 §§), so this month is what
  places a yearly VAT period: the generator's label, the filing record's key and the period's last day."""
  if _bound_to_calendar_year(settings):
    return 12
  start = settings.get("fiscal_year_start_month")
  if start is None or start != int(start) or start < 1 or start > 12:
    return None
  return 12 if start == 1 else int(start) - 1


_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _iso_date(year: int, month: int, day: int) -> str:
  return f"{year}-{month:02d}-{day:02d}"


def _last_day_of_month(year: int, month: int) -> int:
  """Last day of a 1-12 month."""
  return calendar.monthrange(year, month)[1]


def _year_month(iso: str) -> tuple[int, int]:
  return int(iso[:4]), int(iso[5:7])


def _twelve_month_start(end: str) -> str:
  """First day of the twelve-month räkenskapsår ending on `end`."""
  year, month = _year_month(end)
  return _iso_date(year, 1, 1) if month == 12 else _iso_date(year - 1, month + 1, 1)


def _recorded_fiscal_years(settings: Mapping[str, Any]) -> list[FiscalYearForDeadlines]:
  return sorted(
    (fy for fy in settings.get("fiscal_years") or [] if _ISO_DATE.fullmatch(fy["start"]) and _ISO_DATE.fullmatch(fy["end"]) and fy["start"] <= fy["end"]),
    key=lambda fy: fy["start"],
  )


def fiscal_years_ending_in(end_years: Sequence[int], settings: Mapping[str, Any]) -> list[DeadlineFiscalYear]:
  """The räkenskapsår ending in any of `end_years`, which is what every yearly deadline (årsstämma, årsredovisning,
  INK2/INK3, helårsmoms, fyllnadsinbetalning) is computed from:

  1. Every recorded fiscal period is a räkenskapsår, whatever its length: a first year may be shorter than twelve months
     or extended up to 18 (BFL 3 kap.), so its own end date counts, not one derived from fiscal_year_start_month.
  2. Before the first recorded period, only the year ending the day before it can exist, and only when the first one
     starts on the 1st. A räkenskapsår starts mid-month only when bokföringsskyldigheten begins (BFL 3 kap. 1 and 3 §§),
     so a first period starting mid-month has no predecessor. One starting on the 1st may follow years kept elsewhere;
     that year's obligations are real and stay, unless the company declared the period its first räkenskapsår.
  3. Where nothing is recorded after a recorded year, the next years chain from it (next_fiscal_year_range): the years
     not created yet, and a gap between two recorded years. One that would run into a recorded period never existed. A
     year is re-laid by recording it, not by the setting.

  Without recorded periods this is the twelve-month schedule from fiscal_year_start_month alone."""
  recorded = _recorded_fiscal_years(settings)
  found: dict[str, DeadlineFiscalYear] = {}

  def add(end: str, start: str) -> None:
    year, month = _year_month(end)
    if year in end_years:
      found.setdefault(end[:7], DeadlineFiscalYear(end_year=year, end_month=month, start=start))

  if not recorded:
    end_month = _fiscal_year_end_month_for(settings) or 12
    for end_year in end_years:
      end = _iso_date(end_year, end_month, _last_day_of_month(end_year, end_month))
      add(end, _twelve_month_start(end))

  for fy in recorded:
    add(fy["end"], fy["start"])

  if recorded and recorded[0]["start"].endswith("-01") and not recorded[0].get("declared_first"):
    end = add_days_iso(recorded[0]["start"], -1)
    add(end, _twelve_month_start(end))

  horizon = f"{max(end_years)}-12-31"
  for index, fy in enumerate(recorded):
    next_recorded = recorded[index + 1]["start"] if index + 1 < len(recorded) else None
    year = next_fiscal_year_range(fy["end"])
    while year["end"] <= horizon and (next_recorded is None or year["end"] < next_recorded):
      add(year["end"], year["start"])
      year = next_fiscal_year_range(year["end"])

  return sorted(found.values(), key=lambda fy: (fy.end_year, fy.end_month))


def fiscal_year_end_month_in(year: int, settings: Mapping[str, Any]) -> int:
  """Month (1-12) the räkenskapsår named by `year` ends, `year` being the calendar year it ends in: the key of a
  helårsmoms period. The later one when an omläggning ends two in one calendar year; the settings month when no year
  ends in `year`; December when that is not configured either.

  Always December for a form bound to the calendar year, whatever a stored year says: the generator labels that form's
  helårsmoms by the calendar year (get_vat_deadline_for_period), so an enskild firma imported on broken years keeps one
  key for its filing and its deadline row."""
  if _bound_to_calendar_year(settings):
    return 12
  years = fiscal_years_ending_in([year], settings)
  return years[-1].end_month if years else _fiscal_year_end_month_for(settings) or 12


def fiscal_year_end_month_on(day: str, settings: Mapping[str, Any]) -> int:
  """Month (1-12) the räkenskapsår running on `day` (YYYY-MM-DD) ends. Before the first recorded year and in the rest of
  a gap no year runs: the settings month, else December. December for a form bound to the calendar year, as in
  fiscal_year_end_month_in."""
  if _bound_to_calendar_year(settings):
    return 12
  year = int(day[:4])
  for fy in fiscal_years_ending_in([year, year + 1, year + 2], settings):
    if fy.start <= day <= _iso_date(fy.end_year, fy.end_month, _last_day_of_month(fy.end_year, fy.end_month)):
      return fy.end_month
  return _fiscal_year_end_month_for(settings) or 12


def bookkeeping_start_for(settings: Mapping[str, Any]) -> str | None:
  """The day the company's bookkeeping began, when its recorded fiscal periods prove it: the first one starts mid-month,
  which only a company's first räkenskapsår does (BFL 3 kap. 1 and 3 §§), or the company declared it its first. Any other
  first period starting on the 1st may follow years kept elsewhere, so it proves nothing and None is returned."""
  recorded = _recorded_fiscal_years(settings)
  if not recorded:
    return None
  first = recorded[0]
  return first["start"] if first.get("declared_first") or not first["start"].endswith("-01") else None


_MONTHLY = re.compile(r"([0-9]{4})-([0-9]{2})")
_QUARTERLY = re.compile(r"([0-9]{4})-Q([1-4])")


def _reporting_period_end(period: str) -> str | None:
  """Last day (YYYY-MM-DD) of a monthly (`YYYY-MM`) or quarterly (`YYYY-Qn`) reporting period; None for every other
  period label (yearly, notices)."""
  if monthly := _MONTHLY.fullmatch(period):
    year, month = int(monthly.group(1)), int(monthly.group(2))
  elif quarterly := _QUARTERLY.fullmatch(period):
    year, month = int(quarterly.group(1)), int(quarterly.group(2)) * 3
  else:
    return None
  if not 1 <= month <= 12:
    return None
  return _iso_date(year, month, _last_day_of_month(year, month))


# ── momsdeklaration ──────────────────────────────────────────────────────────────────────────────────────────


def _annual_vat_deadline(end_month: int, end_year: int, *, entity_type: Any, eu_trade: bool, filing_method: str | None) -> tuple[int, int, int]:
  """(day, 0-indexed month, year).

  Enskild firma (calendar year only, BFL 3 kap.): without EU trade the annual momsdeklaration follows the income tax
  return (12 May); with EU trade it is due 26 February (26 kap. 33-33a §§ SFL, Skatteverket's published helårsmoms
  schedule). Every juridisk person (AB, ideell förening) follows the räkenskapsår schedule."""
  if fiscal_year_locked_to_calendar(entity_type):
    return (26, 1, end_year + 1) if eu_trade else (12, 4, end_year + 1)

  if eu_trade:
    # A 26 December due date lands on annandag jul; the banking-day adjustment moves it to Skatteverket's published
    # 27th (or later).
    return 26, (end_month + 1) % 12, end_year + (1 if end_month >= 11 else 0)

  paper = filing_method == "paper"
  if end_month <= 4:
    return 12, 10 if paper else 11, end_year
  if end_month <= 6:
    return (27, 11, end_year) if paper else (17, 0, end_year + 1)
  if end_month <= 8:
    return 12, 2 if paper else 3, end_year + 1
  return 12 if paper else 17, 6 if paper else 7, end_year + 1


def get_vat_deadline_for_period(
  period_type: Literal["monthly", "quarterly", "yearly"], year: int, period: int, settings: Mapping[str, Any]
) -> DeadlineInstance | None:
  """The raw statutory VAT filing date for one reporting period. Banking-day adjustment is deliberately left to callers,
  matching the other deadline configs whose generated instances are adjusted by the generator."""
  if period_type == "monthly":
    if not 1 <= period <= 12:
      return None
    month = period - 1
    over_40m = bool(settings.get("vat_taxable_base_over_40m"))
    years, deadline_month = divmod(month + (1 if over_40m else 2), 12)
    return DeadlineInstance(
      day=26 if over_40m else (17 if deadline_month in (0, 7) else 12),
      month=deadline_month,
      year=year + years,
      period=f"{year}-{period:02d}",
      period_label=_month_label(month, year),
    )

  if period_type == "quarterly":
    if not 1 <= period <= 4:
      return None
    day, month, due_year = ((12, 4, year), (17, 7, year), (12, 10, year), (12, 1, year + 1))[period - 1]
    return DeadlineInstance(day=day, month=month, year=due_year, period=f"{year}-Q{period}", period_label=f"Q{period} {year}")

  if period != 1:
    return None
  entity_type = settings.get("entity_type")
  if not is_entity_type(entity_type):
    return None
  eu_trade = settings.get("vat_has_eu_trade")
  if not isinstance(eu_trade, bool):
    return None
  filing_method = settings.get("vat_filing_method")
  if not fiscal_year_locked_to_calendar(entity_type) and not eu_trade and filing_method not in ("electronic", "paper"):
    return None

  end_month = _fiscal_year_end_month_for(settings)
  if end_month is None:
    return None
  day, month, due_year = _annual_vat_deadline(end_month, year, entity_type=entity_type, eu_trade=eu_trade, filing_method=filing_method)
  label = get_fiscal_year_label(end_month, year)
  return DeadlineInstance(day=day, month=month, year=due_year, period=label, period_label=label)


def fiscal_year_end_key(fy: DeadlineFiscalYear) -> str:
  """The key a helårsmoms period is known by in eu_trade_fiscal_year_ends: the month it ends, YYYY-MM."""
  return f"{fy.end_year}-{fy.end_month:02d}"


def helarsmoms_period_of(fy: DeadlineFiscalYear, settings: Mapping[str, Any]) -> DeadlineFiscalYear:
  """The period a räkenskapsår's helårsmoms declares, as get_vat_deadline_for_period dates it: the räkenskapsår itself,
  and for a form bound to the calendar year (enskild firma) the calendar year it ends in, whatever a stored year says,
  the key fiscal_year_end_month_in gives the filing record."""
  if not _bound_to_calendar_year(settings):
    return fy
  return DeadlineFiscalYear(end_year=fy.end_year, end_month=12, start=_iso_date(fy.end_year, 1, 1))


def helarsmoms_deadline(fy: DeadlineFiscalYear, settings: Mapping[str, Any], eu_trade: bool) -> DeadlineInstance | None:
  """A räkenskapsår's helårsmoms deadline, with or without the EU-trade date: the one placement the generator, the
  repair's detection and the nightly pass read (deadline_generator)."""
  return get_vat_deadline_for_period(
    "yearly", fy.end_year, 1, {**settings, "fiscal_year_start_month": 1 if fy.end_month == 12 else fy.end_month + 1, "vat_has_eu_trade": eu_trade}
  )


def _annual_vat_dates(deadline_year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  """Helårsmoms is declared per beskattningsår, the räkenskapsår (SFL 26 kap. 10-11 §§): an extended first year is one
  period, dated by its own end. EU trade the nightly job saw in that period's rutor dates it as the setting would
  (eu_trade_fiscal_year_ends), until the earlier date has passed: then the period's open row stays where it is
  (helarsmoms_settled)."""
  results: list[DeadlineInstance] = []
  settled = settings.get("helarsmoms_settled") or {}
  recorded = settings.get("eu_trade_fiscal_year_ends") or ()
  for fy in fiscal_years_ending_in([deadline_year - 1, deadline_year], settings):
    key = fiscal_year_end_key(helarsmoms_period_of(fy, settings))
    eu_trade = settled[key] if key in settled else helarsmoms_has_eu_trade(settings.get("vat_has_eu_trade"), key in recorded)
    instance = helarsmoms_deadline(fy, settings, eu_trade)
    if instance is not None and instance.year == deadline_year:
      results.append(instance)
  return results


# ── income tax returns, årsredovisning and stämma ────────────────────────────────────────────────────────────


def _ink2_deadline(end_month: int, end_year: int) -> tuple[int, int, int]:
  """Skatteverket's digital filing lookup, (day, 0-indexed month, year): räkenskapsår ending January-April 1 December the
  same year, May-June 15 January, July-August 1 April and September-December 1 August the year after."""
  if 1 <= end_month <= 4:
    return 1, 11, end_year
  if 5 <= end_month <= 6:
    return 15, 0, end_year + 1
  if 7 <= end_month <= 8:
    return 1, 3, end_year + 1
  return 1, 7, end_year + 1


def _ink2_digital_filing_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  """Digital INK2 filing deadline per Skatteverket's lookup table for juridiska personer (SFL 32 kap. 2 § with the
  digital-filing extension), keyed on the fiscal year end month. Shared by the aktiebolag and ekonomisk förening rules:
  same return, same schedule, form-specific labels."""
  # A deadline in `year` belongs to a räkenskapsår ending in year-1 or year.
  results: list[DeadlineInstance] = []
  for fy in fiscal_years_ending_in([year - 1, year], settings):
    day, month, due_year = _ink2_deadline(fy.end_month, fy.end_year)
    if due_year == year:
      label = get_fiscal_year_label(fy.end_month, fy.end_year)
      results.append(DeadlineInstance(day=day, month=month, year=due_year, period=label, period_label=label))
  return results


# Inkomstdeklaration 3 (ideell förening). Skatteverket's INK3 table ("Du ska ha skickat in inkomstdeklaration 3", #47)
# is the INK2 table above and holds for digital and paper filing alike, moved to the next banking day by the generator
# (2 August 2027 for a 2026 calendar year). There is no byråanstånd for INK3 (Skatteverket skrivelse 2022-11-02), so no
# later date exists for a byrå's clients.
_ink3_filing_dates = _ink2_digital_filing_dates


def _months_after_fiscal_year_end(months: int, year: int, fiscal_years: Sequence[DeadlineFiscalYear]) -> list[DeadlineInstance]:
  """The last day of the month `months` after each räkenskapsår's end, for the deadlines that fall in `year`. Swedish
  fiscal years end on the last day of a calendar month (BFL 3 kap.), so this equals the statutory limit."""
  results: list[DeadlineInstance] = []
  for fy in fiscal_years:
    limit = last_day_months_after_year_end(fy.end_year, fy.end_month, months)
    if limit.year != year:
      continue
    label = get_fiscal_year_label(fy.end_month, fy.end_year)
    results.append(DeadlineInstance(day=limit.day, month=limit.month0, year=limit.year, period=label, period_label=label))
  return results


def _bolagsverket_filing_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  """Seven months after the fiscal year end: the Bolagsverket filing deadline for an aktiebolag (ÅRL 8 kap. 3 § first
  paragraph) and, for financial years beginning 1 January 2025 or later, for every ekonomisk förening (ÅRL 8 kap. 3 §,
  årsredovisning together with revisionsberättelse)."""
  return _months_after_fiscal_year_end(BOLAGSVERKET_FILING_MONTHS, year, fiscal_years_ending_in([year - 1, year], settings))


# The general filing duty for an ekonomisk förening applies to financial years beginning on or after 1 January 2025 (ÅRL
# 8 kap. 3 § as amended; Bolagsverket, "Årsredovisning för ekonomisk förening"). Earlier years only had to be filed by
# större föreningar, which the deadline settings cannot tell apart, so no instance is generated for them.
_EKONOMISK_FORENING_FILING_DUTY_FROM = "2025-01-01"


def _bolagsverket_filing_dates_ekonomisk_forening(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  years = [fy for fy in fiscal_years_ending_in([year - 1, year], settings) if fy.start >= _EKONOMISK_FORENING_FILING_DUTY_FROM]
  return _months_after_fiscal_year_end(7, year, years)


def _annual_meeting_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  """Six months after the fiscal year end: årsstämma for an aktiebolag (ABL 7 kap. 10 §) and ordinarie föreningsstämma
  for an ekonomisk förening (EFL 6 kap. 9 §)."""
  return _months_after_fiscal_year_end(ANNUAL_MEETING_MONTHS, year, fiscal_years_ending_in([year - 1, year], settings))


# ── the monthly schedules ────────────────────────────────────────────────────────────────────────────────────


def _month_label(month: int, year: int) -> str:
  """The Swedish label of a 0-indexed month."""
  months = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december")
  return f"{months[month]} {year}"


def _following_months(year: int, day: Callable[[int, int], int]) -> list[DeadlineInstance]:
  """The year's twelve monthly periods, each due in the month after it, on `day(deadline_year, deadline_month)`."""
  instances: list[DeadlineInstance] = []
  for month in range(12):
    deadline_month = (month + 1) % 12
    deadline_year = year + 1 if month == 11 else year
    instances.append(
      DeadlineInstance(
        day=day(deadline_year, deadline_month),
        month=deadline_month,
        year=deadline_year,
        period=f"{year}-{month + 1:02d}",
        period_label=_month_label(month, year),
      )
    )
  return instances


def _is_storforetag(settings: Mapping[str, Any]) -> bool:
  return bool(settings.get("vat_registered")) and bool(settings.get("vat_taxable_base_over_40m"))


def _skattedeklaration_day(settings: Mapping[str, Any]) -> Callable[[int, int], int]:
  """Above SEK 40M the whole skattedeklaration (AGI and VAT) is due the 26th of the following month; otherwise the 12th
  (17th in January and August)."""
  storforetag = _is_storforetag(settings)
  return lambda _year, month: 26 if storforetag else (17 if month in (0, 7) else 12)


def _f_skatt_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  """Small-company förfallodagar are the 12th, with the 17th in January and August; storföretag (VAT taxable base over
  SEK 40M) keep the 12th in August, January-only 17th (62 kap. 3-4 §§ SFL and Skatteverket's published storföretag
  calendar).

  A company whose first debitering comes later (F-skatt approved during the year) owes nothing before the first
  förfallodag of Skatteverket's decision. Compared by month: each month has one förfallodag, so the date's month is the
  first row whatever day was typed."""
  storforetag = _is_storforetag(settings)
  first_due = settings.get("preliminary_tax_first_due_date")
  first_month = first_due[:7] if first_due is not None else None
  instances: list[DeadlineInstance] = []
  for month in range(12):
    period = f"{year}-{month + 1:02d}"
    if first_month is not None and period < first_month:
      continue
    instances.append(
      DeadlineInstance(
        day=17 if month == 0 or (month == 7 and not storforetag) else 12, month=month, year=year, period=period, period_label=_month_label(month, year)
      )
    )
  return instances


def _agi_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  instances = _following_months(year, _skattedeklaration_day(settings))
  if settings.get("employer_seasonal"):
    instances = instances[11:]
  return _from_employee_evidence_start(instances, settings)


def _skatteinbetalning_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  # Deliberately January-only: the 17 August exception applies to the small-company (below SEK 40M) schedule.
  # Storföretag payment dates are the 12th every month except January (62 kap. 3 § SFL and Skatteverket's published
  # storföretag calendar).
  return _from_employee_evidence_start(_following_months(year, lambda _year, month: 17 if month == 0 else 12), settings)


def _quarters(year: int, days: tuple[int, int, int, int]) -> list[DeadlineInstance]:
  """Each quarter due in the month after it."""
  return [
    DeadlineInstance(day=day, month=month, year=due_year, period=f"{year}-Q{q}", period_label=f"Q{q} {year}")
    for q, day, month, due_year in zip((1, 2, 3, 4), days, (3, 6, 9, 0), (year, year, year, year + 1), strict=True)
  ]


def _periodisk_sammanstallning_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  day = 20 if settings.get("periodisk_sammanstallning_filing_method") == "paper" else 25
  if settings.get("periodisk_sammanstallning_period") == "quarterly":
    return _quarters(year, (day, day, day, day))
  return _following_months(year, lambda _year, _month: day)


def _fyllnadsinbetalning_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  results: list[DeadlineInstance] = []
  for fy in fiscal_years_ending_in([year - 1, year], settings):
    label = get_fiscal_year_label(fy.end_month, fy.end_year)
    # end_month is 1-indexed; (end_month - 1 + n) is the 0-indexed month n months after the year's end, counted from
    # end_year's January. The 12th of the second month after it (amounts over 30 000 kr): February for a calendar year.
    years, month = divmod(fy.end_month + 1, 12)
    if fy.end_year + years == year:
      results.append(DeadlineInstance(day=12, month=month, year=year, period=f"{label}-over30k", period_label=f"belopp över 30 000 kr, beskattningsår {label}"))
    # The 3rd of the fifth month after it (the remainder): May for a calendar fiscal year.
    years, month = divmod(fy.end_month + 4, 12)
    if fy.end_year + years == year:
      results.append(DeadlineInstance(day=3, month=month, year=year, period=f"{label}-rest", period_label=f"resterande belopp, beskattningsår {label}"))
  return results


def _kvarskatt_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  return [
    DeadlineInstance(
      day=int(notice["payment_due_date"][8:10]),
      month=int(notice["payment_due_date"][5:7]) - 1,
      year=year,
      period=f"notice:{notice['id']}",
      period_label=f"{'omprövning' if notice['decision_type'] == 'reassessment' else 'slutskattebesked'}, {notice['fiscal_period_name']}",
      tax_assessment_notice_id=notice["id"],
    )
    for notice in settings.get("tax_assessment_notices") or []
    if int(notice["payment_due_date"][:4]) == year
  ]


def _previous_year(day: int, month: int) -> GenerateDates:
  """One row a year, for the calendar year before it."""
  return lambda year, _settings: [DeadlineInstance(day=day, month=month, year=year, period=f"{year - 1}", period_label=f"{year - 1}")]


def _rot_rut_begaran_dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
  if year - 1 not in (settings.get("rot_rut_payment_years") or []):
    return []
  return _previous_year(31, 0)(year, settings)


def _vat_periods(period_type: Literal["monthly", "quarterly"], count: int) -> GenerateDates:
  def dates(year: int, settings: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
    return [i for i in (get_vat_deadline_for_period(period_type, year, n, settings) for n in range(1, count + 1)) if i is not None]

  return dates


def _files_moms(period: str) -> Callable[[CompanySettingsForDeadlines], bool]:
  return lambda s: s["vat_registered"] and s["moms_period"] == period


def _is_form(entity_type: str) -> Callable[[CompanySettingsForDeadlines], bool]:
  return lambda s: s["entity_type"] == entity_type


TAX_DEADLINE_CONFIGS: tuple[TaxDeadlineConfig, ...] = (
  TaxDeadlineConfig(
    type="moms_monthly",
    title_template="Momsdeklaration {periodLabel}",
    description="Momsdeklaration för månadsredovisare",
    condition=_files_moms("monthly"),
    priority="important",
    linked_report_type="vat",
    generate_dates=_vat_periods("monthly", 12),
  ),
  TaxDeadlineConfig(
    type="moms_quarterly",
    title_template="Momsdeklaration {periodLabel}",
    description="Momsdeklaration för kvartalsredovisare",
    condition=_files_moms("quarterly"),
    priority="important",
    linked_report_type="vat",
    generate_dates=_vat_periods("quarterly", 4),
  ),
  TaxDeadlineConfig(
    type="moms_yearly",
    title_template="Momsdeklaration {periodLabel}",
    description="Momsdeklaration för årsredovisare",
    condition=_files_moms("yearly"),
    priority="important",
    linked_report_type="vat",
    generate_dates=_annual_vat_dates,
  ),
  # Debiterad preliminärskatt (monthly payment). Gated on the debited amount, NOT on F-skatt approval: approval is a
  # status with no recurring duty, and Skatteverket debits nothing below 2 400 kr/år (SFL 55 kap. 2 §). The monthly
  # payment obligation exists only while an amount > 0 is debited (SFL 62 kap. 4-5 §§).
  TaxDeadlineConfig(
    type="f_skatt",
    title_template="Betala preliminärskatt {periodLabel}",
    description="Inbetalning av debiterad preliminärskatt",
    condition=lambda s: (s["preliminary_tax_monthly"] or 0) > 0,
    priority="important",
    generate_dates=_f_skatt_dates,
  ),
  # Arbetsgivardeklaration (monthly). A REGISTERED employer must file AGI every month, including nil months (SFL 26 kap.
  # 3 §): the gate is registration, not whether salaries were paid, with pays_salaries and then an active salaried
  # employee as fallbacks while registration was never attested (is_agi_employer). Säsongsregistrerade employers file
  # only for months with payments plus a December nil declaration when nothing was paid all year, so they get only the
  # December-period row; payment months are handled by the salary flow itself. The filing day is keyed to the VAT taxable
  # base, not a separate employer measure (SFL 26 kap.); employers without VAT reporting follow the small-company schedule.
  TaxDeadlineConfig(
    type="arbetsgivardeklaration",
    title_template="Arbetsgivardeklaration {periodLabel}",
    description="Arbetsgivardeklaration för registrerade arbetsgivare",
    condition=is_agi_employer,
    priority="important",
    generate_dates=_agi_dates,
  ),
  # Skatteinbetalning (storföretag): companies above the SEK 40M VAT taxable base file the skattedeklaration on the 26th
  # but must still have deducted tax and employer contributions paid into skattekontot by the 12th (17th in January).
  # Without this row the 26th filing date hides a payment deadline two weeks earlier.
  TaxDeadlineConfig(
    type="skatteinbetalning",
    title_template="Betala skatt och arbetsgivaravgifter {periodLabel}",
    description="Inbetalning av avdragen skatt och arbetsgivaravgifter för företag med beskattningsunderlag över 40 miljoner kronor",
    condition=lambda s: is_agi_employer(s) and s["vat_registered"] and s["vat_taxable_base_over_40m"],
    priority="important",
    generate_dates=_skatteinbetalning_dates,
  ),
  TaxDeadlineConfig(
    type="periodisk_sammanstallning",
    title_template="Periodisk sammanställning {periodLabel}",
    description="Periodisk sammanställning för EU-försäljning",
    condition=lambda s: s["vat_registered"] and s["periodisk_sammanstallning_enabled"],
    priority="normal",
    generate_dates=_periodisk_sammanstallning_dates,
  ),
  # OSS (unionsordningen): quarterly declaration for B2C distance sales above the EUR 10 000 threshold, filed in
  # Skatteverket's OSS portal (ML 22 kap., Art. 369f VAT directive). Due the last day of the month after the quarter.
  # EU-law deadline: it does NOT move to the next banking day; a Sunday 31st stands.
  TaxDeadlineConfig(
    type="oss_quarterly",
    title_template="OSS-deklaration {periodLabel}",
    description="OSS-deklaration (unionsordningen) för EU-försäljning till konsumenter",
    condition=lambda s: s["vat_registered"] and s["oss_enabled"],
    priority="important",
    skip_banking_day_adjustment=True,
    generate_dates=lambda year, _settings: _quarters(year, (30, 31, 31, 31)),
  ),
  # IOSS (importordningen): monthly declaration for distance sales of imported low-value goods (Art. 369s VAT directive).
  # Due the last day of the following month; same EU no-shift rule as OSS. Unlike OSS the scheme does not require Swedish
  # VAT registration, so the opt-in flag stands alone.
  TaxDeadlineConfig(
    type="ioss_monthly",
    title_template="IOSS-deklaration {periodLabel}",
    description="IOSS-deklaration (importordningen) för distansförsäljning av importerade varor",
    condition=lambda s: s["ioss_enabled"],
    priority="important",
    skip_banking_day_adjustment=True,
    generate_dates=lambda year, _settings: _following_months(year, lambda y, month: _last_day_of_month(y, month + 1)),
  ),
  # Intrastat: SCB's monthly trade-in-goods report for companies above the arrival/dispatch thresholds. SCB publishes
  # exact dates yearly; they follow the ~10th working day of the month after the reference month, which is what we
  # compute. Already a banking day, so no adjustment.
  TaxDeadlineConfig(
    type="intrastat_monthly",
    title_template="Intrastat {periodLabel}",
    description="Intrastat-rapport till SCB för varuhandel inom EU",
    condition=lambda s: s["vat_registered"] and s["intrastat_enabled"],
    priority="normal",
    skip_banking_day_adjustment=True,
    generate_dates=lambda year, _settings: _following_months(year, lambda y, month: _nth_banking_day_of_month(y, month, 10)),
  ),
  # Punktskattedeklaration (monthly): excise duties follow the ordinary skattedeklaration schedule (SFL 26 kap.).
  TaxDeadlineConfig(
    type="punktskatt_monthly",
    title_template="Punktskattedeklaration {periodLabel}",
    description="Punktskattedeklaration för punktskattepliktiga företag",
    condition=lambda s: s["punktskatt_enabled"],
    priority="important",
    generate_dates=lambda year, settings: _following_months(year, _skattedeklaration_day(settings)),
  ),
  # Fyllnadsinbetalning: extra preliminary tax payments that stop kostnadsränta on the coming kvarskatt (SFL 62 kap. 8 §,
  # 65 kap.). Parts over 30 000 kr must be on skattekontot by the 12th of the second month after the beskattningsår ends
  # (12 Feb for calendar years); the remainder by the 3rd of the fifth month (3 May). Both dates are generated since the
  # app cannot know the kvarskatt amount; the labels say which part each date covers.
  TaxDeadlineConfig(
    type="fyllnadsinbetalning",
    title_template="Fyllnadsinbetalning {periodLabel}",
    description="Extra inbetalning av preliminärskatt för att undvika kostnadsränta",
    condition=lambda s: s["fyllnadsinbetalning_enabled"],
    priority="normal",
    generate_dates=_fyllnadsinbetalning_dates,
  ),
  # Kvarskatt: the payment date is copied exactly from the final tax notice or reassessment decision. It must not be
  # estimated or moved to a banking day because Skatteverket has already determined the statutory due date.
  TaxDeadlineConfig(
    type="kvarskatt",
    title_template="Kvarskatt {periodLabel}",
    description="Kvarskatt enligt slutskattebesked eller omprövningsbeslut",
    condition=lambda s: bool(s.get("tax_assessment_notices")),
    priority="critical",
    skip_banking_day_adjustment=True,
    generate_dates=_kvarskatt_dates,
  ),
  # Kontrolluppgifter (KU10/KU20/KU31): annual income statements to Skatteverket, due 31 January after the income year
  # (SFL 24 kap. 1 §), always the calendar year. KU31 (utdelning) is never covered by the monthly AGI, so a fåmansbolag
  # paying utdelning must file it separately even when all salaries are AGI-reported. Opt-in: the user confirms the flag
  # in tax settings, where a ledger-derived signal (2898 utdelning, 2393/2893 ägarlån) suggests it.
  TaxDeadlineConfig(
    type="kontrolluppgifter",
    title_template="Kontrolluppgifter {periodLabel}",
    description="Kontrolluppgifter (KU10/KU20/KU31) till Skatteverket",
    condition=lambda s: s["kontrolluppgifter_enabled"],
    priority="important",
    generate_dates=_previous_year(31, 0),
  ),
  # Begäran om utbetalning (ROT/RUT and grön teknik): the payout request for deductions given during year Y must reach
  # Skatteverket by 31 January of year Y+1 (Lag 2009:194 8 § for ROT/RUT; for grön teknik Skatteverket: "senast den 31
  # januari året efter att din kund betalade för installationen"). Missing the date forfeits the payout on account 1513,
  # so this is the one deadline where lateness costs the principal, not a fee. Keyed on PAYMENT years (buyer paid), never
  # invoice dates: rows only exist for years present in rot_rut_payment_years, which counts every deduction kind. The type
  # keeps its name (identity is tax_deadline_type:tax_period, so the title can change safely).
  TaxDeadlineConfig(
    type="rot_rut_begaran",
    title_template="Begäran om utbetalning ROT/RUT och grön teknik {periodLabel}",
    description="Begäran om utbetalning för ROT/RUT-avdrag och skattereduktion för grön teknik till Skatteverket",
    condition=lambda s: s["rot_rut_enabled"],
    priority="critical",
    generate_dates=_rot_rut_begaran_dates,
  ),
  # Due May 2nd for the previous year's income.
  TaxDeadlineConfig(
    type="inkomstdeklaration_ef",
    title_template="Inkomstdeklaration + NE-bilaga {periodLabel}",
    description="Inkomstdeklaration för enskild firma",
    condition=_is_form("enskild_firma"),
    priority="critical",
    linked_report_type="ne-declaration",
    generate_dates=_previous_year(2, 4),
  ),
  TaxDeadlineConfig(
    type="inkomstdeklaration_ab",
    title_template="Inkomstdeklaration AB {periodLabel}",
    description="Inkomstdeklaration för aktiebolag",
    condition=_is_form("aktiebolag"),
    priority="critical",
    generate_dates=_ink2_digital_filing_dates,
  ),
  # Årsredovisning (AB): 7 months after fiscal year end per ÅRL 8:3.
  TaxDeadlineConfig(
    type="arsredovisning",
    title_template="Årsredovisning till Bolagsverket {periodLabel}",
    description="Årsredovisning för aktiebolag",
    condition=_is_form("aktiebolag"),
    priority="critical",
    generate_dates=_bolagsverket_filing_dates,
  ),
  # Årsstämma (AB): within 6 months of FY end per ABL 7 kap. 10 §. The stämma gates the årsredovisning chain: the AR is
  # presented and adopted there, and the Bolagsverket filing (arsredovisning row, 7 months) requires the adopted AR.
  TaxDeadlineConfig(
    type="arsstamma",
    title_template="Årsstämma räkenskapsår {periodLabel}",
    description="Årsstämma för aktiebolag (senast sex månader efter räkenskapsårets utgång)",
    condition=_is_form("aktiebolag"),
    priority="important",
    generate_dates=_annual_meeting_dates,
  ),
  # Förenklat årsbokslut (ideell förening, BFNAR 2010:1): upprättat så snart det kan ske, senast sex månader efter
  # räkenskapsårets utgång (BFL 6 kap. 7 §). Nothing is filed: the document is kept with the books. The date is the
  # årsstämma's last day of the month six months on.
  TaxDeadlineConfig(
    type="forenklat_arsbokslut",
    title_template="Förenklat årsbokslut räkenskapsår {periodLabel}",
    description="Det förenklade årsbokslutet ska vara upprättat och undertecknat av styrelsen senast sex månader efter räkenskapsårets utgång (BFL 6 kap. 7 §)",
    condition=lambda s: is_entity_type(s["entity_type"]) and prepares_forenklat_arsbokslut(s["entity_type"]) is not None,
    priority="important",
    generate_dates=_annual_meeting_dates,
  ),
  # Inkomstdeklaration 2 (ekonomisk förening): same INK2 return and digital filing schedule as an aktiebolag (SFL 30 kap.
  # 1 §, IL 65 kap. 10 §). Separate rule so the deadline carries the association's own wording.
  TaxDeadlineConfig(
    type="inkomstdeklaration_ekonomisk_forening",
    title_template="Inkomstdeklaration 2 {periodLabel}",
    description="Inkomstdeklaration 2 (INK2) för ekonomisk förening",
    condition=_is_form("ekonomisk_forening"),
    priority="critical",
    generate_dates=_ink2_digital_filing_dates,
  ),
  # Inkomstdeklaration 3 for the form whose return the product prepares as INK3 (ideell förening). Read from the profile,
  # not the form name, so another INK3 form gets the deadline with its profile.
  TaxDeadlineConfig(
    type="inkomstdeklaration_ideell_forening",
    title_template="Inkomstdeklaration 3 {periodLabel}",
    description="Inkomstdeklaration 3 (INK3) för ideell förening",
    condition=lambda s: is_entity_type(s["entity_type"]) and files_income_return(s["entity_type"]) == "INK3",
    priority="critical",
    linked_report_type="ink3-declaration",
    generate_dates=_ink3_filing_dates,
  ),
  # Årsredovisning och revisionsberättelse (ekonomisk förening): within seven months of the fiscal year end (ÅRL 8 kap. 3
  # §; mandatory for every ekonomisk förening for financial years beginning 1 January 2025 or later). The
  # revisionsberättelse is always part of the filing because the association must have a revisor (EFL 8 kap. 1 §).
  TaxDeadlineConfig(
    type="arsredovisning_ekonomisk_forening",
    title_template="Årsredovisning och revisionsberättelse till Bolagsverket {periodLabel}",
    description=(
      "Ekonomisk förening: årsredovisning och revisionsberättelse ska ha kommit in till Bolagsverket "
      + "senast sju månader efter räkenskapsårets utgång (ÅRL 8 kap. 3 §)"
    ),
    condition=_is_form("ekonomisk_forening"),
    priority="critical",
    generate_dates=_bolagsverket_filing_dates_ekonomisk_forening,
  ),
  # Ordinarie föreningsstämma: within six months of the fiscal year end (EFL 6 kap. 9 §). The stämma adopts the balance
  # and income statements and decides the result disposition (EFL 6 kap. 10 §); årsredovisning and revisionsberättelse
  # must be available to members at least two weeks before it (EFL 6 kap. 23 §) and the revisor must deliver the report to
  # the board at least three weeks before it (EFL 8 kap. 32 §).
  TaxDeadlineConfig(
    type="foreningsstamma",
    title_template="Ordinarie föreningsstämma räkenskapsår {periodLabel}",
    description=(
      "Ekonomisk förening: ordinarie föreningsstämma hålls senast sex månader efter räkenskapsårets utgång (EFL 6 kap. 9 §); "
      + "årsredovisning och revisionsberättelse ska finnas tillgängliga för medlemmarna minst två veckor före stämman (EFL 6 kap. 23 §)"
    ),
    condition=_is_form("ekonomisk_forening"),
    priority="important",
    generate_dates=_annual_meeting_dates,
  ),
)


def get_agi_payment_deadline_for_period(year: int, month: int, settings: Mapping[str, Any]) -> DeadlineInstance | None:
  """The raw statutory day the tax and employer contributions declared in one month's AGI must be on the skattekonto (62
  kap. 3 § SFL): the AGI deadline itself, the 12th of the following month (17th in January and August), or, for an
  employer above the SEK 40M VAT taxable base who files on the 26th, the skatteinbetalning day (the 12th, 17th in
  January). Read from the two configs above, so the payment day and the deadline list never disagree. Banking-day
  adjustment is left to callers, as for get_vat_deadline_for_period."""
  if not 1 <= month <= 12:
    return None
  storforetag = _is_storforetag(settings)
  # Both generators read only these fields. The payment month exists whether or not the employer is säsongsregistrerad,
  # so that filter stays off.
  generator_settings: Any = {"vat_registered": storforetag, "vat_taxable_base_over_40m": storforetag, "employer_seasonal": False}
  dates = _skatteinbetalning_dates if storforetag else _agi_dates
  return dates(year, generator_settings)[month - 1]


def get_agi_payment_due_date(year: int, month: int, settings: Mapping[str, Any]) -> str | None:
  """The day (YYYY-MM-DD) one AGI period's tax and employer contributions must be on the skattekonto:
  get_agi_payment_deadline_for_period moved to the first banking day on or after it, as a förfallodag on a weekend or
  holiday moves to the next banking day. The one answer for every surface that shows or pays it (the run page's tax
  payment panel, Betala via banken)."""
  instance = get_agi_payment_deadline_for_period(year, month, settings)
  return get_next_banking_day(instance.raw_date).isoformat() if instance is not None else None


def get_applicable_deadline_configs(settings: CompanySettingsForDeadlines) -> list[TaxDeadlineConfig]:
  """All applicable deadline configs for the given company settings.

  When the recorded fiscal periods prove when the company's bookkeeping began (bookkeeping_start_for), no monthly or
  quarterly declaration is due for a period that ended before it: a company registered mid-quarter has no
  momsdeklaration for the quarter before. Applied here, the one source both the generator and the backfill detection
  read: if only one side dropped those periods, the nightly repair would regenerate the company forever."""
  configs = [config for config in TAX_DEADLINE_CONFIGS if config.condition(settings)]
  start = bookkeeping_start_for(settings)
  if start is None:
    return configs

  def from_start(generate_dates: GenerateDates) -> GenerateDates:
    def dates(year: int, s: CompanySettingsForDeadlines) -> list[DeadlineInstance]:
      return [i for i in generate_dates(year, s) if (end := _reporting_period_end(i.period)) is None or end >= start]

    return dates

  return [replace(config, generate_dates=from_start(config.generate_dates)) for config in configs]
