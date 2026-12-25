"""Do Skatteverket rows settle a verifikat on the skattekonto account? (the settlement rules of src/lib/skatteverket/skattekonto-link.ts;
the linking itself is still a stub in api.skatteverket.service.)"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.money import round_ore
from api.reconciliation.db import num
from api.reconciliation.skattekonto_ledger_plan import to_ore

type SettleVia = Literal["line", "entry_total", "lines", "partial"]
type Lines = Sequence[Mapping[str, Any]] | None

# Beyond these the exact line assignment is not attempted.
MAX_ASSIGN_EVENTS = 12
MAX_ASSIGN_LINES = 20


@dataclass(frozen=True, slots=True)
class Settles:
  """`via`: which rule held, None when none did."""

  via: SettleVia | None = None

  @property
  def ok(self) -> bool:
    return self.via is not None


def _line_ore(line: Mapping[str, Any]) -> tuple[int, int]:
  return to_ore(num(line["debit_amount"])), to_ore(num(line["credit_amount"]))


def entry_settles_amount(lines: Lines, belopp: Decimal, account: str) -> Settles:
  """One line of the account equals the amount on its side, or the entry's lines on the account net to it (a manual voucher that
  split the movement over two lines)."""
  signed = to_ore(round_ore(belopp))
  on_account = [_line_ore(line) for line in lines or [] if line["account_number"] == account]
  if not on_account:
    return Settles()
  expected = (signed, 0) if belopp > 0 else (0, -signed)
  if expected in on_account:
    return Settles("line")
  if len(on_account) > 1 and sum(debit - credit for debit, credit in on_account) == signed:
    return Settles("entry_total")
  return Settles()


def _assigns_to_lines(lines: Lines, belopps: Sequence[Decimal], account: str) -> bool:
  """Can the events be split into groups that each sum exactly to a line of the account of their own, using every event and every
  line? Full coverage keeps the reconciliation whole: the linked rows then sum to the entry's net on the account."""
  line_ore = [net for debit, credit in (_line_ore(line) for line in lines or [] if line["account_number"] == account) if (net := debit - credit)]
  events = [to_ore(belopp) for belopp in belopps]
  if not line_ore or not events or 0 in events:
    return False
  if len(events) > MAX_ASSIGN_EVENTS or len(line_ore) > MAX_ASSIGN_LINES or len(events) < len(line_ore) or sum(events) != sum(line_ore):
    return False
  # Largest first prunes fastest; the remaining capacity shrinks toward 0.
  ordered = sorted(events, key=abs, reverse=True)
  remaining = list(line_ore)

  def place(index: int) -> bool:
    if index == len(ordered):
      return not any(remaining)
    event = ordered[index]
    tried: set[int] = set()
    for position, capacity in enumerate(remaining):
      if capacity == 0 or (capacity > 0) != (event > 0) or abs(event) > abs(capacity) or capacity in tried:
        continue
      tried.add(capacity)
      remaining[position] = capacity - event
      if place(index + 1):
        return True
      remaining[position] = capacity
    return False

  return place(0)


def group_settles_entry(lines: Lines, belopps: Sequence[Decimal], account: str) -> Settles:
  """Do these rows together settle the entry's movement on the account, exactly to the öre? One row: entry_settles_amount. Several:
  their sum settles it the same way, or every row maps onto lines of its own (a payment and the debit it paid in one voucher)."""
  if not belopps:
    return Settles()
  if len(belopps) == 1:
    return entry_settles_amount(lines, belopps[0], account)
  total = round_ore(sum(belopps, Decimal(0)))
  if total != 0:
    by_sum = entry_settles_amount(lines, total, account)
    if by_sum.ok:
      return by_sum
  return Settles("lines") if _assigns_to_lines(lines, belopps, account) else Settles()
