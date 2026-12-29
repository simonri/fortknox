"""Reading a budget file (port of src/lib/import/budget/__tests__/read-file.test.ts, 12 cases): SIE #PBUDGET rows and
spreadsheets in the long and the wide layout, as the file has them."""

from datetime import date
from decimal import Decimal
from io import BytesIO
from typing import Any

import pytest
from api.sie.budget_file import BudgetFileError, BudgetFileRow, parse_month_cell, parse_month_text, read_sie_budget, read_spreadsheet_budget
from api.sie.shared.workbook_reader import read_best_sheet_values
from openpyxl import Workbook


def row(account: str, month: str | None, calendar_month: str, amount: str | int, line: int, **dimensions: str) -> BudgetFileRow:
  return BudgetFileRow(account, month, calendar_month, {dim_no[1:]: code for dim_no, code in dimensions.items()}, Decimal(amount), line)


class TestMonth:
  @pytest.mark.parametrize(
    ("text", "month", "calendar_month"),
    [
      ("2027-01", "2027-01", "01"),
      ("202701", "2027-01", "01"),
      ("2027/3", "2027-03", "03"),
      ("2027-12-01", "2027-12", "12"),
      ("jan", None, "01"),
      ("Januari 2027", "2027-01", "01"),
      ("Mar-2027", "2027-03", "03"),
      ("okt", None, "10"),
      ("May", None, "05"),
    ],
  )
  def test_reads(self, text: str, month: str | None, calendar_month: str) -> None:
    assert parse_month_text(text) == (month, calendar_month)

  @pytest.mark.parametrize("text", ["", "Totalt", "2027", "20271", "2027-13", "Konto"])
  def test_is_not_a_month(self, text: str) -> None:
    assert parse_month_text(text) is None

  def test_reads_a_date_cells_serial_and_a_number_outside_the_serial_range_as_text(self) -> None:
    # 46388 is 2027-01-01 in Excel's calendar.
    assert parse_month_cell(46388) == ("2027-01", "01")
    assert parse_month_cell(202703) == ("2027-03", "03")


class TestSie:
  def test_reads_the_pbudget_rows_the_account_names_and_the_years(self) -> None:
    read = read_sie_budget(
      "\n".join(
        [
          "#SIETYP 4",
          "#RAR 0 20270101 20271231",
          '#KONTO 3010 "Försäljning"',
          '#PBUDGET 0 202701 3010 {6 "H1"} -1000',
          "#PBUDGET 0 202702 3010 {} -2000",
          "#PBUDGET 0 2027 3010 {} -3000",
        ]
      )
    )
    assert (read.format, read.account_names) == ("sie", {"3010": "Försäljning"})
    assert read.rows == [row("3010", "2027-01", "01", -1000, 4, _6="H1"), row("3010", "2027-02", "02", -2000, 5)]
    assert read.years == [{"year_index": 0, "start": "2027-01-01", "end": "2027-12-31"}]
    assert read.unreadable == [{"line": 6, "reason": "record"}]

  def test_refuses_a_sie_file_without_a_budget(self) -> None:
    with pytest.raises(BudgetFileError) as refused:
      read_sie_budget("#SIETYP 4\n#RAR 0 20270101 20271231\n")
    assert refused.value.code == "BUDGET_IMPORT_NO_BUDGET_IN_FILE"


def xlsx(rows: list[list[Any]], *, formats: dict[str, str] | None = None) -> bytes:
  book = Workbook()
  sheet = book.active
  assert sheet is not None
  for cells in rows:
    sheet.append(cells)
  for cell, number_format in (formats or {}).items():
    sheet[cell].number_format = number_format
  written = BytesIO()
  book.save(written)
  return written.getvalue()


