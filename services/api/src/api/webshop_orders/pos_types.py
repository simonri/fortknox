"""The rows of the point-of-sale sales feature (port of src/lib/pos-sales/types.ts, ported early by webshops.api.06).

Rows travel as dicts, as elsewhere in this module: `pos_connections` and `pos_sales_days` by column name, the day model by the
contract's own names (api.mcp.connect_pos_contract.PosDaySchema)."""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal

from api.common.js_json import js_to_number

type PosConnectionStatus = Literal["connecting", "needs_setup", "active", "disconnected"]
type PosConnectionHealth = Literal["ok", "degraded", "action_required"]
type PosSalesDayStatus = Literal["ready", "needs_review", "empty", "booked"]

type PosDay = Mapping[str, Any]
type PosTender = Mapping[str, Any]


def to_number(value: Any) -> Decimal:
  """toNumber: the amount, 0 for anything that is not a finite number."""
  if isinstance(value, bool):
    return Decimal(int(value))
  if isinstance(value, str):
    value = js_to_number(value)
  if isinstance(value, float):
    return Decimal(repr(value)) if math.isfinite(value) else Decimal(0)
  if isinstance(value, int | Decimal):
    return Decimal(value) if Decimal(value).is_finite() else Decimal(0)
  return Decimal(0)


def normalize_day_summary(row: Mapping[str, Any]) -> dict[str, Any]:
  """normalizeDaySummary: the amounts as numbers and the lists as lists."""
  amounts = {key: to_number(row.get(key)) for key in ("gross", "net", "vat", "tips")}
  lists = {key: row[key] if isinstance(row.get(key), list) else [] for key in ("review_reasons", "tenders", "vat_groups")}
  return {**row, **amounts, **lists}
