"""Wise's transaction history CSV (port of src/lib/import/bank-file/formats/wise.ts): one row per movement, in every
currency the company holds. A row is booked in the currency that moved on the balance, the target side when money comes in
and the source side when it goes out, and is never converted here. A fee is a transaction of its own. raw_line carries
Wise's id for the movement, which generate_external_id keys on. What is not a settled movement in or out, such as a refund
or a conversion, is skipped with an issue, never guessed."""

import re
from collections.abc import Mapping
from typing import Literal

from api.common.zod import js_trim
from api.money import parse_swedish_amount
from api.sie.bank_file.columns import empty_parse_result, parse_csv_line
from api.sie.bank_file.csv_rows import filled_lines, first_line, labelled_cells, parse_result, unquoted
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction

_NAME = "Wise"
_MOVEMENT_COLUMNS = ("direction", "source amount (after fees)", "target amount (after fees)")
_FEES = (("source fee amount", "source fee currency", "fee"), ("target fee amount", "target fee currency", "tgtfee"))
CURRENCY_CODE = re.compile("[A-Z]{3}")
_TIME_SEPARATOR = re.compile("[ T]")


def date_part(value: str) -> str:
  return _TIME_SEPARATOR.split(js_trim(value))[0]


def _currency(cell: str) -> str | None:
  code = js_trim(cell).upper()
  return code if CURRENCY_CODE.fullmatch(code) else None


def _issue(row: int, message: str, severity: Literal["warning", "error"] = "warning") -> BankFileParseIssue:
  return {"row": row, "message": message, "severity": severity}


def _read_row(cells: Mapping[str, str], row: int) -> tuple[list[ParsedBankTransaction], list[BankFileParseIssue]]:
  """The movement and its fees, or no transaction and the issue that says why the row is skipped."""
  wise_id = cells["id"]
  numbered, named = wise_id or str(row), wise_id or "row"

  status = cells["status"].upper()
  if status != "COMPLETED":
    # Cancelled and pending rows moved nothing. Any other status may be a real movement, so it blocks the file.
    severity = "warning" if status in ("CANCELLED", "PENDING") else "error"
    return [], [_issue(row, f'Wise row {numbered} has unsupported status "{status or "blank"}"; skipped', severity)]
  direction = cells["direction"].upper()
  if direction not in ("IN", "OUT"):
    return [], [_issue(row, f'Wise row {numbered} has unsupported Direction "{cells["direction"] or "blank"}"; skipped', "error")]
  is_out = direction == "OUT"

  source, target = _currency(cells["source currency"]), _currency(cells["target currency"])
  if source and target and source != target:
    message = f"Cross-currency Wise row {numbered} ({source} to {target}) requires per-currency balance statements; skipped"
    return [], [_issue(row, message, "error")]
  currency = source if is_out else target
  if currency is None:
    return [], [_issue(row, f"Missing/invalid currency on {named}")]
  date = normalize_date(date_part(cells["finished on"])) or normalize_date(date_part(cells["created on"]))
  if date is None:
    return [], [_issue(row, f"Invalid date on {named}")]
  amount = parse_swedish_amount(cells["source amount (after fees)" if is_out else "target amount (after fees)"])
  if amount is None:
    return [], [_issue(row, f"Invalid amount on {named}")]

  counterparty = js_trim(cells["target name" if is_out else "source name"])
  note, reference, category = (js_trim(cells[label]) for label in ("note", "reference", "category"))
  movement: ParsedBankTransaction = {
    "date": date,
    "description": " - ".join(filter(None, (counterparty, note))) or reference or category or "Wise-transaktion",
    "amount": -abs(amount) if is_out else abs(amount),
    "currency": currency,
    "balance": None,
    "reference": reference or None,
    "counterparty": counterparty or None,
  }
  if wise_id:
    movement["raw_line"] = wise_id
  transactions, issues = [movement], []

  for amount_label, currency_label, suffix in _FEES:
    fee_text = js_trim(cells[amount_label])
    fee = parse_swedish_amount(fee_text)
    if not fee_text or fee == 0:
      continue
    if fee is None or fee < 0:
      issues.append(_issue(row, f'Invalid fee amount "{fee_text}" on {named}'))
      continue
    # Never the movement's currency: a fee that does not name its own is a bad cell.
    fee_currency = _currency(cells[currency_label])
    if fee_currency is None:
      issues.append(_issue(row, f"Fee on {named} has no currency; skipped"))
      continue
    charge: ParsedBankTransaction = {
      "date": date,
      "description": f"Wise avgift ({counterparty})" if counterparty else "Wise avgift",
      "amount": -fee,
      "currency": fee_currency,
      "balance": None,
      "reference": reference or None,
      "counterparty": "Wise",
    }
    if wise_id:
      charge["raw_line"] = f"{wise_id}-{suffix}"
    transactions.append(charge)
  return transactions, issues


def _detect(content: str, _filename: str) -> bool:
  header = first_line(content).lower()
  return "," in header and all(label in header for label in _MOVEMENT_COLUMNS)


def _parse(content: str) -> BankFileParseResult:
  lines = filled_lines(content)
  labels = unquoted([cell.lower() for cell in parse_csv_line(lines[0] if lines else "", ",")])
  if any(label not in labels for label in _MOVEMENT_COLUMNS):
    return empty_parse_result("wise", _NAME, _issue(1, "Could not identify required Wise columns", "error"))

  reads = [_read_row(labelled_cells(labels, unquoted(parse_csv_line(line, ","))), row) for row, line in enumerate(lines[1:], 2)]
  transactions = [transaction for read, _ in reads for transaction in read]
  issues = [issue for _, row_issues in reads for issue in row_issues]
  return parse_result("wise", _NAME, transactions, issues, total_rows=len(reads), skipped_rows=sum(not read for read, _ in reads))


WISE_FORMAT = BankFileFormat(
  id="wise",
  name=_NAME,
  description="Wise (TransferWise) transaction history CSV, multi-currency",
  file_extensions=(".csv",),
  detect=_detect,
  parse=_parse,
)
