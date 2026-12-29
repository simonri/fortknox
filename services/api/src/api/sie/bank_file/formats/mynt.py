"""Mynt's card export, CSV or Excel (port of src/lib/import/bank-file/formats/mynt.ts): the report downloaded under
Bokföring & Export (Accounting & Export), one row per card transaction on the company's Mynt account.

The CSV has commas, a decimal point and YYYY-MM-DD dates. The Excel file arrives as semicolon text with a decimal comma
(api.sie.bank_file.workbook). The delimiter is sniffed from the header line and the decimal mark read from the amount
cells. Older exports name the first column Date and have no Settlement date or the columns after Accounting status.

Columns read:
  date          Transaction date (Date in older exports), the day of the purchase; Settlement date only when it is empty
  amount        Amount, in Currency: the account's side, a purchase or fee negative and a refund or top-up positive. The
                import wizard's card sign check still decides per file.
  description   Description (the merchant), then Comment, then Original amount and Original currency when the purchase was
                made in another currency. A row with no Description (a top-up) is named by its Category instead.
  counterparty  Description
Not read: the VAT and Account coding (a row is booked with its receipt), Filename (receipts arrive through the inbox),
Settlement status, Person, Team and the card columns.

Quoted fields may hold the delimiter or a line break (a Comment), so the rows are split as records, not lines. A header row
is looked for in the first lines, so a title row above it (an Excel heading) does not hide the export."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from api.common.csv_records import split_csv_records
from api.common.format import format_amount
from api.common.utils import to_single_line
from api.common.zod import js_trim
from api.money import DecimalMark, infer_decimal_mark, parse_swedish_amount
from api.sie.bank_file.columns import empty_parse_result, header_like_cells, normalize_header, sniff_delimiter, split_cells
from api.sie.bank_file.csv_rows import cell_at, filled_lines, parse_result, split_reads
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ExpectedColumns, ParsedBankTransaction
from api.sie.shared.encoding import prepare_content

_NAME = "Mynt"
_HEADER_SCAN_LINES = 10
"""How many lines a title row may push the header down."""

_DATE_HEADERS = ("transaction date", "date")
# Every export, old and new, carries these, and together they name no other bank's file.
_REQUIRED_HEADERS = ("amount", "currency", "original amount", "original currency", "description", "settlement status", "card number")

MYNT_EXPECTED_COLUMNS: ExpectedColumns = {
  "date": ["Transaction date", "Date"],
  "amount": ["Amount"],
  "optional": ["Currency", "Original amount", "Original currency", "Description", "Comment", "Settlement date"],
}

_CURRENCY = re.compile(r"[A-Z]{3}")
_TIME_SEPARATOR = re.compile(r"[ T]")


@dataclass(frozen=True, slots=True)
class _Header:
  line_index: int
  """Among the file's non-empty lines."""
  delimiter: str
  labels: list[str]
  date_label: str

  def cell(self, row: Sequence[str], label: str) -> str:
    return cell_at(row, self.labels.index(label) if label in self.labels else None) or ""


def _find_header(lines: Sequence[str]) -> _Header | None:
  for line_index, line in enumerate(lines[:_HEADER_SCAN_LINES]):
    delimiter = sniff_delimiter(line)
    labels = [normalize_header(cell) for cell in split_cells(line, delimiter)]
    date_label = next((label for label in _DATE_HEADERS if label in labels), None)
    if date_label and all(label in labels for label in _REQUIRED_HEADERS):
      return _Header(line_index, delimiter, labels, date_label)
  return None


def _detect(content: str, _filename: str) -> bool:
  return _find_header(filled_lines(content)) is not None


def _read_row(header: _Header, row: Sequence[str], row_number: int, mark: DecimalMark) -> ParsedBankTransaction | BankFileParseIssue:
  def left_out(message: str, severity: Literal["info", "warning"] = "warning") -> BankFileParseIssue:
    return {"row": row_number, "message": message, "severity": severity}

  date_cell = header.cell(row, header.date_label) or header.cell(row, "settlement date")
  # An Excel copy may carry a time after the day.
  date = normalize_date(_TIME_SEPARATOR.split(js_trim(date_cell), maxsplit=1)[0])
  amount_cell = header.cell(row, "amount")
  amount = parse_swedish_amount(amount_cell, mark)
  currency_cell = header.cell(row, "currency")
  currency = currency_cell.upper()

  if date is None:
    return left_out(f"Ogiltigt datum: {date_cell}")
  if amount is None:
    return left_out(f"Ogiltigt belopp: {amount_cell}")
  if not _CURRENCY.fullmatch(currency):
    return left_out(f"Saknar valuta: {currency_cell}")
  if amount == 0:
    # Nothing moved on the account: left out on purpose, not unread.
    return left_out("Belopp 0, hoppas över", "info")

  merchant, comment = header.cell(row, "description"), header.cell(row, "comment")
  parts = [merchant or header.cell(row, "category") or _NAME]
  if comment and comment not in parts[0]:
    parts.append(comment)
  original_currency = header.cell(row, "original currency").upper()
  original_amount = parse_swedish_amount(header.cell(row, "original amount"), mark)
  if _CURRENCY.fullmatch(original_currency) and original_currency != currency and original_amount:
    # format_amount groups thousands with a no-break space: plain text here.
    parts.append(f"{to_single_line(format_amount(abs(original_amount)))} {original_currency}")

  return {
    "date": date,
    "description": " - ".join(parts),
    "amount": amount,
    "currency": currency,
    "balance": None,
    "reference": None,
    "counterparty": merchant or None,
    "raw_line": header.delimiter.join(row),
  }


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  header = _find_header(lines)
  if header is None:
    return empty_parse_result(
      "mynt",
      _NAME,
      {"row": 1, "message": "Kunde inte hitta Mynts kolumner (Transaction date, Amount, Currency, Description)", "severity": "error"},
      {"found": header_like_cells(prepare_content(content)), "expected": MYNT_EXPECTED_COLUMNS},
    )

  split = split_csv_records("\n".join(lines[header.line_index :]), header.delimiter)
  if split.unterminated:
    # The download was cut, and the rows after the cut are not in it. Importing the rest would leave a hole nobody sees.
    message = "Filen slutar mitt i ett fält, så nedladdningen från Mynt blev avbruten. Inget importerades. Ladda ner rapporten igen."
    return empty_parse_result("mynt", _NAME, {"row": 0, "message": message, "severity": "error"})

  rows = [[to_single_line(cell) for cell in record] for record in split.records[1:]]
  # One decimal mark for the file. A CSV that proves none (whole amounts only) writes a point, the Excel text a comma.
  amount_cells = [header.cell(row, label) for row in rows for label in ("amount", "original amount")]
  mark = infer_decimal_mark(amount_cells) or ("." if header.delimiter == "," else ",")
  # Numbered as the file's lines: any title rows, the header, then the data.
  reads = [_read_row(header, row, row_number, mark) for row_number, row in enumerate(rows, header.line_index + 2)]
  transactions, issues = split_reads(reads)
  return parse_result("mynt", _NAME, transactions, issues, total_rows=len(rows), skipped_rows=len(issues))


MYNT_FORMAT = BankFileFormat(
  id="mynt",
  name=_NAME,
  description="Mynt card export, CSV or Excel (Bokföring & Export report)",
  file_extensions=(".csv", ".xls", ".xlsx"),
  detect=_detect,
  parse=_parse,
)
