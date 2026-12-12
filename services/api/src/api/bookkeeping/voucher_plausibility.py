"""Booking-time plausibility warnings on a verifikat (lib/bookkeeping/voucher-plausibility.ts, bookkeeping.api.16).

Typed stub: only the warning codes lib/api/schemas.ts reads at the f55bc8614 pin (AcknowledgedWarningsSchema),
ported early by platform.delta.03 (stubs/platform.csv), and check_voucher_plausibility as a non-raising stub for
bookkeeping.delta.03's voucher warnings guard (stubs/bookkeeping.csv): it answers no warnings, so a posting goes
through as it did before the pin; bookkeeping.api.16 ports the checks.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

type VoucherWarningCode = Literal[
  "INPUT_VAT_ABOVE_RATE",
  "OUTPUT_VAT_ABOVE_RATE",
  "INPUT_VAT_ON_OUTPUT_ACCOUNT",
  "REVERSE_CHARGE_ONE_SIDED",
  "REVENUE_DEBITED_IN_PURCHASE",
  "POSSIBLE_DUPLICATE_VOUCHER",
  "BANK_MOVEMENT_ALREADY_BOOKED",
  "VAT_PERIOD_ALREADY_FILED",
  "VAT_OF_MOVED_CORRECTION",
  "OPEN_INVOICE_COVERS_POSTING",
  "REVERSE_CHARGE_BASIS_TWICE",
]
VOUCHER_WARNING_CODES: tuple[VoucherWarningCode, ...] = get_args(VoucherWarningCode.__value__)


def check_voucher_plausibility(lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """checkVoucherPlausibility: the warnings a verifikat's own lines raise (VAT above the rate, a revenue account
  debited in a purchase, a one-sided reverse charge). Non-raising stub: no warnings."""
  return []
