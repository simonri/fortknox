"""Opening balance files (Excel or CSV) as rows checked against BAS (port of src/lib/import/opening-balance/parser.ts)."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.accounts.bas_reference import get_bas_reference
from api.bookkeeping.line_balance import line_balance
from api.common.format import format_currency
from api.common.zod import js_trim
from api.money import Number, js_round2, parse_swedish_amount
from api.sie.bank_file.formats import detect_file_format
from api.sie.notices import ImportNotice, make_notice
from api.sie.opening_balance.column_detector import detect_columns, no_columns
from api.sie.opening_balance.types import OpeningBalanceParseResult, ParsedOpeningBalanceRow
from api.sie.shared.encoding import decode_file_content
from api.sie.shared.workbook_reader import read_best_sheet

_INVISIBLE = re.compile("[\u00a0\u200b\u200c\u200d\ufeff]")
_NOT_DIGIT = re.compile(r"[^0-9]")
_SUMMARY_ROW = re.compile(r"summa|total|sum|samman", re.IGNORECASE)
_TOO_FEW_ROWS = "Filen innehåller för få rader."
_ZERO = Decimal(0)


def parse_amount(cell: Number | None) -> Decimal:
  """parseAmount: an empty or unreadable cell is 0, since a row without an amount is a zero row."""
  return parse_swedish_amount(cell) or _ZERO


def _bank_format(data: bytes, filename: str) -> str | None:
  """The bank format a CSV matches, a hint that the user uploaded a bank statement here."""
  if filename.lower().split(".")[-1] != "csv":
    return None
  try:
    found = detect_file_format(decode_file_content(data), filename)
  except Exception:
    return None
  return found.name if found is not None else None


def _kronor(amount: Decimal) -> str:
  return format_currency(amount, "SEK", minimum_fraction_digits=2)


def _merged(rows: Sequence[ParsedOpeningBalanceRow]) -> list[ParsedOpeningBalanceRow]:
  """One row per account, the amounts summed and every row's errors kept."""
  merged: dict[str, ParsedOpeningBalanceRow] = {}
  for row in rows:
    existing = merged.get(row["account_number"])
    if existing is None:
      merged[row["account_number"]] = {**row, "validation_errors": [*row["validation_errors"]]}
      continue
    existing["debit_amount"] = js_round2(existing["debit_amount"] + row["debit_amount"])
    existing["credit_amount"] = js_round2(existing["credit_amount"] + row["credit_amount"])
    existing["validation_errors"] += [error for error in row["validation_errors"] if error not in existing["validation_errors"]]
    existing["is_valid"] = existing["is_valid"] and row["is_valid"]
  return list(merged.values())


def parse_opening_balance_file(data: bytes, filename: str, column_overrides: Any = None) -> OpeningBalanceParseResult:
  """The file's sheet with the most rows. `column_overrides`: the mapping the user made by hand, as the client sent it."""
  sheet = read_best_sheet(data, filename)
  if len(sheet.rows) < 2:
    return {
      "filename": filename,
      "sheet_name": sheet.sheet_name,
      "total_rows": 0,
      "detected_columns": column_overrides or no_columns(),
      "headers": list(sheet.rows[0]) if sheet.rows else [],
      "preview_rows": [],
      "rows": [],
      "total_debit": _ZERO,
      "total_credit": _ZERO,
      "is_balanced": True,
      "warnings": [_TOO_FEW_ROWS],
      "detected_bank_format": _bank_format(data, filename),
    }

  headers, data_rows = list(sheet.rows[0]), sheet.rows[1:]
  detected = column_overrides or detect_columns(headers, data_rows)
  columns: Mapping[str, Any] = detected if isinstance(detected, Mapping) else {}
  rows: list[ParsedOpeningBalanceRow] = []
  warnings: list[str] = []
  notices: list[ImportNotice] = []
  seen: set[str] = set()

  for row_index, row in enumerate(data_rows, start=2):

    def cell(column: str, row: Sequence[str] = row) -> str:
      index = columns.get(column)
      return row[int(index)] if isinstance(index, int | float) and index == int(index) and 0 <= index < len(row) else ""

    raw = js_trim(_INVISIBLE.sub("", cell("account_number_col")))
    if not raw:
      continue
    account = _NOT_DIGIT.sub("", raw)
    if len(account) != 4:
      if not _SUMMARY_ROW.match(raw):
        warnings.append(f'Rad {row_index}: "{raw}" är inte ett giltigt kontonummer (4 siffror): hoppades över')
        notices.append(make_notice("ob_invalid_account_row", "notice", {"row": row_index, "raw": raw}))
      continue

    if columns.get("layout") == "debit_credit":
      debit, credit = parse_amount(cell("debit_col")), parse_amount(cell("credit_col"))
    else:
      net = parse_amount(cell("balance_col"))
      debit, credit = max(net, _ZERO), max(-net, _ZERO)
    if debit == 0 and credit == 0:
      continue

    errors: list[str] = []
    if debit > 0 and credit > 0:
      errors.append("Kontot har både debet- och kreditbelopp")
    if account[0] in "345678":
      errors.append(f"Konto {account} är ett resultatkonto (klass {account[0]}): ingående balanser ska normalt bara innehålla balanskonton (klass 1-2)")
    if account in seen:
      warnings.append(f"Konto {account} förekommer på flera rader: beloppen kommer summeras")
      notices.append(make_notice("ob_duplicate_account", "notice", {"account": account}))
    seen.add(account)

    bas = get_bas_reference(account)
    bas_name = bas["account_name"] if bas is not None else None
    rows.append(
      {
        "row_index": row_index,
        "account_number": account,
        "account_name": js_trim(cell("account_name_col")) or bas_name or f"Konto {account}",
        "debit_amount": debit,
        "credit_amount": credit,
        "is_valid": not errors,
        "validation_errors": errors,
        "bas_match": bas_name,
      }
    )

  merged = _merged(rows)
  balance = line_balance(merged)
  if balance.difference != 0:
    warnings.append(f"Debet ({balance.total_debit:.2f}) och kredit ({balance.total_credit:.2f}) balanserar inte: differens: {balance.difference:.2f} SEK")
    notices.append(
      make_notice(
        "ob_unbalanced",
        "action",
        {"debit": _kronor(balance.total_debit), "credit": _kronor(balance.total_credit), "diff": _kronor(balance.difference)},
      )
    )
  return {
    "filename": filename,
    "sheet_name": sheet.sheet_name,
    "total_rows": len(merged),
    "detected_columns": detected,
    "headers": headers,
    "preview_rows": [list(row) for row in data_rows[:5]],
    "rows": merged,
    "total_debit": balance.total_debit,
    "total_credit": balance.total_credit,
    "is_balanced": balance.difference == 0,
    "warnings": warnings,
    "notices": notices,
    "detected_bank_format": None if merged else _bank_format(data, filename),
  }
