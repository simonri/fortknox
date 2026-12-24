"""Nedskrivningar and their reversals as the register holds them (src/lib/bokslut/assets/value-adjustments.ts; ÅRL 4:5, K3
27): pure readers over an asset row's `value_adjustments`.

A row counts while its voucher is posted. A storno sets the voucher to 'reversed', which takes the row out of every figure
here, exactly as commit_asset_value_adjustment and asset_net_impairment count it in the database.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Decimal
from typing import Any

from api.money import round_ore

_ZERO = Decimal(0)


@dataclass(frozen=True)
class WriteDownMovement:
  """A year's movement in accumulated write-downs (ÅRL 4 kap. 5 §): the opening, the year's nedskrivningar, återföringar and
  what a disposal took off, and the closing. An asset disposed in the year clears its closing."""

  opening: Decimal
  written_down: Decimal
  reversed: Decimal
  disposed: Decimal
  closing: Decimal

  def is_nothing(self) -> bool:
    return not any(getattr(self, f.name) for f in fields(self))

  def __add__(self, other: "WriteDownMovement") -> "WriteDownMovement":
    return WriteDownMovement(*(round_ore(getattr(self, f.name) + getattr(other, f.name)) for f in fields(self)))


def effective_adjustments(asset: Mapping[str, Any]) -> list[Mapping[str, Any]]:
  """The adjustments whose voucher is posted. A row read without its voucher status embedded is taken as posted (the
  posting books it with the row)."""
  return [row for row in asset.get("value_adjustments") or [] if not (entry := row.get("journal_entry")) or entry["status"] == "posted"]


def _amount(row: Mapping[str, Any]) -> Decimal:
  return round_ore(row["amount"] or 0)


def _signed(row: Mapping[str, Any]) -> Decimal:
  return _amount(row) if row["kind"] == "impairment" else -_amount(row)


def written_down_by_key(asset: Mapping[str, Any], *, before: str | None = None, through: str | None = None) -> dict[str, Decimal]:
  """Net write-down (write-downs less reversals) per register key: the component id for a component asset's rows, the asset
  id for an asset written down as a whole. `before`: only rows dated before that day; `through`: only rows dated on or
  before it."""
  out: dict[str, Decimal] = {}
  for row in effective_adjustments(asset):
    if (before is not None and row["adjustment_date"] >= before) or (through is not None and row["adjustment_date"] > through):
      continue
    key = row.get("component_id") or asset["id"]
    out[key] = round_ore(out.get(key, _ZERO) + _signed(row))
  return out


def net_written_down(asset: Mapping[str, Any], through: str | None = None) -> Decimal:
  """The asset's whole net write-down (every component), optionally through a day."""
  return sum((_signed(row) for row in effective_adjustments(asset) if not through or row["adjustment_date"] <= through), _ZERO)


def written_down_by_account(asset: Mapping[str, Any]) -> dict[str, Decimal]:
  """Net write-down outstanding per accumulated-impairment account (12x8), for the disposal voucher that clears it."""
  out: dict[str, Decimal] = {}
  for row in effective_adjustments(asset):
    account = row["accumulated_account"]
    out[account] = round_ore(out.get(account, _ZERO) + _signed(row))
  return out


def _movement(rows: Iterable[Mapping[str, Any]], disposed_at: str | None, period_start: str, period_end: str) -> WriteDownMovement:
  opening = written_down = reversed_ = _ZERO
  for row in rows:
    if row["adjustment_date"] < period_start:
      opening += _signed(row)
    elif row["adjustment_date"] <= period_end:
      if row["kind"] == "impairment":
        written_down += _amount(row)
      else:
        reversed_ += _amount(row)
  before_disposal = opening + written_down - reversed_
  disposed = before_disposal if disposed_at and period_start <= disposed_at <= period_end else _ZERO
  return WriteDownMovement(opening, written_down, reversed_, disposed, before_disposal - disposed)


def write_down_movement(asset: Mapping[str, Any], period_start: str, period_end: str) -> WriteDownMovement:
  """The year's movement in accumulated write-downs of one asset, for the ÅRL 5 kap. 8 § roll-forward. Posted vouchers
  only."""
  return _movement(effective_adjustments(asset), asset["disposed_at"], period_start, period_end)


def register_write_downs_by_account(assets: Sequence[Mapping[str, Any]], period_start: str, period_end: str) -> dict[str, WriteDownMovement]:
  """What the register booked on each accumulated write-down account in the year, over the assets on the books in it. The
  ledger's write-down accounts less this are the nedskrivningar booked outside the register (by hand, before Accounted),
  which the asset note discloses from the ledger instead: each nedskrivning has one source and is never counted twice."""
  out: dict[str, WriteDownMovement] = {}
  for asset in assets:
    if asset["disposed_at"] and asset["disposed_at"] < period_start:
      continue
    by_account: dict[str, list[Mapping[str, Any]]] = {}
    for row in effective_adjustments(asset):
      by_account.setdefault(row["accumulated_account"], []).append(row)
    for account, rows in by_account.items():
      movement = _movement(rows, asset["disposed_at"], period_start, period_end)
      out[account] = out[account] + movement if account in out else movement
  return out
