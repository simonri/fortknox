/**
 * Oracle for bookkeeping.api.09: the owner values of lib/bookkeeping/vat-entries.ts (REVERSE_CHARGE_KINDS,
 * REVERSE_CHARGE_TREATMENT_KINDS) and lib/bookkeeping/voucher-series-resolver.ts (VOUCHER_SERIES_PRESETS), and two
 * thin wrappers: buildVoucherSeriesOptions (its Iterable recorded from an array) and voucherSeriesLabel with its
 * optional labels left out when `omit` is set. The plain functions are recorded straight from their modules. Recorded by
 * docs/port/tools/parity/record_bookkeeping_api09.py.
 */

import {
  REVERSE_CHARGE_KINDS,
  REVERSE_CHARGE_TREATMENT_KINDS,
} from "@/lib/bookkeeping/vat-entries";
import {
  buildVoucherSeriesOptions,
  VOUCHER_SERIES_PRESETS,
  voucherSeriesLabel,
} from "@/lib/bookkeeping/voucher-series-resolver";

export function ownerValues(): unknown {
  return {
    REVERSE_CHARGE_KINDS: [...REVERSE_CHARGE_KINDS],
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
