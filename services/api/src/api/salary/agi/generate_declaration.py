"""AGI XML generation and persistence (port of src/lib/salary/agi/generate-declaration.ts): load the run, roster and
per-day VAB/parental absence, build the XML, write the agi_declarations row (correction-aware: a correction run taking
over the period's row resets its filing state), stamp salary_runs.agi_generated_at and emit agi.generated. What it may
write is decided once, by decide_agi_write, on checked reads: a filed declaration is never rewritten (the stored XML
comes back), and every write compares and sets on the row it read.

Generating does NOT complete the arbetsgivardeklaration deadline: SFL 26 kap. counts the declaration only once it has
come in to Skatteverket.

Per agi-filing.md: FK570 stays constant per employee (a correction resubmits with the same number); the XML is
räkenskapsinformation (7-year retention, BFL 7 kap).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import stockholm_year_month
from api.common.js_error import database_error_fields, js_str, js_trim
from api.companies.entity_type import parse_entity_type
from api.companies.org_number import effective_org_number
from api.events.bus import event_bus
from api.events.types import AgiGenerated, event
from api.money import to_double, truncate_to_whole_kronor
from api.salary.agi.reporting_period import AgiReportingPeriod, agi_reporting_period, format_agi_period_dashed
from api.salary.agi.xml_generator import (
  AGIIncompleteDataError,
  AGIPayloadTooLargeError,
  build_individuppgifter_snapshot,
  find_missing_company_data,
  franvarouppgift_count,
  generate_agi_xml,
)
from api.salary.agi_submission_state import agi_filed_for_run
from api.salary.benefit_payments import TaxableBenefits, resolve_taxable_benefits, stale_benefit_total_refusal
from api.salary.calculation_state import run_calculation_state
from api.salary.declared_avgifter import declared_avgifter_for_run, is_f_skatt_status
from api.salary.deviation_period import run_deviation_window
from api.salary.late_days import FRANVARO_ABSENCE_TYPES, late_day_reader_run_ids, register_row_read_by_run
from api.salary.regional_support import regional_support_for_run
from api.salary.rows import attempt, insert_returning, json_row, json_rows, sqlstate, update_returning
from api.salary.vaxa_stod import VAXA_STOD_AGI_FIELDS_RETIRED_FROM
from api.tax import agi_period_filed, agi_period_runs
from api.tax.agi_period_runs import AGI_ELIGIBLE_RUN_STATUSES

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$|^0{8}-0{4}-0{4}-0{4}-0{12}$", re.IGNORECASE)

# A tombstoned IU's benefits are never emitted.
NO_BENEFITS = TaxableBenefits()


@dataclass
class AgiDeclarationResult:
  ok: bool
  code: str | None = None
  details: Any = None
  status: int | None = None
  xml: str = ""
  agi_declaration_id: str = ""
  period_year: int = 0
  period_month: int = 0
  employee_count: int = 0
  is_correction: bool = False
  totals: dict[str, Any] = field(default_factory=dict)
  org_number: str = ""
  # Nothing was written and `xml` is the stored declaration: it is filed (never rewritten), or write_only_if_changed
  # found it already matching.
  unchanged: bool = False
  # With `unchanged`: the stored declaration is filed, so nothing may replace it.
  filed: bool = False


def _failure(code: str, details: Any = None, status: int | None = None) -> AgiDeclarationResult:
  return AgiDeclarationResult(ok=False, code=code, details=details, status=status)


# ── SalaryRunEmployeeRowSchema (the zod schema the TS validated each joined row with) ──────────────────────────────


def _is_number(v: Any) -> bool:
  return isinstance(v, int | float) and not isinstance(v, bool) and v == v


def _row_issue_paths(raw: Any) -> list[str]:
  """The paths zod reported for a row that does not match the schema, in its key order."""
  if not isinstance(raw, dict):
    return [""]
  paths: list[str] = []

  def number(key: str, value: Any, *, optional: bool, prefix: str = "") -> None:
    if optional and value is None:
      return
    if not _is_number(value):
      paths.append(f"{prefix}{key}")

  employee_id = raw.get("employee_id")
  if not isinstance(employee_id, str) or not _UUID.match(employee_id):
    paths.append("employee_id")
  for key, optional in (
    ("monthly_salary", True),
    ("gross_salary", False),
    ("benefit_values", True),
    ("tax_withheld", False),
    ("tax_withheld_override", True),
    ("avgifter_basis", False),
    ("avgifter_basis_override", True),
    ("avgifter_amount", False),
    ("avgifter_amount_override", True),
    ("avgifter_rate", False),
  ):
    number(key, raw.get(key), optional=optional)
  if raw.get("avgifter_category") is not None and not isinstance(raw.get("avgifter_category"), str):
    paths.append("avgifter_category")
  for key in ("removed_from_agi", "benefits_adjusted"):
    if raw.get(key) is not None and not isinstance(raw.get(key), bool):
      paths.append(key)
  for key in ("sick_days", "vab_days", "parental_days"):
    number(key, raw.get(key), optional=True)

  emp = raw.get("employee")
  if emp is not None:
    if not isinstance(emp, dict):
      paths.append("employee")
    else:
      pnr = emp.get("personnummer")
      if not isinstance(pnr, str) or len(pnr) < 1:
        paths.append("employee.personnummer")
      spec = emp.get("specification_number")
      if not _is_number(spec) or spec != int(spec) or spec < 1:
        paths.append("employee.specification_number")
      if not isinstance(emp.get("f_skatt_status"), str):
        paths.append("employee.f_skatt_status")
      number("monthly_salary", emp.get("monthly_salary"), optional=True, prefix="employee.")
      housing = emp.get("housing_benefit_type")
      if housing is not None and housing not in ("smahus", "ej_smahus"):
        paths.append("employee.housing_benefit_type")
  elif "employee" not in raw:
    paths.append("employee")

  items = raw.get("line_items")
  if items is not None:
    if not isinstance(items, list):
      paths.append("line_items")
    else:
      for i, li in enumerate(items):
        if not isinstance(li, dict):
          paths.append(f"line_items.{i}")
          continue
        if not isinstance(li.get("item_type"), str):
          paths.append(f"line_items.{i}.item_type")
        number("amount", li.get("amount"), optional=True, prefix=f"line_items.{i}.")
        number("quantity", li.get("quantity"), optional=True, prefix=f"line_items.{i}.")
        if li.get("benefit_type") is not None and not isinstance(li.get("benefit_type"), str):
          paths.append(f"line_items.{i}.benefit_type")
  return paths


def _sum_line_item_amounts(line_items: list[dict[str, Any]], types: tuple[str, ...]) -> float:
  total = 0.0
  for li in line_items:
    if li.get("item_type") in types:
      total += to_double(li.get("amount") or 0)
  return total


def _is_f_skatt_row(sre: dict[str, Any]) -> bool:
  """F-skatt compensation never reaches the avgifter aggregates, overrides included."""
  return is_f_skatt_status((sre.get("employee") or {}).get("f_skatt_status"))


def _declares_no_avgift_underlag(sre: dict[str, Any]) -> bool:
  """An avgiftsunderlag override of 0 kr on a payslip that is not an F-skatt payee's: the pay is no underlag for
  socialavgifter, so the IU declares it in the ej-underlag fields (FK131 cash, FK132-FK134 benefits). The common case
  is ersättning under 1 000 kr in the year (SAL 2 kap. 14 §), crm#1372."""
  return not _is_f_skatt_row(sre) and sre.get("avgifter_basis_override") is not None and sre["avgifter_basis_override"] == 0


