"""salary's scripts (salary.script.01): scripts/import-tax-tables.ts and scripts/salary/recalculate-draft-run.ts.

  uv run python -m api.cli salary import-tax-tables --year 2026
  uv run python -m api.cli salary recalculate-draft-run --company <uuid> --run <uuid> [--env <file>]
  uv run python -m api.cli salary recalculate-draft-run --company <uuid> --run <uuid> --apply [--acknowledge-gross-deduction]

import-tax-tables parses Skatteverket's SKV 434 monthly tables (fixed-width TXT, committed under
docs/reference/tax-tables/<year>/) into the emergency fallback module api.salary.tax_tables_fallback. Run it when
Skatteverket publishes a new year's tables.

recalculate-draft-run is the support one-shot that presses "Räkna om" on a customer's DRAFT salary run, without
being a member of the company: dry run by default, refuses any status past draft, and refuses --apply while a stored
bruttolöneavdrag looks like the pre-fix benefit-payment workaround until a person acknowledges it. It calls the same
api.salary.run_calculation the product calls; the refusals and the row inspection live in
api.salary.recalculate_draft_run. `--env` names a Fortknox settings file (FORTKNOX_POSTGRES_* of the target, default
the API's own); the banner prints the database it points at. Treat the target as PRODUCTION: read the dry run first.
"""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import typer
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_regex import js_re
from api.documents.js_number import js_parse_int

app = typer.Typer(no_args_is_help=True, help="Salary tools (SKV 434 tax table import, draft run recalculation for support).")

ROOT = Path(__file__).resolve().parents[5]


def _err(message: str) -> None:
  typer.echo(message, err=True)


@dataclass(frozen=True, slots=True)
class Out:
  log: Callable[[str], None]
  err: Callable[[str], None]


# ── import-tax-tables ─────────────────────────────────────────────────────────────────────────────────────────────

type TaxRow = tuple[int, int, int, int, int, int, int, int, int]
"""(incomeFrom, incomeTo, col1, col2, col3, col4, col5, col6, isPercent)."""


@dataclass(frozen=True, slots=True)
class ParsedTable:
  table_number: int
  rows: list[TaxRow]


@dataclass(frozen=True, slots=True)
class ParsedLine:
  table: int
  row: TaxRow


class TaxTableImportError(Exception):
  pass


TAX_TABLE_SOURCE = "docs/reference/tax-tables/{year}/allmanna-tabeller-manad.txt"
TAX_TABLE_OUTPUT = "services/api/src/api/salary/tax_tables_fallback.py"

_DIGITS = js_re(r"^\d+$")
_TRIM = js_re(r"^\s+|\s+$")
_LINE_BREAK = re.compile(r"\r?\n")


def _trim(value: str) -> str:
  """String.prototype.trim (JS whitespace)."""
  return _TRIM.sub("", value)


def parse_year(raw: str | None) -> int:
  """parseArgs: the --year value, parseInt-lenient, within 2000-2100."""
  if not raw:
    raise TaxTableImportError("Missing --year argument")
  year = js_parse_int(raw)
  if year is None or year < 2000 or year > 2100:
    raise TaxTableImportError(f"Invalid year: {raw}")
  return year


