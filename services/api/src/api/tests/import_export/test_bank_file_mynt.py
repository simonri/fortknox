"""Mynt's card export in the shapes Mynt hands out (port of src/lib/import/bank-file/__tests__/mynt.test.ts): the CSV of a
report downloaded under Bokföring & Export, the same report as an Excel file, and the older export whose first column is
Date. Synthetic rows only."""

import csv
import io
from decimal import Decimal
from typing import Any

from api.sie.bank_file import formats
from api.sie.bank_file.formats.lansforsakringar import LANSFORSAKRINGAR_FORMAT
from api.sie.bank_file.formats.mynt import MYNT_FORMAT
from api.sie.bank_file.parser import parse_bank_file, unread_rows
from api.sie.bank_file.workbook import decode_bank_file
from api.tests.import_export.workbooks import xlsx

HEADER = [
  *("Transaction date", "Settlement date", "Amount", "Currency", "Original amount", "Original currency", "VAT amount", "VAT rate", "Reverse VAT"),
  *("Description", "Account", "Category", "Comment", "Filename", "Settlement status", "Person", "Team", "Card number", "Card name"),
  *("Accounting status", "Cost center", "Project", "Type", "VAT code", "Cost center ID", "Export date override"),
]
CARD = {
  "Currency": "SEK",
  "VAT rate": "25%",
  "Reverse VAT": "No",
  "Account": "5410",
  "Category": "Förbrukningsinventarier",
  "Settlement status": "Settled",
  "Person": "Test Person",
  "Card number": "**** 4190",
  "Card name": "Testkort",
  "Accounting status": "Ready",
}


def _row(date: str, amount: str, description: str, *, settled: str | None = None, **cells: str) -> str:
  named = {name.replace("_", " ").capitalize(): cell for name, cell in cells.items()}
  row = CARD | {"Transaction date": date, "Settlement date": date if settled is None else settled, "Amount": amount, "Description": description} | named
  assert set(row) <= set(HEADER)
  out = io.StringIO()
  csv.writer(out, lineterminator="").writerow([row.get(name, "") for name in HEADER])
  return out.getvalue()


def _csv(*rows: str) -> str:
  return "\n".join([",".join(HEADER), *rows])


CSV = _csv(
  _row("2026-10-02", "-436.65", "Kafé Test, Stockholm", comment="Fika med kund"),
  _row("2026-10-05", "-1129.04", "Testhotell Berlin", settled="2026-10-07", original_amount="-99.00", original_currency="EUR"),
  _row("2026-10-09", "120.00", "Kafé Test, Stockholm", comment="Återbetalning"),
  _row("2026-10-10", "5000", "", category="Top up"),
).replace("\n", "\r\n")
LUNAR = 'Date,Time,Title,Amount,Balance\n2026-10-02,10:00,Test,"-10,00","100,00"'


def _detected(content: str, filename: str = "rapport.csv") -> str | None:
  found = formats.detect_file_format(content, filename)
  return found.id if found else None


def _rows(content: str, filename: str = "rapport.csv") -> list[tuple[Any, ...]]:
  result = parse_bank_file(content, filename)
  assert result["format"] == "mynt"
  return [(tx["date"], tx["description"], tx["amount"], tx["currency"]) for tx in result["transactions"]]


