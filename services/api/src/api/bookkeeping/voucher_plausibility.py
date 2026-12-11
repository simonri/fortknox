"""Booking-time plausibility warnings on a verifikat (lib/bookkeeping/voucher-plausibility.ts, bookkeeping.api.16).

Typed stub: only the warning codes lib/api/schemas.ts reads at the f55bc8614 pin (AcknowledgedWarningsSchema),
ported early by platform.delta.03 (stubs/platform.csv).
"""

from typing import Literal, get_args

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