def parse_line(line: str) -> ParsedLine | None:
  """One SKV 434 record (49 chars), or None for a line that is not a monthly B- or %-row.

  Record format: chars 0-4 prefix ("30B29" monthly/belopp table 29, "30%29" monthly/percent), 5-11 income_from,
  12-18 income_to (blank on the open-ended top %-row), then six 5-char columns (SEK on B-rows, percent on %-rows)."""
  clean = line.removeprefix("﻿")
  if len(clean) < 49:
    return None

  prefix = clean[0:5]
  # B-rows carry absolute SEK amounts, %-rows percentages for incomes above the highest B-row bracket. Both are
  # needed for correct withholding.
  if prefix[2] != "B" and prefix[2] != "%":
    return None
  # The day-count prefix must be "30" (monthly). Skatteverket also publishes two-week tables whose rows differ only in
  # this prefix ("14B29" vs "30B29"): a two-week row must fail the import loudly, never merge into the monthly data.
  day_count = prefix[0:2]
  if day_count == "14":
    raise TaxTableImportError(f'Two-week table row (prefix "{prefix}") in monthly import: wrong source file? Line: {clean}')
  if day_count != "30":
    return None
  is_percent = prefix[2] == "%"

  table = js_parse_int(prefix[3:5])
  if table is None:
    return None

  # A malformed column falling back to 0 would bake 0 kr / 0 % withholding into the fallback data: fail instead.
  def parse_column(start: int) -> int:
    raw = _trim(clean[start : start + 5])
    if not _DIGITS.search(raw):
      raise TaxTableImportError(f'Malformed column value "{raw}" in line: {clean}')
    return int(raw)

  # Income boundaries get the same digits-only rule. A blank income_to is legal only on the open-ended top %-row
  # (emitted as 0, the loader's open-ended sentinel).
  def parse_income(start: int, allow_blank: bool) -> int:
    raw = _trim(clean[start : start + 7])
    if raw == "":
      if not allow_blank:
        raise TaxTableImportError(f"Missing income boundary in line: {clean}")
      return 0
    if not _DIGITS.search(raw):
      raise TaxTableImportError(f'Malformed income boundary "{raw}" in line: {clean}')
    return int(raw)

  income_from = parse_income(5, False)
  income_to = parse_income(12, is_percent)
  columns = [parse_column(start) for start in (19, 24, 29, 34, 39, 44)]
  return ParsedLine(table=table, row=(income_from, income_to, *columns, 1 if is_percent else 0))  # type: ignore[arg-type]


def parse_content(content: str) -> list[ParsedTable]:
  """parseFile on the file's text: rows grouped per table, each sorted by income_from, tables by number."""
  by_table: dict[int, list[TaxRow]] = {}
  for raw_line in _LINE_BREAK.split(content):
    if not _trim(raw_line):
      continue
    parsed = parse_line(raw_line)
    if parsed is None:
      continue
    by_table.setdefault(parsed.table, []).append(parsed.row)
  return sorted((ParsedTable(number, sorted(rows, key=lambda r: r[0])) for number, rows in by_table.items()), key=lambda t: t.table_number)


def parse_file(path: Path) -> list[ParsedTable]:
  return parse_content(path.read_text(encoding="utf-8"))


def check_tables(tables: list[ParsedTable]) -> None:
  """main()'s guards: some rows, and every table with both sections (a B-only table would clamp high incomes to the
  last krona bracket and silently under-withhold)."""
  if not tables:
    raise TaxTableImportError("No rows parsed: check input file format")
  for t in tables:
    percent_rows = sum(1 for r in t.rows if r[8] == 1)
    if percent_rows == 0 or percent_rows == len(t.rows):
      raise TaxTableImportError(f"Table {t.table_number}: expected both B-rows and %-rows, got {percent_rows}/{len(t.rows)} percent rows")


def emit_module(years: Mapping[int, list[ParsedTable]]) -> str:
  """The api.salary.tax_tables_fallback module for the given years' tables."""
  out = ['"""AUTO-GENERATED by `api.cli salary import-tax-tables` (port of scripts/import-tax-tables.ts): do not edit by hand.', ""]
  for year, tables in sorted(years.items()):
    out.append(f"Source: {TAX_TABLE_SOURCE.format(year=year)} (Skatteverket SKV 434)")
    out.append(f"Rows: {sum(len(t.rows) for t in tables)} across tables {', '.join(str(t.table_number) for t in tables)}")
  out += [
    "",
    "Emergency fallback for api.salary.tax_tables when the Skatteverket open-data API is unreachable; never the primary",
    "source. Each row is (incomeFrom, incomeTo, col1, col2, col3, col4, col5, col6, isPercent): isPercent 0 means the",
    "columns are SEK amounts (incomes up to 80 000 kr/month), 1 a percent of the whole monthly income; incomeTo 0 marks",
    'the open-ended top row. Tables are keyed by municipal tax rate number."""',
    "",
    "type FallbackTaxRow = tuple[int, int, int, int, int, int, int, int, int]",
    "type FallbackTaxYear = dict[int, tuple[FallbackTaxRow, ...]]",
    "",
  ]
  for year, tables in sorted(years.items()):
    out.append(f"FALLBACK_TAX_TABLES_{year}: FallbackTaxYear = {{")
    for t in tables:
      out.append(f"  {t.table_number}: (")
      out.extend(f"    ({', '.join(str(v) for v in row)})," for row in t.rows)
      out.append("  ),")
    out += ["}", ""]
  out += [
    f"FALLBACK_TAX_TABLES: dict[int, FallbackTaxYear] = {{{', '.join(f'{y}: FALLBACK_TAX_TABLES_{y}' for y in sorted(years))}}}",
    "",
    f"FALLBACK_TAX_TABLE_YEARS: frozenset[int] = frozenset({{{', '.join(str(y) for y in sorted(years))}}})",
    "",
  ]
  return "\n".join(out)


