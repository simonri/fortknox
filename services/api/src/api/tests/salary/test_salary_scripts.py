"""salary.script.01: `api.cli salary import-tax-tables` (scripts/import-tax-tables.ts).

TestParseLine ports scripts/__tests__/import-tax-tables.test.ts (5 cases). Accounted had no tests of the rest: the
import is pinned to the committed SKV 434 TXT (it must reproduce api.salary.tax_tables_fallback row for row).
"""

from pathlib import Path
from typing import Any

import pytest
from api.cli.salary import (
  ROOT,
  TAX_TABLE_OUTPUT,
  TAX_TABLE_SOURCE,
  ParsedLine,
  ParsedTable,
  TaxTableImportError,
  app,
  check_tables,
  committed_tax_table_years,
  emit_module,
  parse_content,
  parse_file,
  parse_line,
  parse_year,
)
from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLES
from typer.testing import CliRunner


def record(prefix: str, income_from: str, income_to: str, cols: tuple[str, ...] = ("100", "200", "300", "400", "500", "600")) -> str:
  """A fixed-width SKV 434 record: prefix(5) income_from(7) income_to(7) then six 5-char columns = 49 chars."""
  return prefix + income_from.rjust(7) + income_to.rjust(7) + "".join(c.rjust(5) for c in cols)


class TestParseLine:
  def test_parses_a_monthly_b_row(self) -> None:
    assert parse_line(record("30B29", "20001", "20200")) == ParsedLine(table=29, row=(20001, 20200, 100, 200, 300, 400, 500, 600, 0))

  def test_parses_a_monthly_percent_row_with_a_blank_open_ended_upper_bound(self) -> None:
    parsed = parse_line(record("30%29", "80001", "", ("32", "30", "32", "28", "33", "34")))
    assert parsed == ParsedLine(table=29, row=(80001, 0, 32, 30, 32, 28, 33, 34, 1))

  def test_throws_loudly_on_a_two_week_14b_row_instead_of_merging_it_into_monthly_data(self) -> None:
    with pytest.raises(TaxTableImportError, match="Two-week table row"):
      parse_line(record("14B29", "20001", "20200"))
    with pytest.raises(TaxTableImportError, match="Two-week table row"):
      parse_line(record("14%29", "80001", ""))

  def test_skips_rows_with_an_unknown_day_count_prefix(self) -> None:
    assert parse_line(record("90B29", "20001", "20200")) is None

  def test_skips_non_table_lines_headers_short_lines(self) -> None:
    assert parse_line("RUBRIK ALLMANNA TABELLER 2026") is None
    assert parse_line("") is None


class TestParseLineGuards:
  def test_strips_a_leading_bom(self) -> None:
    assert parse_line("﻿" + record("30B29", "1", "2000")) == ParsedLine(table=29, row=(1, 2000, 100, 200, 300, 400, 500, 600, 0))

  @pytest.mark.parametrize(
    ("line", "message"),
    [
      (record("30B29", "1", "2000", ("1x0", "0", "0", "0", "0", "0")), 'Malformed column value "1x0"'),
      (record("30B29", "1", "2000", ("", "0", "0", "0", "0", "0")), 'Malformed column value ""'),
      (record("30B29", "1", "", ("0", "0", "0", "0", "0", "0")), "Missing income boundary"),
      (record("30B29", "1a", "2000"), 'Malformed income boundary "1a"'),
      (record("30B29", "1", "2000", ("٣", "0", "0", "0", "0", "0")), 'Malformed column value "٣"'),
    ],
  )
  def test_fails_on_a_malformed_value_instead_of_reading_zero(self, line: str, message: str) -> None:
    with pytest.raises(TaxTableImportError, match=message):
      parse_line(line)

  def test_reads_the_table_number_as_parse_int_does(self) -> None:
    assert parse_line(record("30B9 ", "1", "2000")) == ParsedLine(table=9, row=(1, 2000, 100, 200, 300, 400, 500, 600, 0))
    assert parse_line(record("30Bxx", "1", "2000")) is None


