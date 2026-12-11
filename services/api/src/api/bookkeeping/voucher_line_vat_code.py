"""A konteringsrad's momskod on the voucher API (lib/bookkeeping/voucher-line-vat-code.ts, bookkeeping.api.16).

Typed stub: only the kinds and rates lib/api/schemas.ts reads at the f55bc8614 pin (VoucherLineVatCodeSchema),
ported early by platform.delta.03 (stubs/platform.csv). The kinds are REVERSE_CHARGE_KINDS of
lib/bookkeeping/vat-entries.ts.
"""

from typing import Literal, get_args

type VoucherLineVatKind = Literal["eu_goods", "eu_services", "non_eu_services", "domestic_services"]
VOUCHER_LINE_VAT_KINDS: tuple[VoucherLineVatKind, ...] = get_args(VoucherLineVatKind.__value__)
VOUCHER_LINE_VAT_RATES: tuple[float, ...] = (0.25, 0.12, 0.06)
