"""What the banks' CSV parsers do alike (each file under src/lib/import/bank-file/formats/ spells it out): a line's cells,
a row read by its columns, and the result with its period and totals."""

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import DecimalMark, js_round2, parse_swedish_amount
from api.sie.bank_file.columns import parse_csv_line
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import BankFileFormatId, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction
from api.sie.shared.encoding import prepare_content

_OUTER_QUOTE = re.compile(r'\A"|"\Z')
BOOKING_DATE_LABEL = js_re(r"bokf(ö|o)ringsda(g|tum)")


def filled_lines(content: str) -> list[str]:
  return [line for line in prepare_content(content).split("\n") if js_trim(line)]


def first_line(content: str) -> str:
  return prepare_content(content).split("\n")[0]


def header_labels(cells: Sequence[str]) -> list[str]:
  return [js_trim(cell).lower().replace('"', "") for cell in cells]


def column_index(headers: Sequence[str], matches: Callable[[str], object]) -> int | None:
  return next((i for i, header in enumerate(headers) if matches(header)), None)


def unquoted(cells: Sequence[str]) -> list[str]:
  return [_OUTER_QUOTE.sub("", js_trim(cell)) for cell in cells]


def row_cells(line: str, delimiter: str) -> list[str]:
  return unquoted(parse_csv_line(js_trim(line), delimiter))


def cell_at(cells: Sequence[str], index: int | None) -> str | None:
  return cells[index] if index is not None and index < len(cells) else None


def labelled_cells(labels: Sequence[str], cells: Sequence[str]) -> defaultdict[str, str]:
  """A row's cells by column label, "" where it has none; the first of two columns with one label counts."""
  return defaultdict(str, reversed(list(zip(labels, cells, strict=False))))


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
  return bank_row(
    row,
    raw_line,
    date=date,
    description=js_trim(cell_at(cells, columns.description) or "Unknown"),
    amount=parse_swedish_amount(amount_text, mark),
    amount_text=amount_text,
    balance=parse_swedish_amount(balance, mark) if balance else None,
  )


def bank_row(
  row: int,
  raw_line: str,
  *,
  date: str | None,
  description: str,
  amount: Decimal | None,
  amount_text: str | None,
  balance: Decimal | None,
  currency: str = "SEK",
  counterparty: str | None = None,
  invalid: tuple[str, str] = ("Invalid amount", "Invalid date"),
) -> ParsedBankTransaction | BankFileParseIssue:
  """What a row's cells were read as, or the warning that its amount, else its date, is none (`invalid`: how the bank's
  parser words the two)."""
  if amount is None:
    return {"row": row, "message": f"{invalid[0]}: {amount_text}", "severity": "warning"}
  day = normalize_date(date)
  if day is None:
    return {"row": row, "message": f"{invalid[1]}: {date}", "severity": "warning"}
  return {
    "date": day,
    "description": description,
    "amount": amount,
    "currency": currency,
    "balance": balance,
    "reference": None,
    "counterparty": counterparty,
    "raw_line": raw_line,
  }


def split_reads(reads: Iterable[ParsedBankTransaction | BankFileParseIssue]) -> tuple[list[ParsedBankTransaction], list[BankFileParseIssue]]:
  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  for read in reads:
    if "severity" in read:
      issues.append(read)
    else:
      transactions.append(read)
  return transactions, issues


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
