"""Creates tax deadlines from the company settings (port of src/lib/tax/deadline-generator.ts, ported early by
tax.api.01), with the replace_system_tax_deadlines RPC as a Python function in the caller's transaction. The TS's
two-statement fallback for a database without that RPC has no counterpart.

The passes over many companies take a `SessionOpener`: each read and each company runs in a session of its own, committed
when it closes, as the TS's single statements were.
"""

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
from api.common.dates import stockholm_year_month, today_iso_stockholm
from api.common.logger import create_logger
from api.companies.entity_type import is_entity_type
from api.tax.agi_filed import AGI_RECEIPT_STATUSES
from api.tax.deadline_config import (
  CompanySettingsForDeadlines,
  DeadlineFiscalYear,
  DeadlineInstance,
  FiscalYearForDeadlines,
  TaxAssessmentNoticeForDeadline,
  TaxDeadlineConfig,
  fiscal_year_end_key,
  fiscal_year_for_deadlines,
  fiscal_years_ending_in,
  get_applicable_deadline_configs,
  helarsmoms_deadline,
  helarsmoms_period_of,
)
from api.tax.fiscal_year_eu_trade import (
  fiscal_years_with_eu_trade,
  needs_eu_trade_evidence,
  read_eu_trade_checks,
  read_recorded_eu_trade_years,
  record_eu_trade_checks,
)
from api.tax.swedish_holidays import adjust_deadline_to_next_banking_day

log = create_logger("deadline-generator")

type SettingsRow = dict[str, Any]
"""A company_settings row as DEADLINE_SETTINGS_SELECT reads it, plus the derived keys of CompanySettingsForDeadlines."""

type SessionOpener = Callable[[str | None], AbstractAsyncContextManager[AsyncSession]]
"""Opens a session for one company (or, with None, for a read across companies), commits it when the block ends and rolls
it back when the block raises."""

# Rolling generation horizons. Recurring skattekonto obligations (monthly and quarterly filings) only generate about 6
# months ahead: nobody acts on a moms deadline 14 months out, and the rows just bury the near-term list. Annual
# obligations keep 12 months so year-end planning still gets warning. The daily backfill rolls the window forward: a row
# is created once its due date enters the horizon.
#
# The same cutoff MUST apply in generate_tax_deadlines_for_user and get_expected_upcoming_deadline_keys: if detection
# expected a row the generator refuses to create, the nightly job would regenerate (and status-reset) the company every
# day forever.
RECURRING_HORIZON_DAYS = 183
ANNUAL_HORIZON_DAYS = 365

# Types on the recurring horizon; anything not listed defaults to annual.
_RECURRING_HORIZON_TYPES = frozenset(
  {
    "moms_monthly",
    "moms_quarterly",
    "f_skatt",
    "arbetsgivardeklaration",
    "skatteinbetalning",
    "periodisk_sammanstallning",
    "oss_quarterly",
    "ioss_monthly",
    "intrastat_monthly",
    "punktskatt_monthly",
  }
)


def _horizon_end_for(deadline_type: str, today: date) -> date:
  return today + timedelta(days=RECURRING_HORIZON_DAYS if deadline_type in _RECURRING_HORIZON_TYPES else ANNUAL_HORIZON_DAYS)


def deadline_window_years(from_date: datetime | None = None) -> list[int]:
  """The years the generator dates and detection expects, as of `from_date`: last year, this year and the next. The
  monthly and quarterly configs are keyed by the year of the period (generate_dates), and a December or Q4 period falls
  due in the next calendar year (AGI and moms for December in January and February). Without last year, every
  regeneration from 1 January leaves them out of the set, and replace_system_tax_deadlines deletes their pending rows
  while they are still ahead. The configs keyed by the year a deadline falls due add nothing from last year but a
  notice's kvarskatt, which is kept past its date as in any year; every other row already past is skipped."""
  year = stockholm_year_month(from_date)["year"]
  return [year - 1, year, year + 1]


TAX_RELEVANT_FIELDS: tuple[str, ...] = (
  "entity_type",
  "moms_period",
  "f_skatt",
  "preliminary_tax_monthly",
  "preliminary_tax_first_due_date",
  "vat_registered",
  "pays_salaries",
  "employer_registered",
  "employer_seasonal",
  "fiscal_year_start_month",
  "vat_taxable_base_over_40m",
  "vat_has_eu_trade",
  "vat_filing_method",
  "periodisk_sammanstallning_enabled",
  "periodisk_sammanstallning_period",
  "periodisk_sammanstallning_filing_method",
  "kontrolluppgifter_enabled",
  "rot_rut_enabled",
  "oss_enabled",
  "ioss_enabled",
  "intrastat_enabled",
  "punktskatt_enabled",
  "fyllnadsinbetalning_enabled",
)
"""Fields in company_settings that affect tax deadline generation."""

DEADLINE_SETTINGS_SELECT = ", ".join(("company_id", *TAX_RELEVANT_FIELDS))


def has_tax_relevant_fields(body: Mapping[str, Any]) -> bool:
  return any(field in body for field in TAX_RELEVANT_FIELDS)


_SETTING_DEFAULTS: dict[str, Any] = {
  "moms_period": None,
  "f_skatt": True,
  "preliminary_tax_monthly": None,
  "preliminary_tax_first_due_date": None,
  "vat_registered": False,
  "pays_salaries": False,
  "employer_registered": None,
  "employer_seasonal": False,
  "fiscal_year_start_month": 1,
  "vat_taxable_base_over_40m": False,
  "vat_has_eu_trade": False,
  "vat_filing_method": "electronic",
  "periodisk_sammanstallning_enabled": False,
  "periodisk_sammanstallning_period": "monthly",
  "periodisk_sammanstallning_filing_method": "electronic",
  "kontrolluppgifter_enabled": False,
  "rot_rut_enabled": False,
  "oss_enabled": False,
  "ioss_enabled": False,
  "intrastat_enabled": False,
  "punktskatt_enabled": False,
  "fyllnadsinbetalning_enabled": False,
}