class TestParseYear:
  @pytest.mark.parametrize(
    ("raw", "message"),
    [
      (None, "Missing --year argument"),
      ("", "Missing --year argument"),
      ("abc", "Invalid year: abc"),
      ("1999", "Invalid year: 1999"),
      ("2101", "Invalid year: 2101"),
    ],
  )
  def test_refuses(self, raw: str | None, message: str) -> None:
    with pytest.raises(TaxTableImportError, match=f"^{message}$"):
      parse_year(raw)

  def test_reads_the_year_as_parse_int_does(self) -> None:
    assert parse_year("2026x") == 2026


class TestImportTaxTables:
  @pytest.mark.parametrize("year", [2026, 2027])
  def test_the_committed_txt_reproduces_the_bundled_fallback_row_for_row(self, year: int) -> None:
    tables = parse_file(ROOT / TAX_TABLE_SOURCE.format(year=year))
    assert {t.table_number: tuple(t.rows) for t in tables} == FALLBACK_TAX_TABLES[year]
    check_tables(tables)

  def test_emits_the_bundled_module_with_every_committed_year(self) -> None:
    assert committed_tax_table_years() == [2026, 2027]
    emitted = emit_module({year: parse_file(ROOT / TAX_TABLE_SOURCE.format(year=year)) for year in committed_tax_table_years()})
    assert emitted == (ROOT / TAX_TABLE_OUTPUT).read_text(encoding="utf-8")
    assert "Rows: 7966 across tables 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42" in emitted

  def test_groups_per_table_sorted_by_income_and_table(self) -> None:
    content = "\r\n".join([record("30B30", "201", "300"), "", record("30%29", "80001", ""), record("30B29", "1", "200"), "header"])
    assert parse_content(content) == [
      ParsedTable(29, [(1, 200, 100, 200, 300, 400, 500, 600, 0), (80001, 0, 100, 200, 300, 400, 500, 600, 1)]),
      ParsedTable(30, [(201, 300, 100, 200, 300, 400, 500, 600, 0)]),
    ]

  def test_refuses_no_rows_and_a_table_without_both_sections(self) -> None:
    with pytest.raises(TaxTableImportError, match="No rows parsed"):
      check_tables([])
    with pytest.raises(TaxTableImportError, match="^Table 30: expected both B-rows and %-rows, got 0/1 percent rows$"):
      check_tables(parse_content("\n".join([record("30B29", "1", "200"), record("30%29", "80001", ""), record("30B30", "1", "200")])))

  def test_the_command_writes_the_module(self, tmp_path: Path) -> None:
    source = tmp_path / "in.txt"
    source.write_text("\n".join([record("30B29", "1", "200"), record("30%29", "80001", "")]), encoding="utf-8")
    output = tmp_path / "out.py"
    result = CliRunner().invoke(app, ["import-tax-tables", "--year", "2027", "--input", str(source), "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert "Parsed 1 tables (29), 2 rows total (1 percent rows)" in result.output
    namespace: dict[str, Any] = {}
    exec(output.read_text(encoding="utf-8"), namespace)
    assert namespace["FALLBACK_TAX_TABLES"] == {2027: {29: ((1, 200, 100, 200, 300, 400, 500, 600, 0), (80001, 0, 100, 200, 300, 400, 500, 600, 1))}}
    assert namespace["FALLBACK_TAX_TABLE_YEARS"] == frozenset({2027})

  def test_the_command_refuses_a_missing_year_or_input(self, tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["import-tax-tables"])
    assert (result.exit_code, "Missing --year argument" in result.output) == (1, True)
    result = CliRunner().invoke(app, ["import-tax-tables", "--year", "2026", "--input", str(tmp_path / "nope.txt"), "--output", str(tmp_path / "o.py")])
    assert result.exit_code == 1
    assert not (tmp_path / "o.py").exists()


# ── recalculate-draft-run ─────────────────────────────────────────────────────────────────────────────────────────

C = "11111111-1111-4111-8111-111111111111"
R = "22222222-2222-4222-8222-222222222222"