def _has_partial_avgift_underlag(sre: dict[str, Any]) -> bool:
  """An override above 0 (#91): no IU field can carry it, so the IU would declare the full pay in FK011 while the
  booking and FK487 carry the reduced one. F-skatt rows ignore every avgifter override."""
  return not _is_f_skatt_row(sre) and sre.get("avgifter_basis_override") is not None and sre["avgifter_basis_override"] != 0


def _coalesce(value: Any, fallback: Any) -> Any:
  return value if value is not None else fallback


def _iso_now() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


# ── The write decision (#58) ───────────────────────────────────────────────────────────────────────────────────────

type AgiWriteDecision = Literal["insert", "update_own", "take_over", "conflict", "filed"]


def _xml_without_created_stamp(xml: str) -> str:
  """The XML without its Avsandare/Skapad stamp, the one element two generations from the same data disagree on."""
  return re.sub(r"<gem:Skapad>[^<]*</gem:Skapad>", "", xml, count=1)


def _stored_declaration_matches(stored: Mapping[str, Any], content: Mapping[str, Any]) -> bool:
  """True when the stored row holds exactly what this generation would write."""
  return (
    isinstance(stored.get("xml_content"), str)
    and _xml_without_created_stamp(stored["xml_content"]) == _xml_without_created_stamp(content["xml_content"])
    and all(
      to_double(stored.get(key) or 0) == to_double(content[key] or 0)
      for key in ("total_tax", "total_avgifter", "total_avgifter_basis", "employee_count", "total_gross")
    )
  )


def decide_agi_write(row: Mapping[str, Any] | None, run: Mapping[str, Any], holder: Mapping[str, Any] | None) -> AgiWriteDecision:
  """The one decision on what a generation may write over its period's declaration (#58).

  - no row: insert one.
  - the run's own row: `filed` when it carries the run's kvittens (agi_filed_for_run), answered with the stored XML and
    never rewritten; otherwise `update_own`.
  - the row of the run this one corrects, of a corrected run, or of no run: `take_over` (it starts unfiled again).
  - any other run's row, including one whose run cannot be found: `conflict`. Two live runs paid out in one month would
    have to be merged into one declaration, which the generator cannot do.

  `holder` is the run holding the row when that is neither this run nor the one it corrects (None when not found)."""
  if row is None:
    return "insert"
  holder_id = row["salary_run_id"]
  if holder_id == run["id"]:
    return "filed" if agi_filed_for_run(run, row) else "update_own"
  if holder_id is None or (run.get("corrects_run_id") is not None and holder_id == run["corrects_run_id"]) or (holder or {}).get("status") == "corrected":
    return "take_over"
  return "conflict"