class TestCsv:
  def test_is_recognized_without_a_column_mapping(self) -> None:
    assert _detected(CSV) == "mynt"

  def test_is_recognized_ahead_of_lansforsakringar_which_would_read_the_original_amount(self) -> None:
    # Two dates first and an amount in the fifth column: what a header-less Länsförsäkringar row looks like.
    assert LANSFORSAKRINGAR_FORMAT.detect(CSV, "rapport.csv")
    assert Decimal(-99) in [tx["amount"] for tx in LANSFORSAKRINGAR_FORMAT.parse(CSV)["transactions"]]
    assert _detected(CSV) == "mynt"

  def test_reads_each_row_on_its_purchase_day_in_the_account_currency_signed_from_the_account(self) -> None:
    result = parse_bank_file(CSV, "rapport.csv")
    assert result["issues"] == []
    assert _rows(CSV) == [
      ("2026-10-02", "Kafé Test, Stockholm - Fika med kund", Decimal("-436.65"), "SEK"),
      ("2026-10-05", "Testhotell Berlin - 99,00 EUR", Decimal("-1129.04"), "SEK"),
      ("2026-10-09", "Kafé Test, Stockholm - Återbetalning", Decimal(120), "SEK"),
      ("2026-10-10", "Top up", Decimal(5000), "SEK"),
    ]
    assert [tx.get("counterparty") for tx in result["transactions"]] == ["Kafé Test, Stockholm", "Testhotell Berlin", "Kafé Test, Stockholm", None]
    assert (result["date_from"], result["date_to"]) == ("2026-10-02", "2026-10-10")
    assert result["stats"] == {"total_rows": 4, "parsed_rows": 4, "skipped_rows": 0, "total_income": 5120, "total_expenses": Decimal("-1565.69")}

  def test_keeps_a_comment_that_runs_over_two_lines_inside_its_row(self) -> None:
    content = _csv(_row("2026-10-02", "-89.00", "Bokhandeln Test", comment="Pärmar\noch pennor"), _row("2026-10-03", "-45.50", "Parkering Test"))
    assert parse_bank_file(content, "rapport.csv")["issues"] == []
    assert _rows(content) == [
      ("2026-10-02", "Bokhandeln Test - Pärmar och pennor", Decimal(-89), "SEK"),
      ("2026-10-03", "Parkering Test", Decimal("-45.5"), "SEK"),
    ]

  def test_reads_a_copy_saved_by_a_swedish_spreadsheet(self) -> None:
    rest = "SEK;;;;25%;No;Kafé Test;5410;Fika;;;Settled;Test Person;;**** 4190;Testkort;Ready;;;;;;"
    content = "\n".join([";".join(HEADER), f"2026-10-02;2026-10-02;-436,65;{rest}", f"2026-10-09;2026-10-09;1 120,00;{rest}"])
    assert _detected(content) == "mynt"
    assert _rows(content) == [("2026-10-02", "Kafé Test", Decimal("-436.65"), "SEK"), ("2026-10-09", "Kafé Test", Decimal(1120), "SEK")]

  def test_reads_the_older_export_whose_first_column_is_date(self) -> None:
    older = (
      "Date,Amount,Currency,Original amount,Original currency,VAT amount,VAT rate,Reverse VAT,Description,Account,Category,Comment,Filename,"
      + "Settlement status,Person,Team,Card number,Card name,Accounting status\r\n"
      + "2025-03-14,-249.00,SEK,,,49.80,25%,No,Kontorsvaror Test,6110,Kontor,,kvitto.pdf,Settled,Test Person,,**** 4190,Testkort,Exported"
    )
    assert _detected(older) == "mynt"
    assert _rows(older) == [("2025-03-14", "Kontorsvaror Test", Decimal(-249), "SEK")]

  def test_takes_the_settlement_date_only_when_the_transaction_date_is_empty(self) -> None:
    assert _rows(_csv(_row("", "-10.00", "Avgift Test", settled="2026-10-08"))) == [("2026-10-08", "Avgift Test", Decimal(-10), "SEK")]

  def test_writes_a_foreign_amount_over_a_thousand_with_a_plain_space(self) -> None:
    content = _csv(_row("2026-10-05", "-13450.20", "Konferens Test", original_amount="-1234.50", original_currency="USD"))
    assert _rows(content) == [("2026-10-05", "Konferens Test - 1 234,50 USD", Decimal("-13450.2"), "SEK")]

  def test_numbers_a_row_it_cannot_read_as_the_file_does_below_a_title_row(self) -> None:
    content = "Mynt rapport oktober 2026\n" + _csv(_row("igår", "-10.00", "Test"))
    assert parse_bank_file(content, "rapport.csv")["issues"] == [{"row": 3, "message": "Ogiltigt datum: igår", "severity": "warning"}]

  def test_keeps_the_account_currency_of_a_euro_account(self) -> None:
    content = _csv(_row("2026-10-02", "-12.50", "Café Test Paris", currency="EUR"))
    assert _rows(content) == [("2026-10-02", "Café Test Paris", Decimal("-12.5"), "EUR")]


