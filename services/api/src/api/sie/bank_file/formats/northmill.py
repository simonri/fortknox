"""Northmill's kontoutdrag (port of src/lib/import/bank-file/formats/northmill.ts): five lines about the account, from
Kontonummer to Period, then Bokföringsdag,Beskrivning,Belopp,Saldo,Valuta with quoted decimal-comma amounts, whose minus
is U+2212."""

from collections.abc import Sequence

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import parse_swedish_amount
from api.sie.bank_file.account_identity import preamble_account_identity
from api.sie.bank_file.columns import empty_parse_result, parse_csv_line
from api.sie.bank_file.csv_rows import BankColumns, bank_row, cell_at, column_index, header_labels, missing_cells, parse_result, row_cells, split_reads
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction
from api.sie.shared.encoding import prepare_content

_NAME = "Northmill"
_ACCOUNT_LINE = js_re(r"^kontonummer\s*,", "i")
_DETECT_SCAN_LIMIT = 20


def _is_header(line: str) -> bool:
  lower = line.lower()
  return ";" not in lower and all(label in lower for label in ("bokföringsdag", "beskrivning", "belopp"))


def _detect(content: str, _filename: str) -> bool:
  lines = prepare_content(content).split("\n")
  first = next(filter(None, map(js_trim, lines)), "")
  return _ACCOUNT_LINE.search(first) is not None and any(map(_is_header, lines[:_DETECT_SCAN_LIMIT]))


def _read_row(cells: Sequence[str], columns: BankColumns, row: int, raw_line: str) -> ParsedBankTransaction | BankFileParseIssue:
  date, amount, balance = (cell_at(cells, index) for index in (columns.date, columns.amount, columns.balance))
  if missing := missing_cells(row, date, amount):
    return missing
  if normalize_date(date) is None:
    return {"row": row, "message": f"Ogiltigt datumformat: {date}", "severity": "warning"}
  return bank_row(
    row,
    raw_line,
    date=date,
    description=js_trim(cell_at(cells, columns.description) or "Unknown"),
    amount=parse_swedish_amount(amount),
    amount_text=amount,
    balance=parse_swedish_amount(balance) if balance else None,
    invalid=("Ogiltigt belopp", "Ogiltigt datumformat"),
  )


def _parse(content: str) -> BankFileParseResult:
  lines = prepare_content(content).split("\n")
  header_idx = column_index(lines, _is_header)
  if header_idx is None:
    message = "Kunde inte hitta rubrikraden (Bokföringsdag, Beskrivning, Belopp)."
    return empty_parse_result("northmill", _NAME, {"row": 0, "message": message, "severity": "error"})

  headers = header_labels(parse_csv_line(lines[header_idx], ","))
  date = column_index(headers, lambda h: "bokföringsdag" in h or "bokforingsdag" in h)
  description, amount, balance = (column_index(headers, lambda h, own=label: own in h) for label in ("beskrivning", "belopp", "saldo"))
  if date is None or description is None or amount is None:
    message = "Rubrikraden saknar nödvändiga kolumner (Bokföringsdag, Beskrivning, Belopp)."
    return empty_parse_result("northmill", _NAME, {"row": header_idx + 1, "message": message, "severity": "error"})

  columns = BankColumns(date=date, amount=amount, description=description, balance=balance)
  rows = [(row, js_trim(line)) for row, line in enumerate(lines[header_idx + 1 :], header_idx + 2)]
  transactions, issues = split_reads(_read_row(row_cells(line, ","), columns, row, line) for row, line in rows if line)
  # The empty lines count as rows here, unlike in the other banks' files.
  result = parse_result("northmill", _NAME, transactions, issues, total_rows=len(rows), skipped_rows=len(issues))
  result["account"] = preamble_account_identity(lines, header_idx)
  return result


NORTHMILL_FORMAT = BankFileFormat(
  id="northmill",
  name=_NAME,
  description="Northmill kontoutdrag (CSV med metadata-rader och Unicode-minus)",
  file_extensions=(".csv", ".txt"),
  detect=_detect,
  parse=_parse,
)
