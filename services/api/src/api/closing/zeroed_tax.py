"""Why a previewed bolagsskatt is 0 kr (src/lib/bokslut/zeroed-tax.ts)."""

from collections.abc import Mapping
from typing import Any, NamedTuple

OPTIONAL_DISPOSITIONS = frozenset({"overavskrivningar", "periodiseringsfond_avsattning"})
"""Dispositions the company may skip: överavskrivningar (IL 18 kap.) and the avsättning to periodiseringsfond (IL 30 kap.) are
maximums, not duties. An återföring can be mandatory (the sixth year) and SLP is a tax owed on pension costs, so neither is a
way to pay bolagsskatt this year instead."""


class ZeroedTaxExplanation(NamedTuple):
  # The proposals that take the tax to 0 kr, each with what it takes off the result.
  zeroed_by: list[dict[str, Any]]
  # The tax with none of the pending proposals booked, or None when one of them is not optional: the ledger's figure then is not
  # what skipping the optional ones gives.
  tax_without: Any
  # True when at least one of them is optional, so skipping it is a way to pay tax this year.
  can_skip: bool


def explain_zeroed_tax(basis: Mapping[str, Any] | None) -> ZeroedTaxExplanation | None:
  """Why the previewed bolagsskatt is 0 kr when the ledger as it stands carries tax (accounted#180), or None when no proposal is
  what zeroes it. `basis` is the dispositions proposal's `taxBasis`."""
  if not basis or not basis["zeroedBy"]:
    return None
  return ZeroedTaxExplanation(
    zeroed_by=basis["zeroedBy"],
    tax_without=basis["taxAsBooked"] if all(p["kind"] in OPTIONAL_DISPOSITIONS for p in basis["pending"]) else None,
    can_skip=any(p["kind"] in OPTIONAL_DISPOSITIONS for p in basis["zeroedBy"]),
  )
