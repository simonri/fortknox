"""Amounts as the bookkeeping providers state them (port of src/lib/providers/amounts.ts, ported early by
import_export.api.02 for the invoice mappers of entity_mapper).

"This field is not in the payload" is never a number here: a missing `TotalVAT` read as 0 kr moms is an assertion the
source never made. The readers answer None for an absent field, so a caller can tell "the provider says zero" from "the
provider did not say"."""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple

from api.bookkeeping.gross_split import net_vat
from api.common.js_json import js_to_number
from api.money import Number, from_double, round_ore, sum_ore, to_double


def read_number(raw: Mapping[str, Any] | None, keys: Sequence[str]) -> Decimal | None:
  """readNumber: the first present, finite numeric value among `keys`. Providers spell the same quantity differently
  across endpoints, and several serialise decimals as strings; empty strings and nulls are not numbers."""
  if not raw:
    return None
  for key in keys:
    value = raw.get(key)
    if value is None or value == "":
      continue
    if isinstance(value, bool):
      return Decimal(int(value))
    if not isinstance(value, str | int | float | Decimal):
      continue
    number = js_to_number(value) if isinstance(value, str) else to_double(value)
    if math.isfinite(number):
      return from_double(number)
  return None


class ResolvedVat(NamedTuple):
  """The net and VAT a payload yielded, each None when no evidence established it."""

  net: Decimal | None = None
  vat: Decimal | None = None


def resolve_vat_triple(*, gross: Decimal, net: Decimal | None = None, vat: Decimal | None = None) -> ResolvedVat:
  """resolveVatTriple: complete a net/VAT/gross triple from whichever two are known; both None with only a gross.

  The pair always satisfies net + vat == gross. Fortnox's `Total` is the amount after öresavrundning while Net + TotalVAT
  is unrounded, so the two differ by up to 50 öre; the VAT must survive intact (it reaches the momsdeklaration), so the gap
  is absorbed into the net."""
  if vat is not None:
    return ResolvedVat(round_ore(to_double(gross) - to_double(vat)), vat)
  if net is not None:
    return ResolvedVat(net, round_ore(to_double(gross) - to_double(net)))
  return ResolvedVat()


def multiply_if_both_present(a: Number | None, b: Number | None) -> Decimal | None:
  """multiplyIfBothPresent: a line amount from unit price x quantity, None (never 0) when a factor is missing."""
  if a is None or b is None:
    return None
  return round_ore(to_double(a) * to_double(b))


def sum_line_vat(lines: Sequence[Mapping[str, Any]]) -> Decimal | None:
  """sumLineVat: the per-line VAT summed when every line carries an amount; a partial sum would understate the total."""
  if not lines or any(line.get("taxAmount") is None for line in lines):
    return None
  return sum_ore(line["taxAmount"]["value"] for line in lines)


def line_vat_from_percent(line_net: Number, tax_percent: Number | None) -> Decimal | None:
  """lineVatFromPercent: the moms of a line's net, the rate stated as a percent (25) or a fraction (0.25). None when no
  rate was stated: 0 % is a real answer that must not be invented."""
  if tax_percent is None:
    return None
  percent = to_double(tax_percent)
  if not math.isfinite(percent):
    return None
  return from_double(net_vat(to_double(line_net), percent / 100 if percent > 1 else percent))
