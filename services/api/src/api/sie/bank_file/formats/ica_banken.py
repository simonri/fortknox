"""ICA Banken's CSV (port of src/lib/import/bank-file/formats/ica-banken.ts): Datum;Text;Belopp;Saldo with decimal commas,
under some six rows about the account and the period. The rows above the header are what tells it from the other
semicolon exports."""

from api.common.zod import js_trim
from api.sie.bank_file.account_identity import preamble_account_identity
from api.sie.bank_file.columns import empty_parse_result
from api.sie.bank_file.csv_rows import BankColumns, filled_lines, parse_result, read_bank_row, unquoted
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction

_NAME = "ICA Banken"
_HEADER_SCAN_LIMIT = 10
_MIN_PREAMBLE_ROWS = 2


def _labels(line: str) -> list[str]:
  return [js_trim(cell) for cell in line.lower().replace('"', "").split(";")]


def _header_index(lines: list[str]) -> int | None:
  return next((i for i, line in enumerate(lines[:_HEADER_SCAN_LIMIT]) if {"datum", "belopp", "text"} <= set(_labels(line))), None)


def _detect(content: str, _filename: str) -> bool:
  header_idx = _header_index(filled_lines(content))
  return header_idx is not None and header_idx >= _MIN_PREAMBLE_ROWS


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  header_idx = _header_index(lines)
  if header_idx is None:
    return empty_parse_result("ica_banken", _NAME, {"row": 1, "message": "Could not find ICA Banken header row", "severity": "error"})

  headers = [js_trim(cell).lower().replace('"', "") for cell in lines[header_idx].split(";")]
  date, amount, description, balance = (headers.index(label) if label in headers else None for label in ("datum", "belopp", "text", "saldo"))
  if date is None or amount is None:
    message = "Could not identify required columns (datum, belopp)"
    return empty_parse_result("ica_banken", _NAME, {"row": header_idx + 1, "message": message, "severity": "error"})
  columns = BankColumns(date=date, amount=amount, description=description, balance=balance)
  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  for index, source in enumerate(lines[header_idx + 1 :], header_idx + 2):
    line = js_trim(source)
    read = read_bank_row(unquoted(line.split(";")), columns, index, line)
    if "severity" in read:
      issues.append(read)
    else:
      transactions.append(read)

  result = parse_result("ica_banken", _NAME, transactions, issues, total_rows=len(lines) - header_idx - 1, skipped_rows=len(issues))
  result["account"] = preamble_account_identity(lines, header_idx)
  return result


ICA_BANKEN_FORMAT = BankFileFormat(
  id="ica_banken",
  name=_NAME,
  description="ICA Banken CSV (semicolon-delimited, metadata rows before header)",
  file_extensions=(".csv", ".txt"),
  detect=_detect,
  parse=_parse,
)
