"""Excel kontoutdrag as bank files (crm#1236; port of src/lib/import/bank-file/__tests__/workbook.test.ts). The .xls is
the TS test's own month statement, written by SheetJS 0.20.3 (openpyxl writes no BIFF8). Synthetic rows only."""

from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from api.sie.bank_file import formats
from api.sie.bank_file.parser import parse_bank_file
from api.sie.bank_file.workbook import decode_bank_file, is_workbook_file, workbook_to_text
from api.tests.import_export.workbooks import xlsx
from openpyxl import Workbook

# The month as a heading row above the column header, as the bank lays it out.
MONTH_STATEMENT = [
  ["Kontoutdrag oktober 2025"],
  [],
  ["Bokföringsdag", "Transaktionsdag", "Transaktionstyp", "Meddelande", "Belopp", "Saldo"],
  [date(2025, 10, 3), date(2025, 10, 1), "Kortköp", "ICA NÄRA TESTBY", -1234.5, 18765.5],
  [date(2025, 10, 6), date(2025, 10, 6), "Insättning", "Kund AB faktura 1001", 25000, 43765.5],
  [date(2025, 10, 15), date(2025, 10, 15), "Bankgirobetalning", "Leverantör AB", -500, 43265.5],
]
MONTH_XLSX = xlsx(MONTH_STATEMENT, "Kontoutdrag")
MONTH_XLS = (Path(__file__).parent.parent / "fixtures" / "workbooks" / "month_statement.xls").read_bytes()
BOTH = pytest.mark.parametrize(("data", "extension"), [(MONTH_XLS, "xls"), (MONTH_XLSX, "xlsx")], ids=["biff8", "xlsx"])


class TestIsWorkbookFile:
  def test_reads_binary_excel_content_as_a_workbook_whatever_its_name(self) -> None:
    assert is_workbook_file(MONTH_XLS, "export.xls")
    assert is_workbook_file(MONTH_XLSX, "export.xlsx")
    assert is_workbook_file(MONTH_XLSX, "export.csv")

  def test_reads_an_html_table_named_xls_as_a_workbook(self) -> None:
    assert is_workbook_file(b"<html><table><tr><td>a</td></tr></table></html>", "konto.xls")

  def test_keeps_text_as_text_even_a_text_file_named_xls(self) -> None:
    assert not is_workbook_file(b"Datum;Text;Belopp\n", "konto.csv")
    assert not is_workbook_file(b"Datum\tText\tBelopp\n", "konto.xls")


class TestWorkbookToText:
  @BOTH
  def test_writes_a_sheet_as_semicolon_text_with_iso_dates_and_decimal_commas(self, data: bytes, extension: str) -> None:
    lines = workbook_to_text(data, f"oktober.{extension}").split("\n")
    assert lines[:3] == [
      "Kontoutdrag oktober 2025",
      "Bokföringsdag;Transaktionsdag;Transaktionstyp;Meddelande;Belopp;Saldo",
      "2025-10-03;2025-10-01;Kortköp;ICA NÄRA TESTBY;-1234,5;18765,5",
    ]
    assert len(lines) == 5  # The empty spreadsheet row is dropped

  def test_reads_a_date_in_excels_default_short_format_as_the_date(self) -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["Bokföringsdag", "Transaktionsdag", "Text", "Belopp"])
    sheet.append([date(2025, 10, 3), date(2025, 10, 2), "SPOTIFY", -99])
    for cell in sheet[2][:2]:
      cell.number_format = "mm-dd-yy"  # openpyxl's name for the built-in format 14, m/d/yy
    out = BytesIO()
    book.save(out)
    assert workbook_to_text(out.getvalue(), "kontoutdrag.xlsx").split("\n")[1] == "2025-10-03;2025-10-02;SPOTIFY;-99"

  def test_quotes_a_cell_holding_a_semicolon_and_flattens_line_breaks(self) -> None:
    rows = [["Bokföringsdag", "Transaktionsdag", "Text", "Belopp"], [date(2025, 10, 3), date(2025, 10, 3), "Faktura 12; rad\nett", -10]]
    assert workbook_to_text(xlsx(rows), "k.xlsx").split("\n")[1] == '2025-10-03;2025-10-03;"Faktura 12; rad ett";-10'

  def test_reads_a_windows_1252_html_table_saved_as_xls_keeping_its_text_as_written(self) -> None:
    html = (
      '<html><head><meta charset="windows-1252"></head><body><table>'
      + "<tr><td>Kontoutdrag oktober 2025</td></tr>"
      + "<tr><td>Bokföringsdag</td><td>Transaktionsdag</td><td>Meddelande</td><td>Belopp</td></tr>"
      + "<tr><td>2025-10-03</td><td>2025-10-01</td><td>Café Åkerö</td><td>-1 234,50</td></tr>"
      + "</table></body></html>"
    )
    assert workbook_to_text(html.encode("windows-1252"), "oktober.xls").split("\n")[1:3] == [
      "Bokföringsdag;Transaktionsdag;Meddelande;Belopp",
      "2025-10-03;2025-10-01;Café Åkerö;-1 234,50",
    ]


class TestIntoTheLansforsakringarParser:
  @BOTH
  def test_imports_the_monthly_kontoutdrag_with_its_month_heading(self, data: bytes, extension: str) -> None:
    filename = f"Kontoutdrag 2025-10.{extension}"
    content, workbook = decode_bank_file(data, filename)
    assert workbook
    found = formats.detect_file_format(content, filename)
    assert found is not None
    assert found.id == "lansforsakringar"

    result = parse_bank_file(content, filename)
    assert (result["format"], result["issues"]) == ("lansforsakringar", [])
    assert [(tx["date"], tx["description"], tx["amount"], tx.get("balance")) for tx in result["transactions"]] == [
      # The booking date (Bokföringsdag), not the card swipe date.
      ("2025-10-03", "ICA NÄRA TESTBY", Decimal("-1234.5"), Decimal("18765.5")),
      ("2025-10-06", "Kund AB faktura 1001", Decimal(25000), Decimal("43765.5")),
      ("2025-10-15", "Leverantör AB", Decimal(-500), Decimal("43265.5")),
    ]
    assert (result["date_from"], result["date_to"]) == ("2025-10-03", "2025-10-15")

  def test_decodes_a_text_file_as_before(self) -> None:
    csv = '"Datum";"Bokföringsdag";"Typ";"Text";"Belopp"\n"2024-01-15";"2024-01-15";"Kortköp";"SPOTIFY";"-99,00"'
    content, workbook = decode_bank_file(csv.encode(), "lf.csv")
    assert not workbook
    assert len(parse_bank_file(content, "lf.csv")["transactions"]) == 1
