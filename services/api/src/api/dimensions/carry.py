"""Which dimension tags cross the fiscal-year boundary (port of src/lib/bookkeeping/dimension-carry.ts).

The registry flag `dimensions.resets_annually` says it per dimension: false = the dimension accumulates across years
(projekt, SIE dimension 6: a project's work in progress or receivable is still there on 1 January), true = its
balances start from zero every year (kostnadsställe and every custom dimension by default). Every path that projects a
line's bag onto an opening balance (year-end IB, SIE #OIB import) keeps the accumulating keys and drops the rest.
Which accounts carry object balances at all: carries_object_balances.

Amounts are computed in the doubles the TS used (roundOre on each part and on the running tagged sum), returned as
Decimal.
"""

import functools
import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_key_order, js_number, js_stringify, js_to_number
from api.money import Number, from_double, round_ore_double, to_double


def carries_object_balances(account_number: str) -> bool:
  """Whether an account's opening balance is split per object. Every balance-sheet account is, except the VAT
  accounts (BAS 26xx): the momsredovisning books 26xx untagged, so a per-project 26xx balance never clears and would
  grow an offsetting pair in every future IB. A 26xx IB is always one untagged line. A prefix check on the string,
  never arithmetic."""
  return not account_number.startswith("26")


DEFAULT_ACCUMULATING_DIMENSIONS: frozenset[str] = frozenset({"6"})
"""The SIE convention the registry seeds (1 resets, 6 accumulates; the SIE import creates custom dimensions
resetting). Used only where no company registry can be consulted, e.g. the SIE preview."""


async def fetch_accumulating_dimensions(session: AsyncSession, company_id: UUID) -> frozenset[str]:
  """The company's accumulating dimensions as SIE dimension numbers ('6'). Raises on a read error: callers choose
  their own fallback, because a silent empty set would drop every project tag from the IB."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text("SELECT sie_dim_no FROM dimensions WHERE company_id = :c AND resets_annually = false"), {"c": company_id})).all()
  except SQLAlchemyError as error:
    from api.accounts.ops import db_message

    raise RuntimeError(f"Failed to read the dimension registry: {db_message(error)}") from error
  return frozenset(js_number(js_to_number(str(row.sie_dim_no))) for row in rows)


def _numeric_compare(a: str, b: str) -> float:
  """`(a, b) => Number(a) - Number(b)` as Array.prototype.sort reads it: a NaN result counts as equal."""
  diff = js_to_number(a) - js_to_number(b)
  return 0.0 if math.isnan(diff) else diff


def _binary_insertion(items: list[str], start: int) -> None:
  for i in range(start, len(items)):
    pivot, left, right = items[i], 0, i
    while left < right:
      mid = left + ((right - left) >> 1)
      if _numeric_compare(pivot, items[mid]) < 0:
        right = mid
      else:
        left = mid + 1
    items[left + 1 : i + 1] = items[left:i]
    items[left] = pivot


def _v8_sort_numeric(keys: list[str]) -> list[str]:
  """V8's Array.prototype.sort with the numeric comparator, step for step, so keys whose Number() is NaN (the
  comparator answers "equal" for them, an inconsistent order) land where Node puts them: up to 7 elements a binary
  insertion sort from the second element; up to 63, TimSort's first run (strictly descending runs reversed) then
  binary insertion of the rest. Longer arrays merge runs; with a consistent comparator any stable sort agrees."""
  items = list(keys)
  n = len(items)
  if n < 2:
    return items
  if n <= 7:
    _binary_insertion(items, 1)
    return items
  if n >= 64:
    return sorted(items, key=functools.cmp_to_key(lambda a, b: (_numeric_compare(a, b) > 0) - (_numeric_compare(a, b) < 0)))
  run = 2
  descending = _numeric_compare(items[1], items[0]) < 0
  previous = items[1]
  for i in range(2, n):
    order = _numeric_compare(items[i], previous)
    if (order >= 0) if descending else (order < 0):
      break
    previous = items[i]
    run += 1
  if descending:
    items[:run] = items[:run][::-1]
  _binary_insertion(items, run)
  return items


def dimension_bag_key(bag: Mapping[str, str]) -> str:
  """Stable identity of a bag: keys in numeric order. '' for the empty bag."""
  keys = _v8_sort_numeric(js_key_order(dict(bag)))
  return "" if not keys else js_stringify([[key, bag[key]] for key in keys])


class ObjectBalanceSplit(TypedDict):
  dimensions: dict[str, str]
  """The object's bag, projected onto accumulating dimensions: {"6": "P1"}."""
  amount: Number


class BalanceLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: str
  dimensions: NotRequired[dict[str, str]]


def split_balance_lines(target_account: str, total: Number, parts: Sequence[Mapping[str, Any]] | None, line_description: str) -> list[BalanceLine]:
  """Split one account's balance into journal lines: one per object part plus an untagged remainder
  (`total - sum(parts)`, any sign, omitted at zero). The lines always net to `total`, so the entry's balance never
  moves."""
  lines: list[BalanceLine] = []

  def push(amount: float, dimensions: dict[str, str] | None = None) -> None:
    rounded = round_ore_double(amount)
    if rounded == 0:
      return
    line: BalanceLine = {
      "account_number": target_account,
      "debit_amount": from_double(rounded) if rounded > 0 else Decimal(0),
      "credit_amount": from_double(abs(rounded)) if rounded < 0 else Decimal(0),
      "line_description": line_description,
    }
    if dimensions is not None:
      line["dimensions"] = dimensions
    lines.append(line)

  tagged = 0.0
  for part in parts or []:
    amount = to_double(part["amount"])
    push(amount, part.get("dimensions"))
    tagged = round_ore_double(tagged + round_ore_double(amount))
  push(round_ore_double(to_double(total) - tagged))
  return lines
