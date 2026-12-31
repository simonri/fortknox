/**
 * Oracle for webshops.api.06: the daily takings voucher and the day's status and review reasons
 * (lib/pos-sales/evaluate.ts). Recorded by docs/port/tools/parity/record_webshops_pos_evaluate.py.
 */

import { buildPosDayEntry, evaluatePosDay } from "@/lib/pos-sales/evaluate";
import { resolvePosSalesSettings } from "@/lib/pos-sales/settings";

export function posDayVouchers(day: any, stored: any) {
  const settings = resolvePosSalesSettings(stored);
  return {
    entry: buildPosDayEntry(day, settings),
    evaluation: evaluatePosDay(day, settings),
  };
}
