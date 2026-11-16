/**
 * Oracle for the owner-module values bookkeeping.api.02 copied as stubs (RULINGS 2026-11-15 ruling 1: each stub is
 * pinned to the TS by a parity test): agent's NEEDS_DOC_SOURCE_TYPES (lib/worklist/types.ts) and invoicing's
 * NON_ISSUED_INVOICE_STATUSES (lib/invoices/matchable-statuses.ts), plus bookkeeping's own STANDARD_VOUCHER_SERIES_MAP
 * (key order kept), and closing's DEFAULT_ACCOUNTS_BY_CATEGORY (lib/bokslut/assets/asset-service.ts, copied by
 * bookkeeping.api.03; entries in key order). Recorded into services/api/src/api/tests/parity/bookkeeping/owner_values.expected.json.gz:
 *
 *   echo '{"cases": [{"args": []}]}' > /tmp/fixture.json
 *   node docs/port/tools/parity/run.mjs parity:bookkeeping_owner_values_oracle.ts ownerValues /tmp/fixture.json \
 *     --out services/api/src/api/tests/parity/bookkeeping/owner_values.expected.json.gz
 */

import { DEFAULT_ACCOUNTS_BY_CATEGORY } from "@/lib/bokslut/assets/asset-service";
import { STANDARD_VOUCHER_SERIES_MAP } from "@/lib/bookkeeping/voucher-series-resolver";
import { NON_ISSUED_INVOICE_STATUSES } from "@/lib/invoices/matchable-statuses";
import { NEEDS_DOC_SOURCE_TYPES } from "@/lib/worklist/types";

export function ownerValues(): Record<string, unknown> {
  return {
    NEEDS_DOC_SOURCE_TYPES: [...NEEDS_DOC_SOURCE_TYPES],
    NON_ISSUED_INVOICE_STATUSES: [...NON_ISSUED_INVOICE_STATUSES],
    STANDARD_VOUCHER_SERIES_MAP: Object.entries(STANDARD_VOUCHER_SERIES_MAP),
    DEFAULT_ACCOUNTS_BY_CATEGORY: Object.entries(DEFAULT_ACCOUNTS_BY_CATEGORY),
  };
}