_DERIVED_KEYS = ("rot_rut_payment_years", "tax_assessment_notices", "fiscal_years", "salaried_employee_since", "eu_trade_fiscal_year_ends")


def to_deadline_settings(settings: Mapping[str, Any]) -> CompanySettingsForDeadlines:
  """The CompanySettingsForDeadlines of a settings row, its gaps filled with the defaults; raises when the entity type is
  missing. A derived key the row does not carry stays absent: the generator resolves it."""
  if not is_entity_type(settings.get("entity_type")):
    raise ValueError("Company entity type is required to generate tax deadlines")
  values: dict[str, Any] = {"entity_type": settings["entity_type"]}
  for key, default in _SETTING_DEFAULTS.items():
    value = settings.get(key)
    values[key] = default if value is None else value
  first_due = values["preliminary_tax_first_due_date"]
  if isinstance(first_due, date):
    values["preliminary_tax_first_due_date"] = first_due.isoformat()
  values |= {key: settings[key] for key in _DERIVED_KEYS if key in settings}
  return cast(CompanySettingsForDeadlines, values)


# ── what the schedule reads beside the settings: one company's, or every company's in one read ───────────────


async def _rows(session: AsyncSession, statement: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
  return [pg_row(row) for row in (await session.execute(text(statement), dict(params or {}))).mappings()]


_COMPANY = "company_id = CAST(CAST(:company_id AS text) AS uuid)"


def _company_scope(company_id: UUID | str | None) -> tuple[str, dict[str, Any]]:
  return ("true", {}) if company_id is None else (_COMPANY, {"company_id": str(company_id)})


async def _fetch_salaried_employee_since(session: AsyncSession, company_id: UUID | str | None = None) -> dict[str, str]:
  """The earliest employment_start among active employees with a monthly salary or hourly rate set, by company: the
  employer evidence is_agi_employer reads while neither employer flag is attested. "Active" is is_active alone, as
  everywhere else: deactivation sets it false."""
  scope, params = _company_scope(company_id)
  rows = await _rows(
    session,
    f"""
      SELECT company_id, min(employment_start) AS since FROM employees
       WHERE {scope} AND is_active AND (monthly_salary > 0 OR hourly_rate > 0) AND employment_start IS NOT NULL
       GROUP BY company_id
    """,
    params,
  )
  return {row["company_id"]: row["since"] for row in rows}


def _needs_employee_evidence(settings: Mapping[str, Any]) -> bool:
  """Only an unattested company reads the employee evidence (is_agi_employer)."""
  return settings.get("employer_registered") is None and not settings.get("pays_salaries")


async def _fetch_fiscal_years(session: AsyncSession, company_id: UUID | str | None = None) -> dict[str, list[FiscalYearForDeadlines]]:
  """The fiscal_periods by company: the räkenskapsår the yearly deadlines are computed from."""
  scope, params = _company_scope(company_id)
  by_company: dict[str, list[FiscalYearForDeadlines]] = {}
  for row in await _rows(session, f"SELECT company_id, name, period_start, period_end FROM fiscal_periods WHERE {scope} ORDER BY id", params):
    by_company.setdefault(row["company_id"], []).append(fiscal_year_for_deadlines(row))
  return by_company


async def _fetch_active_tax_assessment_notices(session: AsyncSession, company_id: UUID | str | None = None) -> dict[str, list[TaxAssessmentNoticeForDeadline]]:
  scope, params = ("true", {}) if company_id is None else (f"n.{_COMPANY}", {"company_id": str(company_id)})
  by_company: dict[str, list[TaxAssessmentNoticeForDeadline]] = {}
  for row in await _rows(
    session,
    f"""
      SELECT n.id, n.company_id, n.decision_type, n.payment_due_date, p.name AS fiscal_period_name
        FROM tax_assessment_notices n LEFT JOIN fiscal_periods p ON p.id = n.fiscal_period_id
       WHERE {scope} AND n.archived_at IS NULL ORDER BY n.id
    """,
    params,
  ):
    by_company.setdefault(row["company_id"], []).append(
      {
        "id": row["id"],
        "fiscal_period_name": row["fiscal_period_name"] or "",
        "decision_type": row["decision_type"],
        "payment_due_date": row["payment_due_date"],
      }
    )
  return by_company


async def _hydrate(session: AsyncSession, settings_rows: Sequence[SettingsRow]) -> list[SettingsRow]:
  """Every company's notices, räkenskapsår, employer evidence and recorded EU-trade years, resolved here exactly as the
  generator resolves them: if detection expected a row the generator refuses to create, or missed one it creates, the
  company would be regenerated every night."""
  notices = await _fetch_active_tax_assessment_notices(session)
  fiscal_years = await _fetch_fiscal_years(session)
  salaried_since = await _fetch_salaried_employee_since(session)
  eu_trade = await read_recorded_eu_trade_years(session)
  return [
    {
      **row,
      "tax_assessment_notices": notices.get(row["company_id"], []),
      "fiscal_years": fiscal_years.get(row["company_id"], []),
      "salaried_employee_since": salaried_since.get(row["company_id"]),
      "eu_trade_fiscal_year_ends": eu_trade.get(row["company_id"], []),
    }
    for row in settings_rows
  ]


async def read_deadline_settings(session: AsyncSession, company_id: UUID | str) -> DbResult:
  """The company's settings row for to_deadline_settings (a request's read: its error is answered, not raised)."""
  result = await attempt(session, f"SELECT {DEADLINE_SETTINGS_SELECT} FROM company_settings WHERE {_COMPANY}", {"company_id": str(company_id)})
  return DbResult(rows=[pg_row(row) for row in result.rows], error=result.error)


async def _fetch_all_deadline_settings(session: AsyncSession) -> list[SettingsRow]:
  return await _rows(session, f"SELECT {DEADLINE_SETTINGS_SELECT} FROM company_settings ORDER BY company_id")


def should_regenerate_tax_deadlines(tax_fields_changed: bool, existing_system_deadline_count: int) -> bool:
  """Whether a settings save should (re)generate tax deadlines: when a tax-relevant field changed OR when the company has
  no system-generated deadlines yet. The second case is the common one: tax settings are filled at onboarding, so a later
  save with no tax-field change used to skip generation entirely and the deadlines page stayed empty even though the
  settings were "filled in". Backfilling an empty set is safe: there is no existing status or progress to clobber."""
  return tax_fields_changed or existing_system_deadline_count == 0


# ── the generator ────────────────────────────────────────────────────────────────────────────────────────────

# What a regenerated system deadline inherits from the row it replaces.
#
# Regeneration deletes and reinserts, so anything not carried across here is silently discarded. ONE rule decides the
# split, not a list of special cases: **the generator owns what the statute decides, the row owns every mark a person put
# on it.** The template decides which obligation this is, what it is called, when it falls due and which report it opens;
# the notes, the clock time, the priority flag and the manually advanced status are the user's, and they survive.
#
# Inherited (user-owned or system state):
# - `notes`, `due_time`, `customer_id`: the generator never writes these, so a non-null value can only have come from the
#   deadline editor.
# - `priority`: the editor's only other non-statutory field.
# - `status` + `status_changed_at`: only when the stored status is one a human set (_MANUAL_STATUSES); the date-derived
#   ones are recomputed.
#
# Deliberately NOT inherited, so a corrected template still reaches rows nobody touched:
# - `title`, `due_date`: statutory. A law change, a schedule fix or a banking-day correction must propagate. `due_date`
#   additionally forms the backfill identity (`type:period:due_date`), so a preserved divergent date would make
#   find_settings_missing_upcoming_deadlines flag the company on every run without ever converging.
# - `deadline_type`: the backfill query filters on `deadline_type = 'tax'`.
# - `linked_report_type`, `linked_report_period`, `tax_assessment_notice_id`: derived from the obligation, no user surface
#   writes them.
# - `reminder_offsets`: template data today, because no surface lets a user change it. Move it into the inherited set the
#   day one does.
# - `user_id`: system deadlines are company-owned; the column is nullable precisely so the generator can leave it unset.
#
# The schema cannot distinguish "the user edited this field" from "the template changed under an untouched row" for the
# statutory columns: nothing records the template's value at creation time, and the `deadlines_updated_at` trigger bumps
# `updated_at` on every automatic status sweep too. Rather than guess, the statutory columns always take the template
# value, which is the conservative choice for a compliance surface: a stale filing date is a missed filing, a lost title
# edit is cosmetic.
#
# due_date is read, never inherited: once a helårsmoms period's earlier date has passed, its open row's date decides where
# it stays (helarsmoms_settled_by_open_rows).
_SUPERSEDED_ROW_SELECT = "tax_deadline_type, tax_period, due_date, status, status_changed_at, notes, due_time::text AS due_time, priority, customer_id"

_MANUAL_STATUSES = frozenset({"in_progress", "submitted", "confirmed"})
"""Statuses only a human sets. `upcoming`, `action_needed` and `overdue` are derived from the due date by the nightly
status engine, so a replacement row recomputes them; these three represent work the user reported and are carried across.
(`confirmed` also sets `is_completed`, so such a row is never replaced in the first place; it is listed for
completeness.)"""


async def _fetch_filed_agi_periods(session: AsyncSession, company_id: UUID | str, years: Sequence[int], now: datetime) -> dict[str, datetime]:
  """The AGI periods of `years` already filed at Skatteverket, keyed like the generator's rows
  (`arbetsgivardeklaration:YYYY-MM`), each with the earliest filing moment known (`now` when none is recorded). Filed
  means the period has a kvittens (agi_kvittenser) or its declaration carries one (AGI_RECEIPT_STATUSES). The earliest
  filing is the one that met the deadline: a correction filed later does not move it.

  The generator reads this because every filing signal (the kvittens reconcile through complete_tax_deadline) only
  completes a row that already exists. A company that files before it has any AGI deadline, typically a new company's first
  AGI, got the filed period created open afterwards and nothing ever completed it (#201). Reading the filing here, where
  the row is born, makes the order irrelevant.

  signerad_tid is Skatteverket's signing moment; recorded_at, when it is missing, is when the receipt was read (an upper
  bound)."""
  rows = await session.execute(
    text("""
      SELECT period_year, period_month, min(filed_at) AS filed_at FROM (
        SELECT period_year, period_month, COALESCE(signerad_tid, recorded_at) AS filed_at FROM agi_kvittenser
         WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND period_year = ANY(CAST(:years AS int[]))
        UNION ALL
        SELECT period_year, period_month, COALESCE(submitted_at, :now) FROM agi_declarations
         WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND period_year = ANY(CAST(:years AS int[])) AND status = ANY(CAST(:receipts AS text[]))
      ) filings GROUP BY period_year, period_month
    """),
    {"c": str(company_id), "years": list(years), "now": now, "receipts": list(AGI_RECEIPT_STATUSES)},
  )
  return {f"arbetsgivardeklaration:{row['period_year']}-{row['period_month']:02d}": row["filed_at"] for row in rows.mappings()}


def _due_date(config: TaxDeadlineConfig, instance: DeadlineInstance) -> date:
  """Moved off weekends and holidays. EU-law deadlines (OSS/IOSS) opt out: their dates stand on weekends."""
  return instance.raw_date if config.skip_banking_day_adjustment else adjust_deadline_to_next_banking_day(instance.raw_date)


async def _resolve(session: AsyncSession, company_id: UUID | str, settings: CompanySettingsForDeadlines) -> CompanySettingsForDeadlines:
  """The settings with every derived key the caller left out read from the database."""
  company = str(company_id)
  resolved = cast(CompanySettingsForDeadlines, dict(settings))
  if "tax_assessment_notices" not in resolved:
    resolved["tax_assessment_notices"] = (await _fetch_active_tax_assessment_notices(session, company)).get(company, [])
  # The company's real räkenskapsår decide the yearly deadlines (and, for a company whose first year starts mid-month,
  # where its periods begin).
  if "fiscal_years" not in resolved:
    resolved["fiscal_years"] = (await _fetch_fiscal_years(session, company)).get(company, [])
  # An active employee with a salary makes an unattested company an employer for the AGI rows (is_agi_employer,
  # crm#1790). Read only when it can matter.
  if "salaried_employee_since" not in resolved:
    since = (await _fetch_salaried_employee_since(session, company)).get(company) if _needs_employee_evidence(resolved) else None
    resolved["salaried_employee_since"] = since
  # A helårsmoms period the nightly job saw EU trade in takes the earlier date, as the setting would give it
  # (vat_eu_trade_fiscal_years, align_yearly_vat_deadlines_with_books). Read only when it can matter.
  if "eu_trade_fiscal_year_ends" not in resolved:
    recorded = (await read_recorded_eu_trade_years(session, company)).get(company, []) if needs_eu_trade_evidence(resolved) else []
    resolved["eu_trade_fiscal_year_ends"] = recorded
  # The begäran deadline is data-dependent: a row for year Y only exists when Y has paid deduction invoices (ROT/RUT per
  # Lag 2009:194 8 §, and grön teknik, which has the same 31 January rule; payment dates). The read is kind-agnostic
  # (deduction_total > 0), so grön teknik years count too. Resolved here, in the one place that inserts and deletes rows,
  # so every generation path agrees; the backfill detection leaves it absent and never expects rot_rut_begaran rows.
  if resolved["rot_rut_enabled"] and "rot_rut_payment_years" not in resolved:
    years = await session.execute(
      text(f"""
        SELECT DISTINCT date_part('year', paid_at AT TIME ZONE 'UTC')::int FROM invoices
         WHERE {_COMPANY} AND deduction_total > 0 AND paid_at IS NOT NULL
      """),
      {"company_id": company},
    )
    resolved["rot_rut_payment_years"] = list(years.scalars())
  return resolved


async def generate_tax_deadlines_for_user(
  session: AsyncSession, company_id: UUID | str, settings: CompanySettingsForDeadlines, years: Sequence[int] = ()
) -> dict[str, int]:
  """Generate a company's tax deadlines from its settings: `{created, deleted}`."""
  settings = await _resolve(session, company_id, settings)

  # Recurring deadlines use the current rolling window. Explicit tax notices also include their own due-date years so a
  # newly entered overdue notice is represented instead of disappearing only because its exact date has passed.
  if not years:
    notice_years = [int(notice["payment_due_date"][:4]) for notice in settings["tax_assessment_notices"]]
    years = list(dict.fromkeys([*deadline_window_years(), *notice_years]))

  applicable_configs = get_applicable_deadline_configs(settings)
  today_iso = today_iso_stockholm()
  today = date.fromisoformat(today_iso)
  scope = {"company_id": str(company_id)}

  # Completed deadlines represent real filing progress and dismissed deadlines represent an explicit opt-out; preserve
  # both and do not create a second pending row for the same obligation. The window starts a year before the earliest
  # generated year, NOT today: a completed row can carry a superseded due date that already passed while the current
  # statutory date is still ahead, and filtering on today would resurrect a pending row for an obligation the user already
  # filed.
  preserved = await _rows(
    session,
    f"""
      SELECT tax_deadline_type, tax_period FROM deadlines
       WHERE {_COMPANY} AND source = 'system' AND (is_completed = true OR dismissed_at IS NOT NULL)
         AND due_date >= CAST(CAST(:floor AS text) AS date)
    """,
    {**scope, "floor": f"{min(years) - 1}-01-01"},
  )
  completed_keys = {_completed_identity(row["tax_deadline_type"], row["tax_period"]) for row in preserved}

  # Everything the user (or the status flow) put on the rows about to be replaced, keyed by the same
  # tax_deadline_type:tax_period identity the completed/dismissed check uses. See _SUPERSEDED_ROW_SELECT for the rule.
  superseded_rows = await _rows(
    session,
    f"SELECT {_SUPERSEDED_ROW_SELECT} FROM deadlines WHERE {_COMPANY} AND source = 'system' AND is_completed = false AND dismissed_at IS NULL",
    scope,
  )
  superseded_by_key = {_completed_identity(row["tax_deadline_type"], row["tax_period"]): row for row in superseded_rows}

  # Once a helårsmoms period's earlier date has passed, its open row stays where it is, whatever the EU-trade answer says
  # now.
  settings["helarsmoms_settled"] = helarsmoms_settled_by_open_rows(settings, superseded_rows, today_iso)

  now = datetime.now(UTC)
  # A period already filed at Skatteverket is created completed, keyed like completed_keys. Read only when the company has
  # AGI deadlines at all.
  files_agi = any(config.type == "arbetsgivardeklaration" for config in applicable_configs)
  filed_at_by_key = await _fetch_filed_agi_periods(session, company_id, years, now) if files_agi else {}

  # One row per tax_deadline_type:tax_period; the last instance of a key wins.
  deadlines: dict[str, dict[str, Any]] = {}
  for config in applicable_configs:
    horizon_end = _horizon_end_for(config.type, today)
    for year in years:
      for instance in config.generate_dates(year, settings):
        due = _due_date(config, instance)
        # Skip if the deadline is in the past. A notice's kvarskatt is kept: one entered after its payment date must still
        # show. Its old row lies before the window, so the replacement removes it by notice (replace_system_tax_deadlines).
        if due < today and not instance.tax_assessment_notice_id:
          continue
        # Skip rows beyond the rolling horizon; the daily backfill creates them once they come into view.
        if due > horizon_end:
          continue
        key = _completed_identity(config.type, instance.period)
        if key in completed_keys:
          continue

        # The row this one replaces, if any: its user-owned columns and its manually reported progress carry across.
        superseded = superseded_by_key.get(key, {})
        # A period Skatteverket already has a filing for is born completed, with the status the kvittens path sets
        # (complete_tax_deadline).
        filed_at = filed_at_by_key.get(key)
        keeps_manual_status = filed_at is None and superseded.get("status") in _MANUAL_STATUSES
        if filed_at is not None:
          status = "confirmed"
        elif keeps_manual_status:
          status = superseded["status"]
        else:
          status = "action_needed" if (due - today).days <= 14 else "upcoming"

        deadlines[key] = {
          "company_id": str(company_id),
          "title": config.title_template.replace("{periodLabel}", instance.period_label, 1),
          "due_date": due.isoformat(),
          "due_time": superseded.get("due_time"),
          "deadline_type": "tax",
          "priority": superseded.get("priority") or config.priority,
          "is_completed": filed_at is not None,
          "completed_at": filed_at.isoformat() if filed_at is not None else None,
          "source": "system",
          "status": status,
          # Only meaningful alongside a carried status; a recomputed status changed just now.
          "status_changed_at": (superseded.get("status_changed_at") if keeps_manual_status else None) or now.isoformat(),
          "notes": superseded.get("notes"),
          "customer_id": superseded.get("customer_id"),
          "tax_deadline_type": config.type,
          "tax_period": instance.period,
          "linked_report_type": config.linked_report_type,
          "linked_report_period": create_linked_report_period(instance.period),
          "reminder_offsets": [14, 7, 1, 0],
          "is_auto_generated": True,
          "tax_assessment_notice_id": instance.tax_assessment_notice_id,
        }

  # An obligation the settings no longer produce is deleted even when the user had edited it. Its notes go with it, and
  # that is the right trade: the settings change is the user's own explicit statement that the obligation does not apply,
  # and a deadlines page that keeps showing a momsdeklaration to a company that deregistered from moms is worse than a lost
  # note. Anything worth keeping past a settings change belongs in a manual (source='user') deadline, which the generator
  # never touches.
  return await replace_system_tax_deadlines(session, company_id, list(deadlines.values()), from_date=today_iso, to_date=f"{max(years) + 1}-12-31")


# The deadlines policies' INSERT and DELETE half: the function ran with its caller's rights (SECURITY INVOKER). The nightly
# passes have no user and are not held to it, as the service role was not.
_REFUSED_WRITER = text("SELECT public.jwt_caller_is_end_user() AND NOT public.caller_can_write_company(CAST(:company_id AS uuid))")


async def replace_system_tax_deadlines(
  session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]], *, from_date: str, to_date: str
) -> dict[str, int]:
  """Replaces a company's pending system tax deadlines in the window, and the pending rows of every tax assessment notice
  in the given set wherever they fall (a kvarskatt already past due), with the given set: `{created, deleted}`. Port of
  the SQL function of the same name; every row must carry the same keys, all columns of `deadlines`.

  The rows are inserted, then every other pending system row in the window is deleted. A failed insert leaves the previous
  deadlines intact (the caller's transaction fails), and two regenerations that overlap (a settings save racing the
  nightly repair) run one after the other under the per-company lock, which holds until the transaction ends, so the
  company always holds one whole set. Dismissed rows survive the delete: deleting one would erase the opt-out and let the
  next regeneration recreate the obligation as a fresh pending row."""
  company = str(company_id)
  # Only this company's system rows: the delete below is scoped the same way, so a row of another company or a user's own
  # deadline has no business here.
  if any(str(row.get("company_id")) != company or row.get("source") != "system" for row in rows):
    raise ValueError(f"replace_system_tax_deadlines: every row must be a system deadline of company {company}")

  if (await session.execute(_REFUSED_WRITER, {"company_id": company})).scalar_one():
    raise PermissionError('new row violates row-level security policy for table "deadlines"')

  # One regeneration of a company at a time, until this transaction ends.
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('tax-deadlines:' || :company_id, 0))"), {"company_id": company})

  new_ids: list[str] = []
  if rows:
    columns = ", ".join(rows[0])
    inserted = await session.execute(
      text(f"INSERT INTO deadlines ({columns}) SELECT {columns} FROM jsonb_populate_recordset(NULL::deadlines, CAST(:rows AS jsonb)) RETURNING id"),
      {"rows": json.dumps([dict(row) for row in rows])},
    )
    new_ids = [str(i) for i in inserted.scalars()]

  deleted = await session.execute(
    text(f"""
      DELETE FROM deadlines
       WHERE {_COMPANY} AND source = 'system' AND is_completed = false AND dismissed_at IS NULL
         AND (
           due_date BETWEEN CAST(CAST(:from_date AS text) AS date) AND CAST(CAST(:to_date AS text) AS date)
           OR tax_assessment_notice_id = ANY(CAST(:notices AS uuid[]))
         )
         AND NOT (id = ANY(CAST(:new_ids AS uuid[])))
      RETURNING id
    """),
    {
      "company_id": company,
      "from_date": from_date,
      "to_date": to_date,
      "notices": sorted({str(row["tax_assessment_notice_id"]) for row in rows if row.get("tax_assessment_notice_id")}),
      "new_ids": new_ids,
    },
  )
  return {"created": len(new_ids), "deleted": len(deleted.all())}