def committed_tax_table_years() -> list[int]:
  """The years with a committed SKV 434 TXT."""
  return sorted(int(p.parent.name) for p in (ROOT / "docs/reference/tax-tables").glob("*/allmanna-tabeller-manad.txt"))


def import_tax_tables(inputs: Mapping[int, Path], output_path: Path, log: Callable[[str], None]) -> None:
  years: dict[int, list[ParsedTable]] = {}
  for year, input_path in sorted(inputs.items()):
    log(f"Reading {input_path}")
    tables = parse_file(input_path)
    check_tables(tables)
    total_rows = sum(len(t.rows) for t in tables)
    percent_total = sum(1 for t in tables for r in t.rows if r[8] == 1)
    log(f"Parsed {len(tables)} tables ({', '.join(str(t.table_number) for t in tables)}), {total_rows} rows total ({percent_total} percent rows)")
    years[year] = tables
  source = emit_module(years)
  output_path.write_text(source, encoding="utf-8")
  log(f"Wrote {output_path} ({len(source):,} bytes)")


@app.command("import-tax-tables")
def import_tax_tables_command(
  year: Annotated[str | None, typer.Option("--year", help="The tables' year; reads docs/reference/tax-tables/<year>/.")] = None,
  input_path: Annotated[Path | None, typer.Option("--input", help="SKV 434 TXT to read instead of the committed one.")] = None,
  output_path: Annotated[Path | None, typer.Option("--output", help="Module to write instead of api/salary/tax_tables_fallback.py.")] = None,
) -> None:
  """Parse Skatteverket's SKV 434 monthly tax tables (allmänna tabeller, månad) into the bundled emergency fallback
  used when Skatteverket's open-data API is unreachable. Writing the bundled module keeps every other committed
  year: around New Year payroll needs both."""
  try:
    parsed_year = parse_year(year)
    kept = committed_tax_table_years() if output_path is None else []
    inputs = {y: ROOT / TAX_TABLE_SOURCE.format(year=y) for y in [*kept, parsed_year]}
    if input_path is not None:
      inputs[parsed_year] = input_path
    import_tax_tables(inputs, output_path or ROOT / TAX_TABLE_OUTPUT, typer.echo)
  except (TaxTableImportError, OSError) as e:
    _err(str(e))
    raise typer.Exit(1) from e


# ── recalculate-draft-run ─────────────────────────────────────────────────────────────────────────────────────────

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
ACKNOWLEDGE = "--acknowledge-gross-deduction"
USAGE = f"Usage: uv run python -m api.cli salary recalculate-draft-run --company <uuid> --run <uuid> [--apply] [{ACKNOWLEDGE}]"
ACTOR_LABEL = "cli:salary-recalculate-draft-run"

TOTAL_COLUMNS = (
  "gross_salary",
  "gross_deductions",
  "benefit_values",
  "taxable_income",
  "tax_withheld",
  "net_deductions",
  "net_salary",
  "avgifter_basis",
  "avgifter_amount",
)

# Run-level totals: the only before/after there is for an empty roster.
RUN_TOTAL_COLUMNS = (
  "total_gross",
  "total_tax",
  "total_net",
  "total_avgifter",
  "total_vacation_accrual",
  "total_employer_cost",
)

RULE = "---------------------------------------------------------"

type Step = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RecalculateOptions:
  company_id: str
  run_id: str
  apply: bool = False
  acknowledged: bool = False


