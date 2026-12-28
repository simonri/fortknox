"""Port of src/lib/reports/__tests__/xlsx-export.test.ts: the workbook builder and the names of the downloads. The cells, formats,
widths and CSV texts are compared with Node in parity/reports/test_parity_reports.py (TestFiles)."""

import asyncio
import io
import zipfile
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from api.reports.xlsx_export import (
  currency_column,
  date_column,
  decimal_column,
  integer_column,
  percent_column,
  report_to_workbook,
  slugify_company_name,
  text_column,
  xlsx_filename,
)
from openpyxl import Workbook, load_workbook


def sheet_spec(name: str, columns: list[dict[str, Any]], rows: Sequence[Sequence[Any]]) -> dict[str, Any]:
  return {"name": name, "columns": columns, "rows": rows, "map_row": lambda row: row}


def build(*sheets: dict[str, Any]) -> bytes:
  return asyncio.run(report_to_workbook(sheets))


def read(content: bytes) -> Workbook:
  return load_workbook(io.BytesIO(content))


class TestReportToWorkbook:
  def test_a_sheet_with_a_header_row_and_body_cells(self) -> None:
    spec = {
      "name": "Test",
      "columns": [text_column("Konto"), currency_column("Belopp")],
      "rows": [{"account": "1930", "amount": Decimal("1500.5")}, {"account": "2440", "amount": Decimal("-750.25")}],
      "map_row": lambda r: [r["account"], r["amount"]],
    }
    book = read(build(spec))
    assert book.sheetnames == ["Test"]
    assert list(book["Test"].values) == [("Konto", "Belopp"), ("1930", 1500.5), ("2440", -750.25)]
    assert book["Test"].freeze_panes == "A2"

  def test_the_currency_format_of_a_currency_column(self) -> None:
    sheet = read(build(sheet_spec("Currency", [text_column("Name"), currency_column("Total")], [["Foo", Decimal("1234.56")]])))["Currency"]
    assert sheet["B2"].number_format == '#,##0.00 " kr"'
    assert sheet["A2"].number_format != '#,##0.00 " kr"'
    assert sheet["B1"].number_format != '#,##0.00 " kr"'

  def test_a_decimal_column_has_no_suffix(self) -> None:
    sheet = read(build(sheet_spec("Decimal", [text_column("Name"), decimal_column("Pris")], [["Foo", Decimal("1234.56")]])))["Decimal"]
    assert sheet["B2"].number_format == "#,##0.00"
    assert sheet["B2"].value == 1234.56

  def test_the_date_format_of_a_date_column(self) -> None:
    sheet = read(build(sheet_spec("Dates", [date_column("Datum")], [[datetime(2026, 3, 15)]])))["Dates"]
    assert sheet["A2"].number_format == "yyyy-mm-dd"
    assert sheet["A2"].is_date
    assert sheet["A2"].value == datetime(2026, 3, 15)

  def test_the_integer_and_percent_formats(self) -> None:
    sheet = read(build(sheet_spec("Numeric", [integer_column("Antal"), percent_column("Andel")], [[42, Decimal("0.255")]])))["Numeric"]
    assert (sheet["A2"].number_format, sheet["B2"].number_format) == ("#,##0", "0.00%")
    assert (sheet["A2"].value, sheet["B2"].value) == (42, 0.255)

  def test_several_sheets_each_with_columns_of_its_own(self) -> None:
    book = read(
      build(
        sheet_spec("Saldo", [text_column("Konto"), currency_column("Belopp")], [["1930", 100]]),
        sheet_spec("Period", [date_column("Datum"), integer_column("Antal")], [[datetime(2026, 1, 15), 5]]),
      )
    )
    assert book.sheetnames == ["Saldo", "Period"]
    assert book["Saldo"]["B1"].value == "Belopp"
    assert book["Period"]["A1"].value == "Datum"
    assert book["Period"]["A2"].number_format == "yyyy-mm-dd"

  def test_no_rows_leave_the_header_alone(self) -> None:
    spec = {"name": "Empty", "columns": [text_column("Konto"), currency_column("Belopp")], "rows": [], "map_row": lambda _: ["unused", 0]}
    assert list(read(build(spec))["Empty"].values) == [("Konto", "Belopp")]

  def test_a_sheet_name_is_cut_at_excels_31_characters(self) -> None:
    assert read(build(sheet_spec("A" * 40, [text_column("x")], []))).sheetnames == ["A" * 31]

  def test_a_missing_value_is_a_blank_cell(self) -> None:
    content = build(sheet_spec("Sparse", [text_column("A"), text_column("B")], [["x", None]]))
    assert list(read(content)["Sparse"].values) == [("A", "B"), ("x", None)]
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
      assert b'r="B2"' not in archive.read("xl/worksheets/sheet1.xml")

  def test_a_row_that_does_not_match_the_columns_is_refused(self) -> None:
    with pytest.raises(ValueError, match="row length 1 does not match column count 2"):
      build(sheet_spec("Bad", [text_column("A"), text_column("B")], [["only one"]]))

  def test_no_sheets_are_refused(self) -> None:
    with pytest.raises(ValueError, match="at least one sheet"):
      build()

  def test_every_part_of_the_file_is_deflated(self) -> None:
    columns = [text_column("Konto"), text_column("Beskrivning"), currency_column("Belopp")]
    content = build(sheet_spec("Huvudbok", columns, [["1930", f"Kundinbetalning {n}", n] for n in range(2000)]))

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
      entries = {entry.filename: entry for entry in archive.infolist()}
    assert [name for name, entry in entries.items() if entry.compress_type != zipfile.ZIP_DEFLATED] == []
    part = entries["xl/worksheets/sheet1.xml"]
    assert part.compress_size < part.file_size / 2

    sheet = read(content)["Huvudbok"]
    assert (sheet["B2"].value, sheet["B2001"].value, sheet["C2001"].value) == ("Kundinbetalning 0", "Kundinbetalning 1999", 1999)


class TestSlugifyCompanyName:
  def test_lower_case_and_dashes(self) -> None:
    assert slugify_company_name("Acme Bookkeeping AB") == "acme-bookkeeping-ab"

  def test_swedish_characters(self) -> None:
    assert slugify_company_name("Räksmörgås & Co") == "raksmorgas-co"

  @pytest.mark.parametrize("name", ["", "!!!"])
  def test_foretag_when_nothing_is_left(self, name: str) -> None:
    assert slugify_company_name(name) == "foretag"

  def test_repeated_separators_collapse(self) -> None:
    assert slugify_company_name("Foo   Bar___Baz") == "foo-bar-baz"


class TestXlsxFilename:
  def test_slug_company_and_compact_period(self) -> None:
    assert xlsx_filename("trial-balance", "Acme AB", "2026-03-31") == "trial-balance-acme-ab-20260331.xlsx"

  def test_no_period(self) -> None:
    assert xlsx_filename("kpi", "Test", "") == "kpi-test.xlsx"

  def test_a_swedish_company_name(self) -> None:
    assert xlsx_filename("vat-declaration", "Räk AB", "2026-12-31") == "vat-declaration-rak-ab-20261231.xlsx"
