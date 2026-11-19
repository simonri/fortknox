/**
 * Oracle for the owner-module values banking.web.02 copied as stubs into api.invoices.service (RULINGS 2026-11-15
 * ruling 1: each stub is pinned to the TS by a parity test): invoicing's MATCHABLE_INVOICE_STATUSES and
 * MATCHABLE_SUPPLIER_INVOICE_STATUSES (lib/invoices/matchable-statuses.ts) and OPEN_ROT_RUT_PAYOUT_STATUSES
 * (lib/invoices/rot-rut-payout-matching.ts), in array order. Recorded into
 * services/api/src/api/tests/parity/banking/owner_values.expected.json.gz:
 *
 *   echo '{"cases": [{"args": []}]}' > /tmp/fixture.json
 *   node docs/port/tools/parity/run.mjs parity:banking_owner_values_oracle.ts ownerValues /tmp/fixture.json \
 *     --out services/api/src/api/tests/parity/banking/owner_values.expected.json.gz
 */

import {
  MATCHABLE_INVOICE_STATUSES,
  MATCHABLE_SUPPLIER_INVOICE_STATUSES,
} from "@/lib/invoices/matchable-statuses";
import { OPEN_ROT_RUT_PAYOUT_STATUSES } from "@/lib/invoices/rot-rut-payout-matching";

export function ownerValues(): Record<string, unknown> {
  return {
    MATCHABLE_INVOICE_STATUSES: [...MATCHABLE_INVOICE_STATUSES],
    MATCHABLE_SUPPLIER_INVOICE_STATUSES: [
      ...MATCHABLE_SUPPLIER_INVOICE_STATUSES,
    ],
    OPEN_ROT_RUT_PAYOUT_STATUSES: [...OPEN_ROT_RUT_PAYOUT_STATUSES],
  };
}
