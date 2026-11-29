"""src/lib/sales-orders/progress.ts (ported early by invoicing.api.01): quantity arithmetic on order lines.

Postgres stores quantities as exact numeric; the TS computed in doubles, so every derived quantity is rounded to
QTY_DECIMALS before it is compared or persisted and comparisons use QTY_EPSILON. The same doubles here.
"""

import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from api.money import js_math_round, to_double

QTY_DECIMALS = 6
_QTY_SCALE = 10**QTY_DECIMALS
QTY_EPSILON = 1 / _QTY_SCALE / 2

type SalesOrderProgress = Literal["none", "partial", "full"]


def _f(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def round_qty(n: float) -> float:
  if n == 0:
    return 0
  return js_math_round((n + sys.float_info.epsilon) * _QTY_SCALE) / _QTY_SCALE


def qty_greater(a: Any, b: Any) -> bool:
  """a > b beyond quantity precision."""
  return _f(a) - _f(b) > QTY_EPSILON


def _progress_of(items: Sequence[Mapping[str, Any]], pick: Callable[[Mapping[str, Any]], float]) -> SalesOrderProgress:
  lines = [i for i in items if i.get("line_type") != "text" and _f(i.get("quantity")) > 0]
  if not lines:
    return "none"
  any_done = False
  all_done = True
  for line in lines:
    done = pick(line)
    if done > 0:
      any_done = True
    if qty_greater(line.get("quantity"), done):
      all_done = False
  if all_done:
    return "full"
  return "partial" if any_done else "none"


def delivery_progress(items: Sequence[Mapping[str, Any]]) -> SalesOrderProgress:
  return _progress_of(items, lambda i: _f(i.get("delivered_qty")))


def invoicing_progress(items: Sequence[Mapping[str, Any]]) -> SalesOrderProgress:
  return _progress_of(items, lambda i: _f(i.get("invoiced_qty")))


def with_invoiced_quantities(items: Sequence[Mapping[str, Any]], invoiced: Mapping[str, float]) -> list[dict[str, Any]]:
  """Attach invoiced_qty / remaining_qty (both rounded to quantity precision) from the RPC rows."""
  out: list[dict[str, Any]] = []
  for item in items:
    invoiced_qty = round_qty(invoiced.get(str(item["id"]), 0.0))
    out.append({**item, "invoiced_qty": invoiced_qty, "remaining_qty": max(0, round_qty(_f(item.get("quantity")) - invoiced_qty))})
  return out
