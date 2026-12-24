"""salary's scripts (salary.script.01): scripts/import-tax-tables.ts.

  uv run python -m api.cli salary import-tax-tables --year 2026

import-tax-tables parses Skatteverket's SKV 434 monthly tables (fixed-width TXT, committed under
docs/reference/tax-tables/<year>/) into the emergency fallback module api.salary.tax_tables_fallback. Run it when
Skatteverket publishes a new year's tables.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer

from api.common.js_regex import js_re
from api.documents.js_number import js_parse_int

app = typer.Typer(no_args_is_help=True, help="Salary tools (SKV 434 tax table import).")

ROOT = Path(__file__).resolve().parents[5]


@app.callback()
def _group() -> None:
  """Keeps the command name on the line while the group holds one command."""


def _err(message: str) -> None:
  typer.echo(message, err=True)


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