class TestExcel:
  def test_is_recognized_and_read_with_the_amounts_the_sheet_holds_below_a_title_row(self) -> None:
    card = ["", "", "Settled", "Test Person", "", "**** 4190", "Testkort", "Ready"]
    book = xlsx(
      [
        ["Mynt rapport oktober 2026"],
        HEADER,
        ["2026-10-02", "2026-10-02", -436.65, "SEK", "", "", 0, "25%", "No", "Kafé Test", "5410", "Fika", *card],
        ["2026-10-05", "2026-10-07", -1129.04, "SEK", -99, "EUR", 0, "", "No", "Testhotell Berlin", "5800", "Resor", *card],
      ],
      "Report",
    )
    content, workbook = decode_bank_file(book, "rapport.xlsx")
    assert workbook
    assert _detected(content, "rapport.xlsx") == "mynt"
    assert _rows(content, "rapport.xlsx") == [
      ("2026-10-02", "Kafé Test", Decimal("-436.65"), "SEK"),
      ("2026-10-05", "Testhotell Berlin - 99,00 EUR", Decimal("-1129.04"), "SEK"),
    ]


class TestWhatIsNotImported:
  def test_refuses_a_file_that_stops_inside_a_quoted_field(self) -> None:
    cut = _csv(_row("2026-10-02", "-10.00", "Test")) + '\n2026-10-03,2026-10-03,-20.00,SEK,,,,,No,"Butik Test'
    result = parse_bank_file(cut, "rapport.csv")
    assert (result["format"], result["transactions"]) == ("mynt", [])
    [issue] = result["issues"]
    assert (issue["row"], issue["severity"]) == (0, "error")

  def test_names_a_row_it_cannot_read_and_leaves_a_zero_row_out_without_calling_it_unread(self) -> None:
    content = _csv(
      _row("2026-13-40", "-10.00", "Fel datum"),
      _row("2026-10-03", "abc", "Fel belopp"),
      _row("2026-10-04", "0.00", "Kortkontroll"),
      _row("2026-10-05", "-30.00", "Butik Test"),
    )
    result = parse_bank_file(content, "rapport.csv")
    assert _rows(content) == [("2026-10-05", "Butik Test", Decimal(-30), "SEK")]
    assert [issue["row"] for issue in unread_rows(result)] == [2, 3]
    assert [issue["severity"] for issue in result["issues"] if issue["row"] == 4] == ["info"]
    stats = result["stats"]
    assert (stats["total_rows"], stats["parsed_rows"], stats["skipped_rows"]) == (4, 1, 3)

  def test_answers_a_file_chosen_as_mynt_that_is_not_one_with_the_columns_it_has(self) -> None:
    assert parse_bank_file(LUNAR, "fil.csv", "mynt")["format"] == "lunar"
    refused = parse_bank_file("Datum,Text,Summa\n2026-10-02,Test,-10", "fil.csv", "mynt")
    assert refused["transactions"] == []
    columns = refused.get("unrecognized_columns")
    assert columns is not None
    assert (columns["found"], columns["expected"]["date"]) == (["Datum", "Text", "Summa"], ["Transaction date", "Date"])

  def test_does_not_claim_another_export_that_also_has_date_amount_currency_and_description(self) -> None:
    wise = "TransferWise ID,Date,Amount,Currency,Description,Running Balance,Total fees\nTRANSFER-1,02-10-2026,-10.00,SEK,Test,90.00,0.00"
    assert not MYNT_FORMAT.detect(wise, "statement.csv")
    assert not MYNT_FORMAT.detect(LUNAR, "lunar.csv")
