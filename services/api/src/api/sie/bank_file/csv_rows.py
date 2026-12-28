"""What the banks' CSV parsers do alike (each file under src/lib/import/bank-file/formats/ spells it out): a line's cells,
a row read by its columns, and the result with its period and totals."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from api.common.zod import js_trim
from api.money import DecimalMark, js_round2, parse_swedish_amount
from api.sie.bank_file.columns import parse_csv_line
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import BankFileFormatId, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction
from api.sie.shared.encoding import prepare_content

_OUTER_QUOTE = re.compile(r'\A"|"\Z')


def filled_lines(content: str) -> list[str]:
  return [line for line in prepare_content(content).split("\n") if js_trim(line)]


def unquoted(cells: Sequence[str]) -> list[str]:
  return [_OUTER_QUOTE.sub("", js_trim(cell)) for cell in cells]


def row_cells(line: str, delimiter: str) -> list[str]:
  return unquoted(parse_csv_line(js_trim(line), delimiter))


def cell_at(cells: Sequence[str], index: int | None) -> str | None:
  return cells[index] if index is not None and index < len(cells) else None


def missing_cells(row: int, date: str | None, amount: str | None) -> BankFileParseIssue | None:
  missing = [name for name, cell in (("datum", date), ("belopp", amount)) if not cell]
  return {"row": row, "message": f"Saknar {' och '.join(missing)}", "severity": "warning"} if missing else None


@dataclass(frozen=True, slots=True)
class BankColumns:
  date: int
  amount: int
  description: int | None
  balance: int | None


def read_bank_row(
  cells: Sequence[str], columns: BankColumns, row: int, raw_line: str, mark: DecimalMark | None = None
) -> ParsedBankTransaction | BankFileParseIssue:
  """The row as a transaction in SEK, or the warning that says why it is none."""
  date, amount_text, balance = (cell_at(cells, index) for index in (columns.date, columns.amount, columns.balance))
  if missing := missing_cells(row, date, amount_text):
    return missing
  amount = parse_swedish_amount(amount_text, mark)
  if amount is None:
    return {"row": row, "message": f"Invalid amount: {amount_text}", "severity": "warning"}
  day = normalize_date(date)
  if day is None:
    return {"row": row, "message": f"Invalid date: {date}", "severity": "warning"}
  return {
    "date": day,
    "description": js_trim(cell_at(cells, columns.description) or "Unknown"),
    "amount": amount,
    "currency": "SEK",
    "balance": parse_swedish_amount(balance, mark) if balance else None,
    "reference": None,
    "counterparty": None,
    "raw_line": raw_line,
  }


def parse_result(
  format_id: BankFileFormatId,
  format_name: str,
  transactions: list[ParsedBankTransaction],
  issues: list[BankFileParseIssue],
  *,
  total_rows: int,
  skipped_rows: int,
) -> BankFileParseResult:
  dates = sorted(tx["date"] for tx in transactions)
  return {
    "format": format_id,
    "format_name": format_name,
    "transactions": transactions,
    "date_from": dates[0] if dates else None,
    "date_to": dates[-1] if dates else None,
    "issues": issues,
    "stats": {
      "total_rows": total_rows,
      "parsed_rows": len(transactions),
      "skipped_rows": skipped_rows,
      "total_income": js_round2(sum(tx["amount"] for tx in transactions if tx["amount"] > 0)),
      "total_expenses": js_round2(sum(tx["amount"] for tx in transactions if tx["amount"] < 0)),
    },
  }
