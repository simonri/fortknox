"""Shape checks on a proposed rättelse against the verifikat it corrects (port of
src/lib/core/bookkeeping/correction-shape.ts, bookkeeping.api.16; ported early by bookkeeping.delta.28). Pure, so the
engine (storno_service.correct_entry) and the doors that pre-check before staging or a dry run give the same verdict."""

import math
from collections.abc import Iterable, Mapping
from typing import Any

from api.bookkeeping.line_side import js_number_or_zero
from api.money import round_ore_double


def _net_per_account(lines: Iterable[Mapping[str, Any]]) -> dict[str, float]:
  nets: dict[str, float] = {}
  for line in lines:
    delta = round_ore_double(js_number_or_zero(line.get("debit_amount"))) - round_ore_double(js_number_or_zero(line.get("credit_amount")))
    nets[line["account_number"]] = round_ore_double(nets.get(line["account_number"], 0.0) + delta)
  return nets


def negates_original(proposed: Iterable[Mapping[str, Any]], original: Iterable[Mapping[str, Any]]) -> bool:
  """True when the proposed lines put, on every account, exactly the negative of what the original put there: the
  original with debit and credit swapped, however the lines are split or tagged. The storno of a correction already
  reverses the original, so such a rättelse reverses it a second time and the account ends at minus the original instead
  of zero (crm#1397). It is right only when the original itself was booked with the sides swapped, which the caller has
  to say (sides_swapped).

  An original that nets to zero on every account is never "negated": its negation is the net-zero rättelse, refused on
  its own."""
  proposed_nets, original_nets = _net_per_account(proposed), _net_per_account(original)
  original_moves = False
  for account, net in original_nets.items():
    if math.fabs(net) >= 0.005:
      original_moves = True
    if math.fabs(proposed_nets.get(account, 0.0) + net) >= 0.005:
      return False
  if any(account not in original_nets and math.fabs(net) >= 0.005 for account, net in proposed_nets.items()):
    return False
  return original_moves
