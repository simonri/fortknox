"""Handelsbanken's Excel export of account transactions (port of src/lib/import/bank-file/__tests__/handelsbanken-xlsx.
test.ts): a zip from a streaming writer, whose stored entries give their sizes after the data. SheetJS could not open one
(500 BANK_FILE_PARSE_FAILED, 2026-11-16); Python's zipfile reads the central directory."""

from decimal import Decimal

import pytest
from api.sie.bank_file.formats.handelsbanken import HANDELSBANKEN_EXPECTED_COLUMNS, HANDELSBANKEN_FORMAT
from api.sie.bank_file.parser import parse_bank_file
from api.sie.bank_file.types import BankFileParseResult
from api.sie.bank_file.workbook import decode_bank_file
from api.sie.shared.workbook_reader import UnreadableWorkbookError
from api.tests.fixtures.streamed_xlsx import HANDELSBANKEN_XLSX_ROWS, XlsxCell, XlsxSheet, streamed_xlsx
from api.tests.import_export import parser_fakes

FILENAME = "Handelsbanken_Account_Transactions_2026-11-16.xlsx"

type Row = tuple[str, str, Decimal, Decimal | None]

EXPECTED_ROWS: list[Row] = [
  # The booking date, not the card swipe on the 14th; the Prel row between is left out.
  ("2026-11-16", "KORTKÖP CLAS OHLSON", Decimal("-199.5"), Decimal("10234.75")),
  ("2026-11-12", "INSÄTTNING KUND AB", Decimal(12500), Decimal("10434.25")),
  ("2026-11-03", "BG LEVERANTÖR AB", Decimal("-2065.75"), Decimal("-2065.75")),
]


@pytest.fixture(autouse=True)
def _ported_formats(monkeypatch: pytest.MonkeyPatch) -> None:
  parser_fakes.leave_stubs_out(monkeypatch)


def _text(sheet: XlsxSheet, *, descriptor_signature: bool = True, deflate: bool = False) -> str:
  content, workbook = decode_bank_file(streamed_xlsx(sheet, descriptor_signature=descriptor_signature, deflate=deflate), FILENAME)
  assert workbook
  return content


def _rows(result: BankFileParseResult) -> list[Row]:
  return [(tx["date"], tx["description"], tx["amount"], tx.get("balance")) for tx in result["transactions"]]