_YEAR = re.compile(r"[0-9]{4}")


def create_linked_report_period(period: str) -> dict[str, int] | None:
  """The linked report period object for navigation. Also for the VAT filing record, which builds the period's deadline row
  itself when the company has none and must build it the same way."""
  if "-Q" in period:  # "2025-Q1"
    year, quarter = period.split("-Q")
    return {"year": int(year), "quarter": int(quarter)}
  if "-" in period and len(period) == 7:  # "2025-01"
    year, month = period.split("-")
    return {"year": int(year), "month": int(month)}
  if "/" in period:  # "2024/2025", and the "2024/2025-rest" of a fyllnadsinbetalning
    start_year, end_year = period.split("/")
    return {"startYear": int(start_year), "endYear": int(end_year[:4])}
  if _YEAR.fullmatch(period):
    return {"year": int(period)}
  return None


async def regenerate_tax_deadlines_for_user(session: AsyncSession, company_id: UUID | str, new_settings: CompanySettingsForDeadlines) -> dict[str, int]:
  """Regenerate the tax deadlines after a settings change (`{created, deleted}`); completed rows survive."""
  return await generate_tax_deadlines_for_user(session, company_id, new_settings, deadline_window_years())


# ── detection: which companies the nightly job regenerates ───────────────────────────────────────────────────