class TestSpreadsheet:
  def test_reads_the_long_layout(self) -> None:
    read = read_spreadsheet_budget(
      [
        ["Budget 2027"],
        ["Konto", "Kontonamn", "Månad", "Belopp", "Dim", "Kod"],
        ["3010", "Försäljning", "2027-01", "100 000,00", "6", "H1"],
        ["5010", "Lokalhyra", "202702", "-12 500", "", ""],
        ["", "Summa", "", "87 500", "", ""],
        ["5010", "Lokalhyra", "feb", "1", "", ""],
        ["5010", "Lokalhyra", "2027-03", "tusen", "", ""],
        ["5010", "Lokalhyra", "2027-04", "0", "", ""],
      ]
    )
    assert read.format == "long"
    assert read.rows == [row("3010", "2027-01", "01", 100000, 3, _6="H1"), row("5010", "2027-02", "02", -12500, 4)]
    # A month without a year and an amount that is not a number are named, never read as zero.
    assert read.unreadable == [{"line": 6, "reason": "month"}, {"line": 7, "reason": "amount"}]
    assert read.account_names["5010"] == "Lokalhyra"

  def test_names_a_code_without_a_readable_dimension(self) -> None:
    """Added in the port."""
    header = ["Konto", "Månad", "Belopp", "Dim", "Kod"]
    read = read_spreadsheet_budget([header, ["5010", "2027-01", 5, "Dimension 6", "H1"], ["5010", "2027-01", 5, "", "H1"]])
    assert (read.rows, read.unreadable) == ([row("5010", "2027-01", "01", 5, 2, _6="H1")], [{"line": 3, "reason": "dimension"}])

  def test_reads_the_wide_layout_with_a_projekt_column(self) -> None:
    read = read_spreadsheet_budget(
      [
        ["Konto", "Projekt", "jan", "feb", "mar", "Totalt"],
        ["3010 Försäljning", "H2", "1000", "", "3000", "4000"],
        ["4010", "", "-500", "-500", "-500", "-1500"],
      ]
    )
    assert read.format == "wide"
    assert read.rows == [
      row("3010", None, "01", 1000, 2, _6="H2"),
      row("3010", None, "03", 3000, 2, _6="H2"),
      row("4010", None, "01", -500, 3),
      row("4010", None, "02", -500, 3),
      row("4010", None, "03", -500, 3),
    ]
    assert read.account_names["3010"] == "Försäljning"

  def test_tags_a_row_with_both_a_projekt_and_a_kostnadsstalle_column(self) -> None:
    read = read_spreadsheet_budget([["Konto", "Projekt", "Kostnadsställe", "Månad", "Belopp"], ["5010", "H1", "K1", "2027-01", "500"]])
    assert read.rows[0].dimensions == {"6": "H1", "1": "K1"}

  def test_reads_year_month_headers_in_the_wide_layout(self) -> None:
    read = read_spreadsheet_budget([["Kontonummer", "2027-07", "2027-08"], ["6110", "200", "300"]])
    assert [r.month for r in read.rows] == ["2027-07", "2027-08"]

  @pytest.mark.parametrize("header", [["Datum", "Text", "Belopp"], ["Konto", "Text"]])
  def test_refuses_a_sheet_without_a_konto_column_and_a_long_sheet_without_manad_and_belopp(self, header: list[str]) -> None:
    with pytest.raises(BudgetFileError) as refused:
      read_spreadsheet_budget([header])
    assert refused.value.code == "BUDGET_IMPORT_LAYOUT_UNKNOWN"

  def test_reads_a_real_xlsx_by_cell_value_not_its_formatted_text_and_a_semicolon_csv_as_written(self) -> None:
    # "#,##0" shows "12,000": read as text that is 12,00 kr.
    book = xlsx([["Konto", "Månad", "Belopp"], ["3010", "2027-01", -1000], ["5010", "2027-01", 12000]], formats={"C3": "#,##0"})
    from_xlsx = read_spreadsheet_budget(read_best_sheet_values(book, "budget.xlsx").rows)
    assert [(r.account, r.month, r.amount) for r in from_xlsx.rows] == [("3010", "2027-01", -1000), ("5010", "2027-01", 12000)]

    csv = 'Konto;Månad;Belopp\n5010;2027-02;"1 500,50"\n'.encode()
    assert read_spreadsheet_budget(read_best_sheet_values(csv, "budget.csv").rows).rows == [row("5010", "2027-02", "02", "1500.5", 2)]

  def test_reads_a_wide_xlsx_whose_month_headers_are_date_cells(self) -> None:
    read = read_spreadsheet_budget(read_best_sheet_values(xlsx([["Konto", date(2027, 1, 1), date(2027, 2, 1)], ["6110", 200, 300]]), "budget.xlsx").rows)
    assert read.format == "wide"
    assert [(r.month, r.amount) for r in read.rows] == [("2027-01", 200), ("2027-02", 300)]

  @pytest.mark.parametrize("cell", [True, False])
  @pytest.mark.parametrize("header", [["Konto", "Månad", "Belopp"], ["Konto", "2027-01", "2027-02"]])
  def test_refuses_the_whole_file_on_a_boolean_amount_cell(self, header: list[str], cell: bool) -> None:
    """Added in the port: parseAmountCell throws on a boolean, so no other row is imported."""
    sheet = xlsx([header, ["3010", "2027-01" if "Belopp" in header else 5, cell], ["3010", "2027-02" if "Belopp" in header else 5, 5]])
    with pytest.raises(TypeError):
      read_spreadsheet_budget(read_best_sheet_values(sheet, "budget.xlsx").rows)