@dataclass
class _PeriodRead:
  row: dict[str, Any] | None = None
  holder: dict[str, Any] | None = None
  error: Any = None


async def _read_agi_period(session: AsyncSession, company_id: Any, period: AgiReportingPeriod, run: Mapping[str, Any]) -> _PeriodRead:
  """The period's declaration and, when another run holds it, that run. A read error is an error, never "no row" or
  "no live run": either would let the generation insert or take over on a guess."""
  found = await attempt(
    session,
    "SELECT id, salary_run_id, status, submitted_at, xml_content, total_gross, total_tax, total_avgifter_basis, total_avgifter, employee_count "
    + "FROM agi_declarations WHERE company_id = :c AND period_year = :y AND period_month = :m",
    {"c": company_id, "y": period.period_year, "m": period.period_month},
  )
  if found.error is not None:
    return _PeriodRead(error=found.error)
  row = json_row(found.rows[0]) if found.rows else None
  holder_id = row["salary_run_id"] if row else None
  if not holder_id or holder_id in (run["id"], run.get("corrects_run_id")):
    return _PeriodRead(row=row)
  other = await attempt(
    session,
    "SELECT id, status, period_year, period_month FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": holder_id, "c": company_id},
  )
  if other.error is not None:
    return _PeriodRead(error=other.error)
  return _PeriodRead(row=row, holder=json_row(other.rows[0]) if other.rows else None)


@dataclass
class _WriteTarget:
  """A decision that writes, with the row it was made on (None for an insert)."""

  decision: AgiWriteDecision
  row: dict[str, Any] | None


@dataclass
class _Written:
  """`id` is None when the write missed: the row moved on since it was read, or an insert lost the race to the unique
  period key (23505). The caller reads and decides again."""

  id: str | None = None
  failed: bool = False
  error: Any = None


async def _write_agi_declaration(session: AsyncSession, target: _WriteTarget, keys: Mapping[str, Any], content: Mapping[str, Any]) -> _Written:
  """One write of the decided kind. An update only lands on the row as it was read (same salary run, same status)."""
  if target.row is None:
    inserted = await insert_returning(session, "agi_declarations", {**keys, **content}, returning="id")
    if inserted.error is not None:
      return _Written() if sqlstate(inserted.error) == "23505" else _Written(failed=True, error=inserted.error)
    if len(inserted.rows) != 1:
      return _Written(failed=True)
    return _Written(id=str(inserted.rows[0]["id"]))

  values = {**content, "is_correction": True, "salary_run_id": keys["salary_run_id"]}
  if target.decision == "take_over":
    # The row takes another run's declaration: that one's filing state does not carry over, this XML has not been sent.
    # The original's receipt is not lost: agi_kvittenser keeps every kvittens and its run keeps agi_submitted_at.
    values |= {"status": "generated", "kvittensnummer": None, "submitted_at": None, "submitted_by": None, "response_data": None}
  updated = await update_returning(
    session,
    "agi_declarations",
    values,
    {"id": target.row["id"], "company_id": keys["company_id"], "status": target.row["status"], "salary_run_id": target.row["salary_run_id"]},
    returning="id",
  )
  if updated.error is not None:
    return _Written(failed=True, error=updated.error)
  return _Written(id=str(updated.rows[0]["id"]) if updated.rows else None)


# ── The employer identity ──────────────────────────────────────────────────────────────────────────────────────────