def _deadline_identity(deadline_type: str | None, period: str | None, due_date: str | None) -> str:
  """The due date is part of the identity: rows created by older schedule logic keep their type and period but carry a
  superseded statutory date, and the repair loop must treat those as missing so they get regenerated."""
  return f"{deadline_type}:{period}:{due_date}"


def _completed_identity(deadline_type: str | None, period: str | None) -> str:
  """Completed and dismissed rows use the looser type:period identity (no due date): a filed or opted-out obligation is
  satisfied even when its stored date comes from a superseded schedule, and the generator never replaces either kind, so
  flagging them by date would make the repair loop re-run for the same company every day without ever converging."""
  return f"{deadline_type}:{period}"


def get_expected_upcoming_deadline_keys(settings: CompanySettingsForDeadlines, years: Sequence[int] = (), from_date: datetime | None = None) -> set[str]:
  years = years or deadline_window_years(from_date)
  today = date.fromisoformat(today_iso_stockholm(from_date))
  # Keyed by type:period, last one wins, exactly like the generator's own de-duplication: two räkenskapsår ending in the
  # same calendar year (a re-laid year) can share a label, and expecting both dates while the generator inserts one would
  # flag the company every night.
  keys: dict[str, str] = {}
  for config in get_applicable_deadline_configs(settings):
    horizon_end = _horizon_end_for(config.type, today)
    for year in years:
      for instance in config.generate_dates(year, settings):
        due = _due_date(config, instance)
        # Same window as the generator: past rows and rows beyond the rolling horizon are never expected.
        if today <= due <= horizon_end:
          keys[_completed_identity(config.type, instance.period)] = _deadline_identity(config.type, instance.period, due.isoformat())
  return set(keys.values())


