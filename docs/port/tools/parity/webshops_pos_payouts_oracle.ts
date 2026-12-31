/**
 * Oracle for webshops.api.06: which bank rows are the till's money (lib/pos-sales/payout-match.ts) and what an open
 * row's wording says (lib/pos-sales/payout-proposals.ts). Recorded by docs/port/tools/parity/record_webshops_pos_payouts.py.
 */

import { matchPosPayouts } from "@/lib/pos-sales/payout-match";
import {
  namesCounterparty,
  receiptPaidOn,
  saysSwish,
} from "@/lib/pos-sales/payout-proposals";

export function posPayoutMatches(input: any) {
  return [...matchPosPayouts(input)].map(([id, match]) => ({ id, ...match }));
}

export function posRowWording(row: any, paidAt: any) {
  return {
    names: namesCounterparty(row),
    swish: saysSwish(row),
    paidOn: receiptPaidOn(paidAt, "2026-10-06"),
  };
}