async def _read_agi_company_identity(session: AsyncSession, company_id: Any, user_id: Any, user_email: str | None) -> dict[str, Any] | None:
  """The employer identity and kontaktperson the AGI files with: one reader for generation and for the staging
  pre-check, so the check can neither pass a company generation refuses nor refuse one it accepts (crm#1435). None when
  the company row is missing."""

  def one(result: Any) -> dict[str, Any] | None:
    return json_row(result.rows[0]) if result.error is None and len(result.rows) == 1 else None

  company = one(await attempt(session, "SELECT name, org_number, entity_type FROM companies WHERE id = :c", {"c": company_id}))
  if company is None:
    return None
  settings = (
    one(
      await attempt(
        session,
        "SELECT company_name, org_number, entity_type, phone, email, tax_contact_name, tax_contact_phone, tax_contact_email "
        + "FROM company_settings WHERE company_id = :c",
        {"c": company_id},
      )
    )
    or {}
  )
  profile = one(await attempt(session, "SELECT full_name, email FROM profiles WHERE id = :u", {"u": user_id})) or {}

  def trimmed(key: str) -> str:
    return js_trim(settings.get(key) or "")

  # The employer name follows the current company name, not the frozen onboarding companies.name. The kontaktperson is
  # the company's tax contact when one is set; each field falls back on its own.
  company_name = settings.get("company_name") or company["name"]
  return {
    "orgNumber": effective_org_number(settings.get("org_number"), company["org_number"]) or "",
    "entityType": parse_entity_type(settings.get("entity_type") or company["entity_type"]),
    "companyName": company_name,
    "contactName": js_trim(trimmed("tax_contact_name") or profile.get("full_name") or company_name or ""),
    "contactPhone": js_trim(trimmed("tax_contact_phone") or settings.get("phone") or ""),
    "contactEmail": js_trim(trimmed("tax_contact_email") or settings.get("email") or profile.get("email") or user_email or ""),
  }


async def find_agi_company_data_gap(session: AsyncSession, company_id: Any, user_id: Any, user_email: str | None) -> AGIIncompleteDataError | None:
  """The staging pre-check: the AGI_INCOMPLETE_DATA refusal generation would answer for missing company data, read and
  judged exactly as generation does (crm#1435). None when nothing is missing, or when the company row is missing
  (generation answers that itself)."""
  identity = await _read_agi_company_identity(session, company_id, user_id, user_email)
  return find_missing_company_data(identity) if identity else None