def _flag_value(value: str | None) -> str | None:
  """argValue(flag)?.trim(): a value that is itself a flag counts as missing."""
  if not value or value.startswith("--"):
    return None
  return _trim(value)


def recalculate_options_error(company_id: str | None, run_id: str | None) -> list[str] | None:
  """The script's checks before any settings or database: the lines it printed, or None."""
  if not company_id or not run_id:
    return ["--company <uuid> and --run <uuid> are both required: this script never sweeps.", USAGE]
  if not UUID_RE.fullmatch(company_id):
    return [f"--company must be a uuid, got: {company_id}"]
  if not UUID_RE.fullmatch(run_id):
    return [f"--run must be a uuid, got: {run_id}"]
  return None


def _js_string(value: Any) -> str:
  """`String(value)` of a PostgREST JSON value."""
  from api.common.js_json import js_number

  if value is None:
    return "null"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    return js_number(value)
  return str(value)


def _print_run_totals(log: Callable[[str], None], label: str, run: Mapping[str, Any]) -> None:
  log(f"  {label}")
  for column in RUN_TOTAL_COLUMNS:
    value = run.get(column)
    log(f"    {column.ljust(24)} {('-' if value is None else _js_string(value)).rjust(12)}")


def _print_totals(log: Callable[[str], None], label: str, totals: Mapping[str, Any]) -> None:
  log(f"  {label}")
  for column in TOTAL_COLUMNS:
    log(f"    {column.ljust(18)} {_js_string(totals.get(column)).rjust(12)}")


def _name_of(payslip: Mapping[str, Any]) -> str:
  employee = payslip.get("employee")
  return f"{_js_string(employee['first_name'])} {_js_string(employee['last_name'])}" if employee else payslip["employee_id"]


class ReadError(Exception):
  pass


