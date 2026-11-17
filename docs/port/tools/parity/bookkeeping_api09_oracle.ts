/**
 * Oracle for bookkeeping.api.09: the owner values of lib/bookkeeping/vat-entries.ts (REVERSE_CHARGE_KINDS,
 * REVERSE_CHARGE_TREATMENT_KINDS, DEFAULT_REVERSE_CHARGE_KIND, RC_BASIS_OFFSET_ACCOUNT and the sorted
 * RC_BASIS_ACCOUNTS, REVERSE_CHARGE_VAT_ACCOUNTS and GENERATED_VAT_ACCOUNTS sets), lib/bookkeeping/vat-registration.ts
 * (NO_VAT_TREATMENT) and lib/bookkeeping/voucher-series-resolver.ts (VOUCHER_SERIES_PRESETS), and two
 * thin wrappers: buildVoucherSeriesOptions (its Iterable recorded from an array) and voucherSeriesLabel with its
 * optional labels left out when `omit` is set. The plain functions are recorded straight from their modules. Recorded by
 * docs/port/tools/parity/record_bookkeeping_api09.py.
 */

import {
  DEFAULT_REVERSE_CHARGE_KIND,
  GENERATED_VAT_ACCOUNTS,
  RC_BASIS_ACCOUNTS,
  RC_BASIS_OFFSET_ACCOUNT,
  REVERSE_CHARGE_KINDS,
  REVERSE_CHARGE_TREATMENT_KINDS,
  REVERSE_CHARGE_VAT_ACCOUNTS,
} from "@/lib/bookkeeping/vat-entries";
import { NO_VAT_TREATMENT } from "@/lib/bookkeeping/vat-registration";
import {
  buildVoucherSeriesOptions,
  VOUCHER_SERIES_PRESETS,
  voucherSeriesLabel,
} from "@/lib/bookkeeping/voucher-series-resolver";

export function ownerValues(): unknown {
  return {
    REVERSE_CHARGE_KINDS: [...REVERSE_CHARGE_KINDS],
    DEFAULT_REVERSE_CHARGE_KIND,
    RC_BASIS_ACCOUNTS: [...RC_BASIS_ACCOUNTS].sort(),
    RC_BASIS_OFFSET_ACCOUNT,
    REVERSE_CHARGE_VAT_ACCOUNTS: [...REVERSE_CHARGE_VAT_ACCOUNTS].sort(),
    GENERATED_VAT_ACCOUNTS: [...GENERATED_VAT_ACCOUNTS].sort(),
    NO_VAT_TREATMENT,
    REVERSE_CHARGE_TREATMENT_KINDS: Object.entries(
      REVERSE_CHARGE_TREATMENT_KINDS,
    ),
    VOUCHER_SERIES_PRESETS: VOUCHER_SERIES_PRESETS.map((p) => [
      p.letter,
      p.label,
    ]),
  };
}

export function seriesOptions(
  labels: Record<string, string> | null,
  extra: unknown[],
): unknown {
  return buildVoucherSeriesOptions(labels, extra);
}

export function seriesLabel(
  letter: string,
  labels: Record<string, string> | null,
  omit: boolean,
): unknown {
  return omit ? voucherSeriesLabel(letter) : voucherSeriesLabel(letter, labels);
}