class TestStreamedZip:
  @pytest.mark.parametrize(("signature", "deflate"), [(True, False), (False, False), (True, True)])
  def test_reads_every_shape_a_streaming_writer_leaves(self, signature: bool, deflate: bool) -> None:
    content = _text(XlsxSheet(rows=HANDELSBANKEN_XLSX_ROWS), descriptor_signature=signature, deflate=deflate)
    assert content.split("\n") == [
      "Kontotransaktioner",
      "Kontonummer;6789 123 456 789",
      "Period;2026-11-01 - 2026-11-16",
      "Reskontradatum;Transaktionsdatum;Text;Belopp;Saldo",
      "2026-11-16;2026-11-14;KORTKÖP CLAS OHLSON;-199,5;10234,75",
      "2026-11-13;2026-11-13;Prel KORTKÖP ICA NÄRA;-89;10434,25",
      "2026-11-12;2026-11-12;INSÄTTNING KUND AB;12500;10434,25",
      "2026-11-03;2026-11-02;BG LEVERANTÖR AB;-2065,75;-2065,75",
    ]

  def test_refuses_a_workbook_cut_in_half(self) -> None:
    whole = streamed_xlsx(XlsxSheet(rows=HANDELSBANKEN_XLSX_ROWS))
    with pytest.raises(UnreadableWorkbookError):
      decode_bank_file(whole[: len(whole) // 2], FILENAME)


class TestIntoTheParser:
  def test_reads_booking_dates_signed_amounts_text_and_balance(self) -> None:
    content = _text(XlsxSheet(rows=HANDELSBANKEN_XLSX_ROWS))
    assert HANDELSBANKEN_FORMAT.detect(content, FILENAME)
    result = parse_bank_file(content, FILENAME)
    assert (result["format"], result["issues"], _rows(result)) == ("handelsbanken", [], EXPECTED_ROWS)
    assert (result["stats"]["skipped_rows"], result["date_from"], result["date_to"]) == (1, "2026-11-03", "2026-11-16")
    account = result.get("account")
    assert account is not None
    assert account["account_number"] == "6789 123 456 789"

  def test_reads_english_headers(self) -> None:
    rows: list[list[XlsxCell]] = [["Account transactions"], [], ["Ledger date", "Transaction date", "Text", "Amount", "Balance"], *HANDELSBANKEN_XLSX_ROWS[5:]]
    result = parse_bank_file(_text(XlsxSheet(rows=rows)), FILENAME)
    assert (result["format"], result["issues"], _rows(result)) == ("handelsbanken", [], EXPECTED_ROWS)

  def test_reads_a_card_account_with_no_saldo_and_the_table_one_column_in(self) -> None:
    rows: list[list[XlsxCell]] = [
      [None, "Kortkonto"],
      [],
      [None, "Reskontradatum", "Transaktionsdatum", "Text", "Belopp"],
      [None, {"date": "2026-11-16"}, {"date": "2026-11-14"}, "CLAS OHLSON", {"amount": Decimal("-199.5")}],
      [None, {"date": "2026-11-10"}, {"date": "2026-11-09"}, "INBETALNING", {"amount": 5000}],
    ]
    result = parse_bank_file(_text(XlsxSheet(rows=rows)), FILENAME)
    assert result["format"] == "handelsbanken"
    assert _rows(result) == [("2026-11-16", "CLAS OHLSON", Decimal("-199.5"), None), ("2026-11-10", "INBETALNING", Decimal(5000), None)]

  def test_reads_the_same_rows_whatever_the_cell_types(self) -> None:
    rows: list[list[XlsxCell]] = [
      ["Kontotransaktioner"],
      ["Reskontradatum", "Transaktionsdatum", "Text", "Belopp", "Saldo"],
      ["2026-11-16", "2026-11-14", "KORTKÖP CLAS OHLSON", "\u2212199,50", "10 234,75"],
      [{"date": "2026-11-12", "format": "short"}, {"date": "2026-11-12", "format": "short"}, "INSÄTTNING KUND AB", 12500, Decimal("10434.25")],
      [{"date": "2026-11-03"}, "2026-11-02", "BG LEVERANTÖR AB", Decimal("-2065.75"), {"amount": Decimal("-2065.75")}],
    ]
    result = parse_bank_file(_text(XlsxSheet(rows=rows)), FILENAME)
    assert (result["issues"], _rows(result)) == ([], EXPECTED_ROWS)

  def test_reads_past_merged_cells_and_styled_empty_rows(self) -> None:
    rows: list[list[XlsxCell]] = [
      ["Kontotransaktioner"],
      [],
      ["Reskontradatum", "Transaktionsdatum", "Text", None, "Belopp", "Saldo"],
      [{"date": "2026-11-16"}, {"date": "2026-11-14"}, "KORTKÖP CLAS OHLSON", None, {"amount": Decimal("-199.5")}, {"amount": Decimal("10234.75")}],
    ]
    content = _text(XlsxSheet(rows=rows, merges=["A1:F1", "C3:D3", "C4:D4"], trailing_empty_rows=40))
    assert len(content.split("\n")) == 3
    result = parse_bank_file(content, FILENAME)
    assert (result["issues"], _rows(result)) == ([], EXPECTED_ROWS[:1])

  def test_names_the_columns_of_a_workbook_it_cannot_read(self) -> None:
    content = _text(XlsxSheet(rows=[["Dag", "Vad", "Summa kronor"], ["3 nov", "ICA", -500]]))
    assert parse_bank_file(content, FILENAME)["format"] == "generic_csv"
    result = parse_bank_file(content, FILENAME, "handelsbanken")
    assert result["transactions"] == []
    assert result.get("unrecognized_columns") == {"found": ["Dag", "Vad", "Summa kronor"], "expected": HANDELSBANKEN_EXPECTED_COLUMNS}
    assert HANDELSBANKEN_EXPECTED_COLUMNS["date"] == ["Reskontradatum", "Transaktionsdatum", "Ledger date"]