async def generate_agi_declaration(
  session: AsyncSession,
  *,
  company_id: Any,
  user_id: Any,
  user_email: str | None,
  salary_run_id: str,
  log: Any,
  request_id: str,
  write_only_if_changed: bool = False,
) -> AgiDeclarationResult:
  """`write_only_if_changed` is the submit-time regeneration (the Skatteverket integration): when the run's stored
  declaration already says exactly what this generation says, nothing is written and the stored XML comes back with
  `unchanged`. A submit that changes nothing must not restamp agi_generated_at, which would mark an open signing draft
  as stale, or emit agi.generated again."""
  op_log = log.bind(salaryRunId=salary_run_id)

  # 1. Run + status precheck.
  found = await attempt(
    session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if found.error is not None or len(found.rows) != 1:
    return _failure("SALARY_RUN_NOT_FOUND")
  run = json_row(found.rows[0])
  if run["status"] not in AGI_ELIGIBLE_RUN_STATUSES:
    return _failure("AGI_GENERATE_NOT_BOOKABLE", {"current_status": run["status"], "eligible_statuses": list(AGI_ELIGIBLE_RUN_STATUSES)})

  # The redovisningsperiod is the PAYOUT month (kontantprincipen).
  agi_period = agi_reporting_period(run)

  # 2. Company, settings and profile (the contact details).
  identity = await _read_agi_company_identity(session, company_id, user_id, user_email)
  if identity is None:
    return _failure("COMPANY_NOT_FOUND")

  # 3. Roster with line items.
  roster = await attempt(
    session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('personnummer', e.personnummer, 'specification_number', e.specification_number,
                       'f_skatt_status', e.f_skatt_status, 'monthly_salary', e.monthly_salary,
                       'housing_benefit_type', e.housing_benefit_type)
                     FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                                WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": salary_run_id, "c": company_id},
  )
  # An empty roster is valid (a nolldeklaration); only a failed query is an error.
  if roster.error is not None:
    return _failure("SALARY_RUN_NO_EMPLOYEES")
  run_employees = [r["row"] for r in json_rows(roster)]

  # A run in review whose inputs moved after its calculation would declare figures the engine did not produce for them.
  # A filed declaration declares nothing new: it is answered from the stored XML below.
  if not run.get("agi_submitted_at") and run_calculation_state(run, run_employees) == "stale":
    return _failure("SALARY_RUN_NOT_CALCULATED")

  # 4. The input shapes.
  company_data = {**identity, "periodYear": agi_period.period_year, "periodMonth": agi_period.period_month}

  # Per-day VAB and parental absence (sick days go to Försäkringskassan): the days the calculation deducted, so the
  # frånvarouppgifter match the payslip. That is the run's avvikelseperiod plus the late days carried to it, which
  # belong to the period whose pay they reduce (TB 1.1.18.2, 5.6). A day carried to another run is that run's.
  window = run_deviation_window(run)
  employee_ids = [str(sre["employee_id"]) for sre in run_employees if sre.get("employee_id")]
  absence_by_employee: dict[str, list[dict[str, Any]]] = {}
  if employee_ids:
    try:
      reader_run_ids = await late_day_reader_run_ids(session, company_id, run)
    except RuntimeError as err:
      return _failure("DATABASE_ERROR", {"message": str(err)})
    columns = "employee_id, absence_date, absence_type, hours, franvaro_specifikationsnummer, carried_to_run_id"
    scope = "company_id = :c AND absence_type = ANY(CAST(:types AS text[])) AND employee_id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))"
    params = {"c": company_id, "types": list(FRANVARO_ABSENCE_TYPES), "ids": employee_ids}
    window_read = await attempt(
      session,
      f"SELECT {columns} FROM salary_absence_days WHERE {scope} "
      + "AND absence_date >= CAST(CAST(:s AS text) AS date) AND absence_date <= CAST(CAST(:e AS text) AS date)",
      {**params, "s": window.start, "e": window.end},
    )
    late_read = await attempt(
      session,
      f"SELECT {columns} FROM salary_absence_days WHERE {scope} AND carried_to_run_id = ANY(CAST(CAST(:runs AS text[]) AS uuid[]))",
      {**params, "runs": reader_run_ids},
    )
    # An unread absence list is not an empty one: filing on it would drop the frånvarouppgifter.
    absence_error = window_read.error if window_read.error is not None else late_read.error
    if absence_error is not None:
      return _failure("DATABASE_ERROR", database_error_fields(absence_error))
    absence_rows = [row for row in json_rows(window_read) if register_row_read_by_run(row, reader_run_ids, True)]
    absence_rows += [row for row in json_rows(late_read) if row["absence_date"] < window.start or row["absence_date"] > window.end]
    for row in absence_rows:
      # Defensive: a row without its number is skipped rather than emitted as a colliding 0.
      if row.get("franvaro_specifikationsnummer") is None:
        continue
      absence_by_employee.setdefault(row["employee_id"], []).append(
        {
          "date": row["absence_date"],
          "type": row["absence_type"],
          "hours": to_double(row["hours"] or 0),
          "specifikationsnummer": row["franvaro_specifikationsnummer"],
        }
      )

  # The joined rows are validated up front, so a malformed row is a clean refusal instead of wrong flags later.
  for idx, raw in enumerate(run_employees):
    issues = _row_issue_paths(raw)
    if issues:
      raise AGIIncompleteDataError(
        f"salary_run_employees rad {idx} har ogiltig form (saknar/felaktiga fält: {', '.join(issues)}). "
        + "Detta blockerar AGI-generering eftersom Skatteverket annars skulle få bogus värden "
        + "(till exempel emitterade flaggor eller specifikationsnummer = 0).",
        ["salary_run_employees"],
      )
  parsed_rows = run_employees

  # The förmånsvärde Skatteverket gets is the value after what the employee paid, the one the engine taxed.
  row_benefits: list[TaxableBenefits] = []
  for sre in parsed_rows:
    if sre.get("removed_from_agi"):
      row_benefits.append(NO_BENEFITS)
      continue
    emp = sre.get("employee") or {}
    who = f"Anställd {js_str(emp['specification_number']) if emp.get('specification_number') is not None else '?'}"
    if sre.get("avgifter_category") == "vaxa_stod" and agi_period.period_year * 100 + agi_period.period_month >= VAXA_STOD_AGI_FIELDS_RETIRED_FROM:
      return _failure(
        "AGI_INCOMPLETE_DATA",
        {
          "missing_fields": ["avgifter_category"],
          "message": f"{who}: arbetsgivaravgifterna är beräknade med växa-stödets nedsatta sats, som inte gäller från "
          + "redovisningsperiod 2026-01 (Lag 2025:1334). Räkna om lönekörningen så att fulla avgifter redovisas, "
          + "och ansök om växa-stöd hos Skatteverket i efterhand.",
        },
      )
    resolution = resolve_taxable_benefits(
      [{"item_type": li["item_type"], "amount": li.get("amount") or 0, "benefit_type": li.get("benefit_type")} for li in sre.get("line_items") or []]
    )
    if not resolution.ok or resolution.benefits is None:
      return _failure("AGI_INCOMPLETE_DATA", {"missing_fields": ["line_items"], "message": f"{who}: {resolution.error}"})
    stale = stale_benefit_total_refusal(
      who=who,
      period_year=run["period_year"],
      period_month=run["period_month"],
      document="arbetsgivardeklarationen",
      stored_benefit_values=sre.get("benefit_values"),
      benefits=resolution.benefits,
    )
    if stale:
      return _failure("AGI_INCOMPLETE_DATA", {"missing_fields": ["benefit_values"], "message": stale})
    # The IU would declare the pay as no underlag while the booking and FK487 carry the avgift.
    if _declares_no_avgift_underlag(sre) and _coalesce(sre.get("avgifter_amount_override"), sre["avgifter_amount"]) != 0:
      return _failure(
        "AGI_INCOMPLETE_DATA",
        {
          "missing_fields": ["avgifter_amount_override"],
          "message": f"{who}: avgiftsunderlaget är justerat till 0 kr men arbetsgivaravgiften inte. "
          + "Ett underlag på 0 kr redovisas som ersättning som inte är underlag för socialavgifter (ruta 131-134), "
          + "så sätt även arbetsgivaravgiften till 0 kr i avancerat läge, eller rensa justeringen.",
        },
      )
    if _has_partial_avgift_underlag(sre):
      return _failure(
        "AGI_INCOMPLETE_DATA",
        {
          "missing_fields": ["avgifter_basis_override"],
          "message": f"{who}: avgiftsunderlaget är justerat till ett delvis belopp, som inte går att redovisa i arbetsgivardeklarationen. "
          + "Rensa justeringen i avancerat läge, eller markera att ersättningen inte är underlag för arbetsgivaravgifter.",
        },
      )
    row_benefits.append(resolution.benefits)

  employee_data: list[dict[str, Any]] = []
  for row_idx, sre in enumerate(parsed_rows):
    emp = sre.get("employee")
    line_items = sre.get("line_items") or []
    benefits = row_benefits[row_idx]
    reduction, taxable = benefits.reduction, benefits.taxable_by_type

    def reduced(item_type: str, historical: float, *, reduction: float = reduction, taxable: dict[str, float] = taxable) -> float:
      return taxable[item_type] if reduction > 0 and item_type in taxable else historical

    # A benefit is declared when the payslip HAS it (its förmånsvärde as entered is above 0), at the value after the
    # employee's payment: one paid in full by nettolöneavdrag is still reported, as 0 (TB 1.1.18.2 avsnitt 5.3).
    gross_car = _sum_line_item_amounts(line_items, ("benefit_car",))
    gross_housing = _sum_line_item_amounts(line_items, ("benefit_housing",))
    benefit_fuel = _sum_line_item_amounts(line_items, ("benefit_fuel",))
    # FK012 carries every taxable benefit except bil and drivmedel, kost included (#81), plus the krona-amount for
    # housing (FK041/FK043 are flags).
    fk012_types = ("benefit_meals", "benefit_bike", "benefit_wellness", "benefit_other")
    gross_fk012 = _sum_line_item_amounts(line_items, fk012_types)
    fk012 = gross_fk012
    if reduction > 0:
      fk012 = 0.0
      for t in fk012_types:
        fk012 += taxable.get(t, 0.0)

    absence_events = absence_by_employee.get(sre["employee_id"])
    f_skatt = _is_f_skatt_row(sre)
    # Advanced-mode overrides set during review flow into the filed declaration; F-skatt rows ignore avgifter ones.
    effective_tax = _coalesce(sre.get("tax_withheld_override"), sre["tax_withheld"])
    effective_basis = 0 if f_skatt else _coalesce(sre.get("avgifter_basis_override"), sre["avgifter_basis"])
    data: dict[str, Any] = {
      "personnummer": (emp or {}).get("personnummer") or "",
      "specificationNumber": _coalesce((emp or {}).get("specification_number"), 0),
      "removed": bool(sre.get("removed_from_agi")),
      "grossSalary": sre["gross_salary"],
      "taxWithheld": effective_tax,
      "avgifterBasis": effective_basis,
      # F-skatt pay is underlag for the recipient's egenavgifter (SAL 3 kap. 8 §, #82): FK125/FK126, never FK131.
      "underlag": "egenavgifter" if f_skatt else "ej_socialavgifter" if _declares_no_avgift_underlag(sre) else "arbetsgivaravgifter",
      "benefitsAdjusted": bool(sre.get("benefits_adjusted")),
      # FK050/FK051 flag the TAX-FREE part only: a *_taxable row is the excess over the schablon, already in gross_salary.
      "mileageAllowancePaid": _sum_line_item_amounts(line_items, ("mileage_taxfree",)) > 0,
      "traktamentePaid": _sum_line_item_amounts(line_items, ("traktamente_taxfree",)) > 0,
    }
    if gross_car > 0:
      data["benefitCar"] = reduced("benefit_car", gross_car)
    if benefit_fuel > 0:
      data["benefitFuel"] = benefit_fuel
    if gross_fk012 + gross_housing > 0:
      data["benefitOther"] = fk012 + reduced("benefit_housing", gross_housing)
    if gross_housing > 0:
      # Paid in full it keeps its flag next to FK012 = 0 (kontroll S_155).
      data["housingBenefit"] = (emp or {}).get("housing_benefit_type") or "ej_smahus"
    for key, column in (("sickDays", "sick_days"), ("vabDays", "vab_days"), ("parentalDays", "parental_days")):
      if (sre.get(column) or 0) > 0:
        data[key] = sre[column]
    if absence_events:
      data["absenceEvents"] = absence_events
    employee_data.append(data)

  # An IU is filed only for someone who received something (a tax-free traktamente alone is reported, as FK051); borttag
  # tombstones are always kept.
  def reportable(e: dict[str, Any]) -> bool:
    return (
      e["removed"] is True
      or any(to_double(e.get(k) or 0) > 0 for k in ("grossSalary", "taxWithheld", "benefitFuel", "sickDays", "vabDays", "parentalDays"))
      or any(k in e for k in ("benefitCar", "benefitOther", "housingBenefit"))
      or e["mileageAllowancePaid"]
      or e["traktamentePaid"]
      or len(e.get("absenceEvents") or []) > 0
    )

  employee_data = [e for e in employee_data if reportable(e)]

  # 5. Totals: the whole-krona declared avgifter, computed as Skatteverket does from the declared per-IU underlag. The
  # booking's 2731, the run page and the Lönesammanställning read the same computation (crm#1149). Removed (FK205) rows
  # are tombstones and contribute nothing.
  active = [sre for sre in parsed_rows if not sre.get("removed_from_agi")]
  declared = declared_avgifter_for_run(parsed_rows, run.get("calculation_params"))
  # Regionalt stöd (PH 208): HU carries FK471/FK476 and FK487 is the avgift after the avdrag (IK587, kontroll B_006).
  regional_support = regional_support_for_run(parsed_rows, run.get("calculation_params"))

  # FK497 is the sum of the per-IU truncated FK001 on active IUs.
  total_tax = 0.0
  for sre in active:
    total_tax += to_double(truncate_to_whole_kronor(_coalesce(sre.get("tax_withheld_override"), sre["tax_withheld"]) or 0))
  totals: dict[str, Any] = {
    "totalTax": total_tax,
    "totalAvgifterBasis": declared.total_underlag,
    "totalAvgifterAmount": declared.total_amount - (regional_support.deduction if regional_support else 0),
    "avgifterByCategory": declared.by_category,
  }
  if regional_support:
    totals["regionalSupport"] = {"underlag": regional_support.underlag, "deduction": regional_support.deduction}

  # A soft deadline breadcrumb: a future period, or one more than 13 months back.
  current = stockholm_year_month()
  current_ym = current["year"] * 100 + current["month"]
  period_ym = agi_period.period_year * 100 + agi_period.period_month
  if period_ym > current_ym:
    op_log.warning("AGI generated for future period", companyId=str(company_id), periodYear=agi_period.period_year, periodMonth=agi_period.period_month)
  elif current_ym - period_ym > 13:
    op_log.warning(
      "AGI generated for period > 13 months past", companyId=str(company_id), periodYear=agi_period.period_year, periodMonth=agi_period.period_month
    )

  # 6. The period's declaration decides what this generation may write. A conflict and a filed declaration write
  # nothing, so they are answered before any XML is built.
  def stored_answer(row: dict[str, Any], filed: bool) -> AgiDeclarationResult:
    """The stored declaration with its own figures. Only the per-category breakdown is today's: it is not stored."""
    return AgiDeclarationResult(
      ok=True,
      xml=row["xml_content"],
      agi_declaration_id=row["id"],
      period_year=agi_period.period_year,
      period_month=agi_period.period_month,
      employee_count=int(row["employee_count"] or 0),
      is_correction=True,
      totals={
        **totals,
        "totalTax": to_double(row["total_tax"] or 0),
        "totalAvgifterBasis": to_double(row["total_avgifter_basis"] or 0),
        "totalAvgifterAmount": to_double(row["total_avgifter"] or 0),
      },
      org_number=company_data["orgNumber"],
      unchanged=True,
      filed=filed,
    )

  async def read_and_decide() -> AgiDeclarationResult | _WriteTarget:
    read = await _read_agi_period(session, company_id, agi_period, run)
    if read.error is not None:
      return _failure("DATABASE_ERROR", database_error_fields(read.error))
    decision = decide_agi_write(read.row, run, read.holder)
    if decision == "conflict" and read.row is not None:
      details: dict[str, Any] = {"period": format_agi_period_dashed(agi_period), "other_salary_run_id": read.row["salary_run_id"]}
      if read.holder:
        details["other_run_period"] = format_agi_period_dashed(AgiReportingPeriod(read.holder["period_year"], read.holder["period_month"]))
      return _failure("AGI_PERIOD_CONFLICT", details, 409)
    if decision == "filed" and read.row is not None:
      return stored_answer(read.row, True)
    # Every write, the month's first included, is refused while another live run is paid out in the same month: this
    # declaration would leave that run's pay out (crm#1768).
    others = await agi_period_runs.read_other_runs_paid_in_period(
      session, company_id, period_year=agi_period.period_year, period_month=agi_period.period_month, run=run
    )
    if others.error is not None:
      return _failure("DATABASE_ERROR", database_error_fields(others.error))
    if others.runs:
      conflict = agi_period_runs.agi_period_conflict_details(
        period_year=agi_period.period_year,
        period_month=agi_period.period_month,
        runs=others.runs,
        explain=lambda named, period: (
          f"{named} hör också till redovisningsperiod {period}. "
          + "Arbetsgivardeklarationen för en månad ska omfatta alla utbetalningar den månaden, och Fortknox kan ännu inte "
          + "slå ihop flera lönekörningar till en deklaration, så den här körningen deklareras inte ensam. "
          + f"Lämna in deklarationen för {period} med summan av körningarna i Skatteverkets e-tjänst."
        ),
      )
      return _failure("AGI_PERIOD_CONFLICT", conflict, 409)
    return _WriteTarget(decision, read.row)

  target = await read_and_decide()
  if isinstance(target, AgiDeclarationResult):
    return target
  is_correction = target.row is not None

  # A month whose first declaration is filed takes no frånvarouppgift: this one is a rättelse (Kontroller ba_824). Read
  # only when the XML would carry one.
  franvarouppgifter = franvarouppgift_count(agi_period.period_year, agi_period.period_month, employee_data)
  period_filed = False
  if franvarouppgifter > 0:
    filing = await agi_period_filed.agi_period_filed(
      session, company_id, period_year=agi_period.period_year, period_month=agi_period.period_month, declaration=target.row
    )
    if filing.error is not None:
      return _failure("DATABASE_ERROR", database_error_fields(filing.error))
    period_filed = filing.filed
    if period_filed:
      op_log.info(
        "AGI rättelse leaves out frånvarouppgifter: the month is filed (Kontroller ba_824)",
        companyId=str(company_id),
        periodYear=agi_period.period_year,
        periodMonth=agi_period.period_month,
        leftOut=franvarouppgifter,
      )

  # 7. The XML.
  try:
    xml = generate_agi_xml(company_data, employee_data, totals, period_filed)
  except AGIIncompleteDataError as err:
    return _failure("AGI_INCOMPLETE_DATA", {"missing_fields": err.missing_fields, "message": str(err)})
  except AGIPayloadTooLargeError as err:
    return _failure("AGI_PAYLOAD_TOO_LARGE", {"message": str(err), "size_bytes": err.size_bytes, "limit_bytes": err.limit_bytes}, 413)
  # The declared whole-krona totals exactly as serialised (FK497/FK487): what the skattekonto draw is matched against.
  content = {
    "xml_content": xml,
    "individuppgifter": build_individuppgifter_snapshot(employee_data),
    "total_gross": run["total_gross"],
    "total_tax": totals["totalTax"],
    "total_avgifter_basis": totals["totalAvgifterBasis"],
    "total_avgifter": totals["totalAvgifterAmount"],
    "employee_count": len(employee_data),
  }
  keys = {
    "company_id": str(company_id),
    "user_id": str(user_id),
    "salary_run_id": run["id"],
    "period_year": agi_period.period_year,
    "period_month": agi_period.period_month,
  }

  # 8. Write: compare-and-set on the row as read. A miss means something else wrote the period in between (another
  # generation, the submit, the kvittens): read and decide once more, then give up rather than write over it blind.
  agi_declaration_id: str | None = None
  for round_ in range(2):
    if round_ > 0:
      target = await read_and_decide()
      if isinstance(target, AgiDeclarationResult):
        return target
      is_correction = target.row is not None
    if write_only_if_changed and target.decision == "update_own" and target.row is not None and _stored_declaration_matches(target.row, content):
      return stored_answer(target.row, False)
    written = await _write_agi_declaration(session, target, keys, content)
    if written.failed:
      return _failure("DATABASE_ERROR", database_error_fields(written.error))
    agi_declaration_id = written.id
    if agi_declaration_id is not None:
      break
  if agi_declaration_id is None:
    op_log.warning(
      "agi_declarations write missed twice; refusing",
      companyId=str(company_id),
      periodYear=agi_period.period_year,
      periodMonth=agi_period.period_month,
    )
    return _failure("AGI_GENERATION_CONFLICT", {"period": format_agi_period_dashed(agi_period)}, 409)

  # 9. Stamp the generation time.
  await update_returning(session, "salary_runs", {"agi_generated_at": _iso_now()}, {"id": salary_run_id, "company_id": company_id}, returning="id")

  # 10. agi.generated, best-effort.
  try:
    await event_bus.emit(
      event(
        AgiGenerated(
          agi_id=agi_declaration_id,
          period_year=agi_period.period_year,
          period_month=agi_period.period_month,
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    op_log.warning("agi.generated emit failed", error=str(err))

  op_log.info(
    "AGI declaration generated",
    requestId=request_id,
    salaryRunId=salary_run_id,
    agiDeclarationId=agi_declaration_id,
    isCorrection=is_correction,
    employeeCount=len(employee_data),
  )
  return AgiDeclarationResult(
    ok=True,
    xml=xml,
    agi_declaration_id=agi_declaration_id,
    period_year=agi_period.period_year,
    period_month=agi_period.period_month,
    employee_count=len(employee_data),
    is_correction=is_correction,
    totals=totals,
    org_number=company_data["orgNumber"],
  )
