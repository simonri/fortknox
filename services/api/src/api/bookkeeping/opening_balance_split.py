"""Year-end IB split per project (port of lib/core/bookkeeping/opening-balance-split.ts, whole; ported early by
bookkeeping.api.01 for the year-end service, issue #3313).

A closed year's balance-sheet accounts become next year's IB, each account split into one line per object of an
accumulating dimension (registry resets_annually = false) holding that object's closing balance, plus one untagged
remainder. The VAT accounts (26xx) stay one untagged line (carriesObjectBalances). Per-account totals are exactly the
trial-balance amounts. Amounts are the TS's doubles.
"""

import math
import re
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import service as closing
from api.common.port_stub import PortStub
from api.dimensions import service as dimensions
from api.money import round_ore_double
from api.sie import service as sie

ORE_TOLERANCE = 0.005

_DIM_NO = re.compile(r"[1-9][0-9]*")


def _number(value: Any) -> float:
  """`Number(x) || 0`."""
  try:
    f = float(value)
  except (TypeError, ValueError):
    return 0.0
  return 0.0 if math.isnan(f) else f


async def fetch_object_closing_balances(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, accumulating_dimensions: set[str] | None = None
) -> dict[str, list[dict[str, Any]]]:
  """The closed year's closing balance per (balance-sheet account, bag projected onto the accumulating dimensions):
  {account_number: [{dimensions, amount}]}. Empty when no dimension accumulates."""
  out: dict[str, list[dict[str, Any]]] = {}
  accumulating = accumulating_dimensions if accumulating_dimensions is not None else await dimensions.fetch_accumulating_dimensions(session, company_id)
  if len(accumulating) == 0:
    return out

  try:
    data = await closing.compute_object_closing_balances(session, company_id, fiscal_period_id, sorted(accumulating, key=lambda d: _number(d)))
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError(f"compute_object_closing_balances failed: {getattr(e, 'message', None) or e}") from e

  for row in data if isinstance(data, list) else []:
    account = row.get("account_number") if isinstance(row, dict) else None
    account = account if isinstance(account, str) else ""
    bag = _well_formed_bag(row.get("dimensions") if isinstance(row, dict) else None)
    amount = round_ore_double(_number(row.get("net") if isinstance(row, dict) else None))
    if not account or bag is None or amount == 0:
      continue
    out.setdefault(account, []).append({"dimensions": bag, "amount": amount})
  return out


def _well_formed_bag(value: Any) -> dict[str, str] | None:
  """A projected bag the engine can post (string codes the registry could hold), else None: a malformed bag stays in
  the untagged remainder rather than fail the IB post after the year was closed."""
  if not value or not isinstance(value, dict):
    return None
  if len(value) == 0:
    return None
  for dim_no, code in value.items():
    if not _DIM_NO.fullmatch(dim_no) or not isinstance(code, str) or not sie.is_valid_registry_code(code):
      return None
  return dict(value)


def build_opening_balance_lines(accounts: list[dict[str, Any]], objects: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
  """Next year's IB lines: per balance-sheet account ({account_number, account_name, net}), one line per object part
  and the untagged remainder, netting to the öre-rounded total. 26xx is never split."""
  lines: list[dict[str, Any]] = []
  seen: set[str] = set()
  for account in accounts:
    number = account["account_number"]
    seen.add(number)
    net = account["net"]
    total = 0 if abs(net) < ORE_TOLERANCE else round_ore_double(net)
    parts = objects.get(number) if dimensions.carries_object_balances(number) else None
    if total == 0 and not parts:
      continue
    lines.extend(dimensions.split_balance_lines(number, total, parts, f"Ingående balans: {account['account_name']}"))
  # Defensive: an object balance on an account the rows lack still nets to zero here.
  for number, parts in objects.items():
    if number in seen or not parts or not dimensions.carries_object_balances(number):
      continue
    lines.extend(dimensions.split_balance_lines(number, 0, parts, f"Ingående balans: {number}"))
  return lines
