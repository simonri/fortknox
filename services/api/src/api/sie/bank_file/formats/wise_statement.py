"""Wise's balance statement CSV (port of src/lib/import/bank-file/formats/wise-statement.ts): one currency's balance, whose
signed Amount is what the balance moved by. "Total fees" is a part of Amount, so it is told in the description and never
booked, unlike the history export's fees (formats/wise.py). A row whose balance moved by something else gets a warning, in
case a statement ever has its fees on top."""

import re
from decimal import Decimal

from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import parse_swedish_amount
from api.sie.bank_file.columns import empty_parse_result, parse_csv_line
from api.sie.bank_file.csv_rows import filled_lines, first_line, labelled_cells, parse_result
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.formats.wise import CURRENCY_CODE, date_part
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction

_NAME = "Wise balance statement"
_REQUIRED = ("transferwise id", "date", "amount", "currency", "description", "running balance", "total fees")
_DASHED_DATE = re.compile("([0-9]{1,2})-([0-9]{1,2})-([0-9]{4})")
_TELLS_A_FEE = js_re(r"wise charges|wise avgift|\bfee\b", "i")


def _cells(line: str) -> list[str]:
  return [js_trim(cell) for cell in parse_csv_line(line, ",")]


def _labels(line: str) -> list[str]:
  return [cell.lower() for cell in _cells(line)]


def _date(value: str) -> str | None:
  day = date_part(value)
  dashed = _DASHED_DATE.fullmatch(day)
  return normalize_date(dashed.expand(r"\1.\2.\3") if dashed else day)


def _detect(content: str, _filename: str) -> bool:
  return set(_REQUIRED) <= set(_labels(first_line(content)))


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  labels = _labels(lines[0] if lines else "")
  if not set(_REQUIRED) <= set(labels):
    message = "Could not identify required Wise balance statement columns"
    return empty_parse_result("wise_statement", _NAME, {"row": 1, "message": message, "severity": "error"})

  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  seen: set[str] = set()
  # The balance and amount of the row before, None when that was skipped or has no balance: a gap is no break.
  previous: tuple[Decimal, Decimal] | None = None

  for row, line in enumerate(lines[1:], 2):
    cells = labelled_cells(labels, _cells(line))
    before, previous = previous, None
    wise_id, currency = cells["transferwise id"], cells["currency"].upper()
    name = wise_id or f"row {row}"
    date, amount = _date(cells["date"]), parse_swedish_amount(cells["amount"])
    if date is None:
      issues.append({"row": row, "message": f"Invalid date on {name}", "severity": "warning"})
      continue
    if not amount:
      issues.append({"row": row, "message": f"Invalid amount on {name}", "severity": "warning"})
      continue
    if not CURRENCY_CODE.fullmatch(currency):
      issues.append({"row": row, "message": f"Missing/invalid currency on {name}", "severity": "warning"})
      continue

    balance = parse_swedish_amount(cells["running balance"])
    if cells["running balance"] and balance is None:
      issues.append({"row": row, "message": f"Invalid running balance on {name}", "severity": "warning"})

    payer, payee, reference, note = (cells[label] for label in ("payer name", "payee name", "payment reference", "note"))
    counterparty = cells["merchant"] or (payee or payer if amount < 0 else payer or payee)
    primary = cells["description"] or counterparty or reference or "Wise transaction"
    description = [primary]
    if note and note not in primary:
      description.append(note)
    fees = parse_swedish_amount(cells["total fees"])
    if cells["total fees"] and (fees is None or fees < 0):
      issues.append({"row": row, "message": f"Invalid total fees on {name}", "severity": "warning"})
    elif fees and not _TELLS_A_FEE.search(primary):
      description.append(f"Wise avgift: {js_number(float(fees))} {currency}")

    # The id the history export gives the movement too, so the two never import it twice. A conversion's legs can share
    # one id across the currencies' statements, so theirs are kept apart by currency.
    is_conversion = cells["exchange from"] or cells["exchange to"]
    movement_id = f"{wise_id}:{currency}" if wise_id and is_conversion else wise_id
    if movement_id in seen:
      issues.append({"row": row, "message": f"Duplicate Wise movement ID {movement_id}; skipped", "severity": "error"})
      continue
    if movement_id:
      seen.add(movement_id)

    # The rows are oldest first or newest first.
    if balance is not None:
      if before and before[0] + amount != balance and balance + before[1] != before[0]:
        message = (
          f"Running balance break at {name}: the signed amount does not match the balance change "
          + "(fees may not be netted into Amount); verify against the Wise balance before booking"
        )
        issues.append({"row": row, "message": message, "severity": "warning"})
      previous = balance, amount

    transaction: ParsedBankTransaction = {
      "date": date,
      "description": " - ".join(description),
      "amount": amount,
      "currency": currency,
      "balance": balance,
      "reference": reference or None,
      "counterparty": counterparty or None,
    }
    if movement_id:
      transaction["raw_line"] = movement_id
    transactions.append(transaction)

  total = len(lines) - 1
  return parse_result("wise_statement", _NAME, transactions, issues, total_rows=total, skipped_rows=total - len(transactions))


WISE_STATEMENT_FORMAT = BankFileFormat(
  id="wise_statement",
  name=_NAME,
  description="Wise per-currency balance statement CSV",
  file_extensions=(".csv",),
  detect=_detect,
  parse=_parse,
)
