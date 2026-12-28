"""Handelsbanken's account history (port of src/lib/import/bank-file/formats/handelsbanken.ts): the CSV download and the
Excel export, which workbook.py reads into the same semicolon text. The header is Reskontradatum, Transaktionsdatum, Text,
Belopp, Saldo (none on a card account), or Ledger date, Transaction date, Text or Description, Amount, Balance; rows about
the account may precede it, and a quoted text may hold a semicolon."""

from collections.abc import Sequence

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.sie.bank_file.account_identity import preamble_account_identity
from api.sie.bank_file.columns import empty_parse_result, header_like_cells, parse_csv_line, unrecognized_columns_messages
from api.sie.bank_file.csv_rows import BankColumns, cell_at, filled_lines, parse_result, read_bank_row, row_cells
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ExpectedColumns, ParsedBankTransaction, UnrecognizedColumns
from api.sie.shared.encoding import prepare_content

_NAME = "Handelsbanken"
_HEADER_SCAN_LIMIT = 15

HANDELSBANKEN_EXPECTED_COLUMNS: ExpectedColumns = {
  "date": ["Reskontradatum", "Transaktionsdatum", "Ledger date"],
  "amount": ["Belopp", "Amount"],
  "optional": ["Text", "Saldo"],
}

_BOOKING_DATE = ("reskontradatum", "ledger date")
_TRANSACTION_DATE = ("transaktionsdatum", "transaction date")
_AMOUNT = ("belopp", "amount")
_BALANCE = ("saldo", "balance")
_BOKFORINGSDAG = js_re(r"bokf(ö|o)ringsda(g|tum)")


def _mentions(text: str, labels: Sequence[str]) -> bool:
  return any(label in text for label in labels)


def _is_header(line: str) -> bool:
  """isHandelsbankenHeader. A Bokföringsdag beside Transaktionsdatum and no Reskontradatum is Länsförsäkringar's
  (crm#1236), and Transaction date with Amount alone is any bank's, so an English header needs Ledger date."""
  lower = line.lower()
  if ";" not in lower:
    return False
  booked = _mentions(lower, _BOOKING_DATE)
  if not booked and _BOKFORINGSDAG.search(lower):
    return False
  return (booked or "transaktionsdatum" in lower) and _mentions(lower, _AMOUNT)


def _detect(content: str, _filename: str) -> bool:
  return any(map(_is_header, prepare_content(content).split("\n")[:_HEADER_SCAN_LIMIT]))


def _column(headers: Sequence[str], labels: Sequence[str]) -> int | None:
  return next((i for i, header in enumerate(headers) if _mentions(header, labels)), None)


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  header_idx = next((i for i, line in enumerate(lines[:_HEADER_SCAN_LIMIT]) if _is_header(line)), None)
  if header_idx is None:
    columns: UnrecognizedColumns = {"found": header_like_cells(prepare_content(content)), "expected": HANDELSBANKEN_EXPECTED_COLUMNS}
    message, _ = unrecognized_columns_messages(_NAME, columns)
    return empty_parse_result("handelsbanken", _NAME, {"row": 0, "message": message, "severity": "error"}, columns)

  headers = [js_trim(cell).lower().replace('"', "") for cell in parse_csv_line(lines[header_idx], ";")]
  # The booking date, not the card swipe's: the PSD2 feed keys the same account's rows on it, so a row dated on the swipe
  # escapes the dedup and is imported twice, and Saldo ties to it.
  date = _column(headers, _BOOKING_DATE)
  if date is None:
    date = _column(headers, _TRANSACTION_DATE)
  amount = _column(headers, _AMOUNT)
  if date is None or amount is None:
    return empty_parse_result("handelsbanken", _NAME, {"row": header_idx + 1, "message": "Could not identify required columns", "severity": "error"})
  description = next((i for i, h in enumerate(headers) if h in ("text", "description") or "beskrivning" in h), None)
  bank_columns = BankColumns(date=date, amount=amount, description=description, balance=_column(headers, _BALANCE))

  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  for index, source in enumerate(lines[header_idx + 1 :], header_idx + 2):
    cells = row_cells(source, ";")
    # Preliminary: the booked row comes in a later export.
    if (cell_at(cells, description) or "").lower().startswith("prel"):
      continue
    read = read_bank_row(cells, bank_columns, index, js_trim(source))
    if "severity" in read:
      issues.append(read)
    else:
      transactions.append(read)

  total_rows = len(lines) - header_idx - 1
  result = parse_result("handelsbanken", _NAME, transactions, issues, total_rows=total_rows, skipped_rows=total_rows - len(transactions))
  result["account"] = preamble_account_identity(lines, header_idx)
  return result


HANDELSBANKEN_FORMAT = BankFileFormat(
  id="handelsbanken",
  name=_NAME,
  description="Handelsbanken CSV or Excel export (Swedish or English headers)",
  file_extensions=(".csv", ".txt", ".xlsx"),
  detect=_detect,
  parse=_parse,
)
