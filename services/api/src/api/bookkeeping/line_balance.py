"""The one balance rule of every door (port of src/lib/bookkeeping/line-balance.ts, bookkeeping.api.15; ported early
by bookkeeping.delta.20, whose engine stores and judges lines through it).

It answers for the amounts the lines store: the engine rounds each line to the öre before insert
(stored_line_amount) and the balance trigger sums what was stored, so summing the raw lines and rounding the sum
answered another question (100,004 + 100,004 against 200,01 balances raw and stores 200,00 against 200,01).
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

from api.bookkeeping.line_side import amount_in_currency_to_store
from api.common.js_number import js_parse_float
from api.dimensions.resolver import normalize_line_dimensions
from api.money import round_ore, sum_ore, to_double

type LineAmount = Decimal | int | float | str | None


class BalanceLine(TypedDict, total=False):
  debit_amount: LineAmount
  credit_amount: LineAmount


@dataclass(frozen=True, slots=True)
class LineBalance:
  # Sum of the debits as stored, each line in whole öre.
  total_debit: Decimal
  # Sum of the credits as stored, each line in whole öre.
  total_credit: Decimal
  # total_debit - total_credit, to the öre.
  difference: Decimal
  # Debits equal credits and both are above zero: what may post (hard rule 3).
  balanced: bool


def stored_line_amount(amount: LineAmount) -> Decimal:
  """One side of one line as journal_entry_lines stores it: to the öre. A form's text amount reads as parseFloat reads
  it; an empty or unreadable amount is 0."""
  value = js_parse_float(amount) if isinstance(amount, str) else (to_double(amount) if amount is not None else 0.0)
  return round_ore(0.0 if not value or math.isnan(value) else value)


def stored_line_values(lines: Sequence[Mapping[str, Any]], account_ids: Mapping[str, str]) -> list[dict[str, Any]]:
  """The journal_entry_lines columns of a set of lines: every writer of new lines stores through here, the engine and
  the correction beside a storno alike, so no writer can store another amount than line_balance judged. `dimensions`
  is the single source of truth (cost_center/project are generated from it); the bag is returned as a dict."""
  out = []
  for index, line in enumerate(lines):
    amount_in_currency = amount_in_currency_to_store(line.get("currency"), line.get("amount_in_currency"))
    out.append(
      {
        "account_number": line["account_number"],
        "account_id": account_ids.get(line["account_number"]) or None,
        "debit_amount": stored_line_amount(line.get("debit_amount")),
        "credit_amount": stored_line_amount(line.get("credit_amount")),
        "currency": line.get("currency") or "SEK",
        "amount_in_currency": None if amount_in_currency is None else round_ore(amount_in_currency),
        "exchange_rate": line.get("exchange_rate") or None,
        "line_description": line.get("line_description") or None,
        "tax_code": line.get("tax_code") or None,
        "dimensions": normalize_line_dimensions(line),
        "sort_order": index,
      }
    )
  return out


def line_balance(lines: Sequence[BalanceLine] | Sequence[Mapping[str, Any]]) -> LineBalance:
  """Whether a set of journal lines balances, for the amounts the lines store. No engine import, so every door (the
  engine, the routes, the imports) runs the same rule."""
  total_debit = sum_ore(stored_line_amount(line.get("debit_amount")) for line in lines)
  total_credit = sum_ore(stored_line_amount(line.get("credit_amount")) for line in lines)
  difference = round_ore(to_double(total_debit) - to_double(total_credit))
  return LineBalance(total_debit, total_credit, difference, difference == 0 and total_debit > 0)