def _group_rows_by_company(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
  by_company: dict[str, list[Mapping[str, Any]]] = {}
  for row in rows:
    by_company.setdefault(row["company_id"], []).append(row)
  return by_company


def _is_satisfied(row: Mapping[str, Any]) -> bool:
  return bool(row["is_completed"] or row["dismissed_at"])


def _with_helarsmoms_settled(settings: CompanySettingsForDeadlines, rows: Sequence[Mapping[str, Any]], today_iso: str) -> CompanySettingsForDeadlines:
  """Detection reads helarsmoms_settled_by_open_rows from the same open rows the generator replaces."""
  settings["helarsmoms_settled"] = helarsmoms_settled_by_open_rows(settings, [row for row in rows if not _is_satisfied(row)], today_iso)
  return settings


def find_settings_missing_upcoming_deadlines(
  settings_rows: Sequence[SettingsRow], upcoming_deadline_rows: Sequence[Mapping[str, Any]], years: Sequence[int] = (), from_date: datetime | None = None
) -> list[SettingsRow]:
  rows_by_company = _group_rows_by_company(upcoming_deadline_rows)
  today_iso = today_iso_stockholm(from_date)

  def misses_a_row(settings: SettingsRow) -> bool:
    rows = rows_by_company.get(settings["company_id"], [])
    try:
      expected = get_expected_upcoming_deadline_keys(_with_helarsmoms_settled(to_deadline_settings(settings), rows, today_iso), years, from_date)
    except Exception:
      # Include malformed settings so the repair loop logs the company-specific generation error without aborting recovery
      # for every other company.
      return True
    actual = {_deadline_identity(row["tax_deadline_type"], row["tax_period"], row["due_date"]) for row in rows}
    completed = {_completed_identity(row["tax_deadline_type"], row["tax_period"]) for row in rows if _is_satisfied(row)}
    # A key is `type:period:due_date`; without the date it compares against the completed set (a due date never contains a
    # colon).
    return any(key.rpartition(":")[0] not in completed for key in expected - actual)

  return [settings for settings in settings_rows if misses_a_row(settings)]


_UNPREDICTABLE_TYPES = frozenset({"rot_rut_begaran"})
"""Types whose rows detection cannot predict from settings alone: rot_rut_begaran exists only for years with paid
deduction invoices, which the generator reads from the invoices table and detection never loads."""


def find_settings_with_stale_upcoming_deadlines(
  settings_rows: Sequence[SettingsRow], upcoming_deadline_rows: Sequence[Mapping[str, Any]], years: Sequence[int] = (), from_date: datetime | None = None
) -> list[SettingsRow]:
  """Companies holding a pending system deadline the generator would not create today, the mirror of
  find_settings_missing_upcoming_deadlines. Without it a row for an obligation that never existed (a räkenskapsår that is
  not the company's, a quarter before it was registered) stays on the deadlines page and in the calendar feed after the
  schedule is fixed, because nothing ever regenerates a company that is missing nothing.

  Only rows regeneration actually replaces count, so a flagged company stops being flagged after one run: pending (not
  completed, not dismissed), due from today through the end of the year after the window, and of a type detection can
  predict."""
  window_years = years or deadline_window_years(from_date)
  today_iso = today_iso_stockholm(from_date)
  # The generator's delete window.
  window_end = f"{max(window_years) + 1}-12-31"
  rows_by_company = _group_rows_by_company(upcoming_deadline_rows)

  def holds_a_stale_row(settings: SettingsRow) -> bool:
    rows = rows_by_company.get(settings["company_id"], [])
    replaceable = [
      row
      for row in rows
      if not _is_satisfied(row) and row["due_date"] and today_iso <= row["due_date"] <= window_end and row["tax_deadline_type"] not in _UNPREDICTABLE_TYPES
    ]
    if not replaceable:
      return False
    try:
      expected = get_expected_upcoming_deadline_keys(_with_helarsmoms_settled(to_deadline_settings(settings), rows, today_iso), window_years, from_date)
    except Exception:
      # Malformed settings are already returned by the missing-side check.
      return False
    return any(_deadline_identity(row["tax_deadline_type"], row["tax_period"], row["due_date"]) not in expected for row in replaceable)

  return [settings for settings in settings_rows if holds_a_stale_row(settings)]


# ── the nightly passes ───────────────────────────────────────────────────────────────────────────────────────


def now_ms() -> float:
  return datetime.now(UTC).timestamp() * 1000


def _past_deadline(deadline: float | None) -> bool:
  """Whether a pass's time budget is spent: no company is started after `deadline` (epoch ms)."""
  return deadline is not None and now_ms() >= deadline


@dataclass(slots=True)
class NewYearPass:
  users_processed: int = 0
  total_created: int = 0
  companies_not_reached: int = 0


async def generate_new_year_deadlines(open_session: SessionOpener, *, deadline: float | None = None) -> NewYearPass:
  """Generate tax deadlines for the new year for every company.

  One company at a time, so the pass stops starting companies at `deadline` and counts the rest in
  `companies_not_reached`. Nothing records a company as done: one that was not reached still lacks the rows the horizon
  expects, so backfill_missing_tax_deadlines finds it on its next run."""
  async with open_session(None) as session:
    all_settings = await _hydrate(session, await _fetch_all_deadline_settings(session))

  result = NewYearPass()
  for index, settings in enumerate(all_settings):
    if _past_deadline(deadline):
      result.companies_not_reached = len(all_settings) - index
      break
    try:
      async with open_session(settings["company_id"]) as session:
        generated = await generate_tax_deadlines_for_user(session, settings["company_id"], to_deadline_settings(settings), deadline_window_years())
      result.users_processed += 1
      result.total_created += generated["created"]
    except Exception as error:
      log.error(f"Error generating deadlines for company {settings['company_id']}:", error)  # noqa: TRY400 - the TS log.error
  return result


@dataclass(slots=True)
class BackfillPass:
  companies_scanned: int = 0
  companies_repaired: int = 0
  total_created: int = 0
  companies_not_reached: int = 0


async def backfill_missing_tax_deadlines(open_session: SessionOpener, *, deadline: float | None = None) -> BackfillPass:
  """Repair companies whose upcoming system tax deadlines are missing or carry dates from superseded schedule logic.

  The rolling horizon flags every company with a recurring obligation on the night a due date enters it, and the repairs
  run one company at a time. So no repair is started after `deadline`; the companies left are counted in
  `companies_not_reached` and nothing marks them as done: they still miss rows, so the next run finds them again, and the
  ones repaired tonight are no longer in its way."""
  # The window starts a year back, not today: completed rows with a superseded (already passed) due date must still count
  # as satisfied, otherwise the repair loop flags the company forever while the generator (correctly) refuses to recreate a
  # filed obligation. Matches the generator's own completed-row floor for the window regeneration uses.
  async with open_session(None) as session:
    all_settings = await _hydrate(session, await _fetch_all_deadline_settings(session))
    upcoming = await _rows(
      session,
      """
        SELECT company_id, tax_deadline_type, tax_period, due_date, is_completed, dismissed_at FROM deadlines
         WHERE source = 'system' AND deadline_type = 'tax' AND due_date >= CAST(CAST(:floor AS text) AS date) ORDER BY id
      """,
      {"floor": f"{min(deadline_window_years()) - 1}-01-01"},
    )

  # Missing rows and rows the schedule no longer produces both need a regeneration; one per company.
  to_repair = {
    settings["company_id"]: settings
    for settings in (
      *find_settings_missing_upcoming_deadlines(all_settings, upcoming),
      *find_settings_with_stale_upcoming_deadlines(all_settings, upcoming),
    )
  }
  result = BackfillPass(companies_scanned=len(all_settings))
  for index, (company_id, settings) in enumerate(to_repair.items()):
    if _past_deadline(deadline):
      result.companies_not_reached = len(to_repair) - index
      break
    try:
      async with open_session(company_id) as session:
        generated = await regenerate_tax_deadlines_for_user(session, company_id, to_deadline_settings(settings))
      result.companies_repaired += 1
      result.total_created += generated["created"]
    except Exception as error:
      log.error(f"Error repairing deadlines for company {company_id}:", error)  # noqa: TRY400 - the TS log.error
  return result


def _due_iso(instance: DeadlineInstance) -> str:
  """An instance's due date as the rows carry it: moved to the next banking day."""
  return adjust_deadline_to_next_banking_day(instance.raw_date).isoformat()


def helarsmoms_settled_by_open_rows(settings: CompanySettingsForDeadlines, open_rows: Iterable[Mapping[str, Any]], today_iso: str) -> dict[str, bool] | None:
  """The helårsmoms periods whose EU-trade date has passed, keyed like eu_trade_fiscal_year_ends, with the EU-trade answer
  their open row was placed by (CompanySettingsForDeadlines.helarsmoms_settled). The generator writes no row in the past,
  so without this a later answer would undo the row: the books recorded after the row should have moved, or the setting
  turned on, would delete a row still ahead and write none; the setting turned off would add a second, later row next to
  the overdue one. A row still ahead stays on the later date (False); otherwise a row on the earlier date stays the
  period's row (True). A label two periods share (a re-laid aktiebolag year) is left to the plain answer: its rows cannot
  be told apart."""
  open_yearly = [row for row in open_rows if row["tax_deadline_type"] == "moms_yearly" and row["tax_period"] and row["due_date"]]
  if not open_yearly:
    return None
  year = int(today_iso[:4])
  # key, label, the due date with EU trade, the due date without.
  periods: list[tuple[str, str, str, str | None]] = []
  for fy in fiscal_years_ending_in([year - 2, year - 1, year, year + 1], settings):
    with_trade = helarsmoms_deadline(fy, settings, True)
    if with_trade is None:
      continue
    without = helarsmoms_deadline(fy, settings, False)
    periods.append(
      (fiscal_year_end_key(helarsmoms_period_of(fy, settings)), with_trade.period, _due_iso(with_trade), _due_iso(without) if without is not None else None)
    )
  settled: dict[str, bool] = {}
  for key, label, earlier, later in periods:
    # Two periods (not two räkenskapsår of one period, as an enskild firma's broken years re-laid to the calendar year are)
    # under one label.
    shared = any(other_label == label and other_key != key for other_key, other_label, _, _ in periods)
    if earlier >= today_iso or shared:
      continue
    due_dates = [row["due_date"] for row in open_yearly if row["tax_period"] == label]
    # A row still ahead first: a period that already has one next to an overdue row (the setting turned off after the
    # earlier date, before this rule) keeps both rather than losing the one the user goes by.
    if later is not None and any(due >= today_iso for due in due_dates):
      settled[key] = False
    elif earlier in due_dates:
      settled[key] = True
  return settled or None


def _periods_the_books_can_move(
  settings: CompanySettingsForDeadlines, years: Sequence[int], recorded: Sequence[str], today_iso: str
) -> dict[str, DeadlineFiscalYear]:
  """The helårsmoms periods (helarsmoms_period_of, by fiscal_year_end_key) of the räkenskapsår the generator dates for
  `years` that the books can still move: started, not recorded with EU trade, and with the EU-trade date still ahead.
  Without EU trade the date is later, so once the EU-trade date has passed the row stays where it is
  (helarsmoms_settled_by_open_rows)."""
  periods: dict[str, DeadlineFiscalYear] = {}
  end_years = list(dict.fromkeys(y for year in years for y in (year - 1, year)))
  for fy in fiscal_years_ending_in(end_years, settings):
    period = helarsmoms_period_of(fy, settings)
    key = fiscal_year_end_key(period)
    if key in recorded or period.start > today_iso:
      continue
    instance = helarsmoms_deadline(fy, settings, True)
    if instance is not None and _due_iso(instance) >= today_iso:
      periods[key] = period
  return periods


@dataclass(slots=True)
class EuTradePass:
  companies_checked: int = 0
  companies_moved: int = 0
  companies_not_reached: int = 0


@dataclass(frozen=True, slots=True)
class _EuTradeCandidate:
  company_id: str
  settings: CompanySettingsForDeadlines
  recorded: list[str]
  open: dict[str, DeadlineFiscalYear]
  oldest_read: datetime | None
  """When the period read longest ago was read; None when one was never read."""


async def align_yearly_vat_deadlines_with_books(open_session: SessionOpener, *, deadline: float | None = None) -> EuTradePass:
  """Read the open helårsmoms periods' books for the yearly filers that have not said they trade within the EU, write what
  each read found (vat_eu_trade_fiscal_years), and regenerate each company a period with EU trade was found for, so its row
  takes the earlier date the VAT close check names. Nothing else would: booking an EU purchase changes no setting, and the
  generator and the repair's detection read only what is recorded.

  A period is read while its EU-trade date is still ahead and until it is found with EU trade; it is never read again after
  that. One read of a declaration per open period, so the companies whose periods were read longest ago (never read first)
  come first, and none is started after `deadline`: a run that stops early leaves the most recently read ones to the next,
  and every company is reached in turn."""
  result = EuTradePass()
  # The reads below count against the budget too: none of them when it is spent.
  if _past_deadline(deadline):
    return result
  async with open_session(None) as session:
    candidates = [row for row in await _fetch_all_deadline_settings(session) if is_entity_type(row["entity_type"]) and needs_eu_trade_evidence(row)]
    if not candidates:
      return result
    checks = await read_eu_trade_checks(session)
    if _past_deadline(deadline):
      return result
    fiscal_years = await _fetch_fiscal_years(session)

  today_iso = today_iso_stockholm()
  years = deadline_window_years()
  queue: list[_EuTradeCandidate] = []
  for row in candidates:
    company_id = row["company_id"]
    settings = to_deadline_settings({**row, "fiscal_years": fiscal_years.get(company_id, [])})
    recorded = checks.recorded.get(company_id, [])
    open_periods = _periods_the_books_can_move(settings, years, recorded, today_iso)
    if not open_periods:
      continue
    read_at = [checks.checked_at.get(company_id, {}).get(key) for key in open_periods]
    known = [at for at in read_at if at is not None]
    queue.append(_EuTradeCandidate(company_id, settings, recorded, open_periods, min(known) if len(known) == len(read_at) else None))
  queue.sort(key=lambda entry: (entry.oldest_read is not None, entry.oldest_read or datetime.min.replace(tzinfo=UTC), entry.company_id))

  for index, entry in enumerate(queue):
    if _past_deadline(deadline):
      result.companies_not_reached = len(queue) - index
      break
    try:
      result.companies_checked += 1
      async with open_session(entry.company_id) as session:
        found = await fiscal_years_with_eu_trade(session, entry.company_id, list(entry.open.values()), today_iso)
        await record_eu_trade_checks(session, entry.company_id, {key: key in found for key in entry.open})
      if not found:
        continue
      # A failed regeneration is repaired by the next run's detection, which reads the periods just recorded.
      moved = cast(CompanySettingsForDeadlines, {**entry.settings, "eu_trade_fiscal_year_ends": [*entry.recorded, *found]})
      async with open_session(entry.company_id) as session:
        await regenerate_tax_deadlines_for_user(session, entry.company_id, moved)
      result.companies_moved += 1
    except Exception as error:
      log.error(f"Error reading EU trade for the helårsmoms of company {entry.company_id}:", error)  # noqa: TRY400 - the TS log.error
      # Written as read without EU trade, so a company whose read keeps failing does not go first every night and spend the
      # pass on itself: a no only orders the queue, and the next read decides. A yes is never overwritten
      # (record_eu_trade_checks).
      try:
        async with open_session(entry.company_id) as session:
          await record_eu_trade_checks(session, entry.company_id, dict.fromkeys(entry.open, False))
      except Exception as touch_error:
        log.warn(f"EU-trade read time not recorded for company {entry.company_id}", touch_error)
  return result