async def _read(session: AsyncSession, table: str, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  from api.salary.rows import attempt, db_message, json_rows

  result = await attempt(session, sql, params)
  if result.error is not None:
    raise ReadError(f"Could not read {table}: {db_message(result.error)}")
  return json_rows(result)


async def load_payslips(session: AsyncSession, o: RecalculateOptions) -> list[dict[str, Any]]:
  """The run's payslips with their totals, the employee's name and the stored line items."""
  payslips = await _read(
    session,
    "salary_run_employees",
    f"SELECT sre.id, sre.employee_id, {', '.join(f'sre.{c}' for c in TOTAL_COLUMNS)}, e.id AS e_id, e.first_name, e.last_name "
    + "FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.salary_run_id = CAST(CAST(:run AS text) AS uuid) AND sre.company_id = CAST(CAST(:company AS text) AS uuid)",
    {"run": o.run_id, "company": o.company_id},
  )
  items = await _read(
    session,
    "salary_run_employees",
    "SELECT salary_run_employee_id, item_type, description, amount, is_gross_deduction, source_benefit_id, source_recurring_line_id, sort_order "
    + "FROM salary_line_items WHERE salary_run_employee_id = ANY(CAST(:ids AS uuid[]))",
    {"ids": [p["id"] for p in payslips]},
  )
  by_payslip: dict[str, list[dict[str, Any]]] = {}
  for item in items:
    by_payslip.setdefault(item.pop("salary_run_employee_id"), []).append(item)
  for p in payslips:
    e_id, first, last = p.pop("e_id"), p.pop("first_name"), p.pop("last_name")
    p["employee"] = {"first_name": first, "last_name": last} if e_id is not None else None
    p["line_items"] = by_payslip.get(p["id"], [])
  return payslips


async def run_recalculate_draft_run(session: AsyncSession, o: RecalculateOptions, *, target: str, out: Out, checkpoint: Step) -> int:
  """The script's main(): read the run, refuse anything but a draft of the named company, print every payslip's stored
  rows, totals, bruttolöneavdrag (flagging the workaround) and active recurring lines; with --apply recalculate,
  `checkpoint` (commit) and print before/after and the warnings. Answers the exit code."""
  import structlog

  from api.salary.recalculate_draft_run import ACKNOWLEDGE_FLAG, apply_refusal, describe_row, inspect_stored_payslip, recalculation_refusal
  from api.salary.run_calculation import run_salary_calculation

  log = out.log
  # The flag is parsed by the command; the refusal text that names it lives in the lib. One name, checked.
  if ACKNOWLEDGE_FLAG != ACKNOWLEDGE:
    raise RuntimeError(f"Flag name drift: script parses {ACKNOWLEDGE}, lib documents {ACKNOWLEDGE_FLAG}")

  try:
    runs = await _read(
      session,
      "salary_runs",
      "SELECT id, company_id, status, period_year, period_month, payment_date, "
      + ", ".join(RUN_TOTAL_COLUMNS)
      + " FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid)",
      {"id": o.run_id},
    )
  except ReadError as e:
    out.err(str(e))
    return 1
  run = runs[0] if runs else None
  refusal = recalculation_refusal(run, o.company_id)
  if refusal or run is None:
    out.err(f"REFUSED: {refusal}")
    return 1

  log(RULE)
  log("Recalculate draft salary run")
  log(RULE)
  log(f"Database     : {target}")
  log(f"Company      : {o.company_id}")
  log(f"Salary run   : {o.run_id} ({run['period_year']}-{run['period_month']:02d}, payout {run['payment_date']}, status {run['status']})")
  log(f"Mode         : {'APPLY (recalculates and writes)' if o.apply else 'DRY RUN (no writes)'}")
  log(RULE)

  try:
    before = await load_payslips(session, o)
  except ReadError as e:
    out.err(str(e))
    return 1
  if not before:
    # Not a refusal: the calculation treats an empty roster as valid (a registered employer still files a
    # nolldeklaration) and writes all-zero totals plus the calculation_params snapshot.
    log("\nThe salary run has no payslips: an empty roster. Recalculating writes all-zero run totals.")

  log("\nSalary run")
  _print_run_totals(log, "Stored run totals:", run)

  flagged_count = 0
  for payslip in before:
    log(f"\n{_name_of(payslip)}")
    log("  Stored rows (what the last calculation produced):")
    rows = sorted(payslip["line_items"], key=lambda r: r.get("sort_order") or 0)
    for row in rows:
      log(f"    {describe_row(row)}")
    _print_totals(log, "Stored totals:", payslip)

    inspection = inspect_stored_payslip(rows)
    if inspection.resolution_error:
      log(f"  !! The calculation will REFUSE this payslip: {inspection.resolution_error}")
    if inspection.gross_deductions:
      log("  Bruttolöneavdrag rows (read these before --apply):")
      for row in inspection.gross_deductions:
        flagged = any(row is f for f in inspection.flagged)
        log(f"    {'!! FLAGGED' if flagged else '          '} {describe_row(row)}")
    if inspection.flagged:
      flagged_count += len(inspection.flagged)
      log(
        "  !! FLAGGED = equals, to the öre, what the employee's benefit payment takes off the förmånsvärde. "
        + "The likely pre-fix workaround: recalculating with it lowers the tax base twice (tax and avgifter too low)."
      )

    # What the recalculation re-derives from, so a stale stored row and a workaround that returns every month are
    # both visible.
    try:
      recurring = await _read(
        session,
        "employee_recurring_lines",
        "SELECT item_type, description, amount, valid_from, valid_to FROM employee_recurring_lines "
        + "WHERE employee_id = CAST(CAST(:e AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid) AND is_active = true",
        {"e": payslip["employee_id"], "c": o.company_id},
      )
    except ReadError as e:
      out.err(str(e))
      return 1
    if recurring:
      log("  Active recurring lines in the register (re-derived on recalculation, return every month):")
      for line in recurring:
        valid_to = "open" if line["valid_to"] is None else line["valid_to"]
        description = "" if line["description"] is None else line["description"]
        log(
          f"    {_js_string(line['item_type']).ljust(32)} {_js_string(line['amount']).rjust(12)}  {_js_string(line['valid_from'])} to {valid_to}  {description}"
        )

  log("")
  if not o.apply:
    log("DRY RUN: nothing was written.")
    if flagged_count > 0:
      log(f"{flagged_count} row(s) FLAGGED above. {apply_refusal(flagged_count, False)}")
    else:
      log("Re-run with --apply to recalculate.")
    return 0

  stop = apply_refusal(flagged_count, o.acknowledged)
  if stop:
    out.err(f"REFUSED: {stop}")
    return 1

  result = await run_salary_calculation(
    session,
    company_id=UUID(o.company_id),
    salary_run_id=o.run_id,
    log=structlog.get_logger("scripts.salary.recalculate-draft-run"),
    request_id=f"support-recalculate-{o.run_id}",
  )
  if not result.ok or result.run is None:
    out.err(f"Calculation failed: {result.code}")
    out.err(json.dumps(result.details, indent=2, ensure_ascii=False, default=str))
    return 1
  await checkpoint()

  log("\nSalary run")
  _print_run_totals(log, "Before:", run)
  _print_run_totals(log, "After:", result.run)

  after = await load_payslips(session, o)
  for payslip in after:
    previous = next((p for p in before if p["id"] == payslip["id"]), None)
    log(f"\n{_name_of(payslip)}")
    if previous:
      _print_totals(log, "Before:", previous)
    _print_totals(log, "After:", payslip)

  log("")
  if result.warnings:
    log('Calculation warnings (the customer sees these on "Räkna om" too):')
    for warning in result.warnings:
      log(f"  !! {warning}")
  else:
    log("No calculation warnings.")
  log(f"\nDone. Recalculated {len(after)} payslip(s) on draft run {o.run_id}.")
  return 0


@asynccontextmanager
async def _session(target_settings: Any, company_id: str) -> AsyncIterator[AsyncSession]:
  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker

  engine = create_async_engine(
    dsn=str(target_settings.get_postgres_dsn("asyncpg")),
    application_name=f"{target_settings.ENV.value}.recalculate-draft-run",
    pool_size=1,
    pool_recycle=target_settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=target_settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    # The service role's context: a system actor in the named company, no user.
    with db_context(DBContext(company_id=UUID(company_id), actor_type="system", actor_label=ACTOR_LABEL)):
      async with create_async_sessionmaker(engine)() as session:
        try:
          yield session
        finally:
          await session.rollback()
  finally:
    await engine.dispose()


@app.command("recalculate-draft-run")
def recalculate_draft_run_command(
  company: Annotated[str | None, typer.Option("--company", help="The customer's company.")] = None,
  run: Annotated[str | None, typer.Option("--run", help="The draft salary run.")] = None,
  apply: Annotated[bool, typer.Option("--apply", help="Recalculate and write; without it nothing is changed.")] = False,
  acknowledged: Annotated[bool, typer.Option(ACKNOWLEDGE, help="Lift the stop on a FLAGGED bruttolöneavdrag after reading it.")] = False,
  env: Annotated[Path | None, typer.Option("--env", help="Settings file of the target (default: the API's own); the banner prints the database.")] = None,
) -> None:
  """Recalculate a customer's DRAFT salary run ("Räkna om") for support. Any other status is refused. Dry run unless
  --apply."""
  company_id, run_id = _flag_value(company), _flag_value(run)
  # Refuse before touching settings or the database: a run without an explicit company and salary run is never what
  # support meant.
  if (lines := recalculate_options_error(company_id, run_id)) is not None:
    for line in lines:
      _err(line)
    raise typer.Exit(1)
  assert company_id is not None and run_id is not None
  options = RecalculateOptions(company_id=company_id, run_id=run_id, apply=apply, acknowledged=acknowledged)
  code = asyncio.run(_recalculate(env, options))
  if code:
    raise typer.Exit(code)


async def _recalculate(env: Path | None, options: RecalculateOptions) -> int:
  from api.bookkeeping.year_end_undo import target_label
  from api.settings import Settings, settings

  try:
    target_settings = Settings(_env_file=env) if env is not None else settings  # type: ignore[call-arg]
    target = target_label(
      user=target_settings.POSTGRES_USER, host=target_settings.POSTGRES_HOST, port=target_settings.POSTGRES_PORT, database=target_settings.POSTGRES_DB
    )
    async with _session(target_settings, options.company_id) as session:
      return await run_recalculate_draft_run(session, options, target=target, out=Out(log=typer.echo, err=_err), checkpoint=session.commit)
  except Exception as e:
    _err(f"Failed: {e}")
    return 1
