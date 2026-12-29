"""Lunar's CSV (port of src/lib/import/bank-file/formats/lunar.ts), in the app's language: Date, Time, Title, Amount,
Balance, Transaction ID, or Datum, Tid, Titel, Belopp, Balans, Transaktions-ID; older files have Text for Title. Decimal
commas, and commas between the columns, or semicolons or tabs in a copy a spreadsheet saved (#1671)."""

from collections.abc import Sequence

from api.common.zod import js_trim
from api.sie.bank_file.columns import empty_parse_result, parse_csv_line
from api.sie.bank_file.csv_rows import BankColumns, filled_lines, first_line, header_labels, parse_result, read_bank_row, row_cells, split_reads
from api.sie.bank_file.types import BankFileFormat, BankFileParseResult

_NAME = "Lunar"
_DATE = ("date", "datum")
_DESCRIPTION = ("title", "titel", "text")  # In order of preference
_AMOUNT = ("amount", "belopp")
_BALANCE = ("balance", "balans")


def _sniff_delimiter(header: str) -> str:
  return max((",", ";", "\t"), key=lambda delimiter: len(parse_csv_line(header, delimiter)))


def _headers(line: str) -> list[str]:
  return header_labels(parse_csv_line(line, _sniff_delimiter(line)))


def _column(headers: Sequence[str], labels: Sequence[str]) -> int | None:
  return next((headers.index(label) for label in labels if label in headers), None)


def _detect(content: str, _filename: str) -> bool:
  headers = _headers(first_line(content))
  return all(_column(headers, labels) is not None for labels in (_DATE, _DESCRIPTION, _AMOUNT, _BALANCE))


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  header = lines[0] if lines else ""
  delimiter, headers = _sniff_delimiter(header), _headers(header)
  date, amount = _column(headers, _DATE), _column(headers, _AMOUNT)
  if date is None or amount is None:
    message = "Could not identify required columns (date, amount)"
    return empty_parse_result("lunar", _NAME, {"row": 1, "message": message, "severity": "error"})
  columns = BankColumns(date=date, amount=amount, description=_column(headers, _DESCRIPTION), balance=_column(headers, _BALANCE))
  transactions, issues = split_reads(read_bank_row(row_cells(line, delimiter), columns, row, js_trim(line)) for row, line in enumerate(lines[1:], 2))
  return parse_result("lunar", _NAME, transactions, issues, total_rows=len(lines) - 1, skipped_rows=len(issues))


LUNAR_FORMAT = BankFileFormat(
  id="lunar",
  name=_NAME,
  description="Lunar CSV (comma-delimited, English or Swedish headers)",
  file_extensions=(".csv", ".txt"),
  detect=_detect,
  parse=_parse,
)
