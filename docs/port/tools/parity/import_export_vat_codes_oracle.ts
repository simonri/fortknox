/**
 * What an SIE import suggests of the source system's momskod, recorded by record_import_export_file_formats.py: the
 * basis pairs of the file's vouchers on their mappings, then Fortnox's codes (import_export.api.06).
 */

import { applySourceVatCodes } from "@/lib/import/account-vat-treatment";
import { rcBasisPairsByAccount } from "@/lib/import/rc-basis-pairs";
import type { AccountMapping, SIEVoucher } from "@/lib/import/types";
import { fortnoxVatCodeToTreatment } from "@/lib/providers/fortnox/vat-codes";

export function sourceVatCodes(
  vouchers: SIEVoucher[],
  mappings: AccountMapping[],
  codes: Record<string, string>,
): unknown {
  const pairs = rcBasisPairsByAccount(vouchers);
  const beside = mappings.map((mapping) => {
    const rcBasisPair = pairs.get(mapping.sourceAccount);
    return rcBasisPair ? { ...mapping, rcBasisPair } : mapping;
  });
  return applySourceVatCodes(
    beside,
    new Map(Object.entries(codes)),
    fortnoxVatCodeToTreatment,
  );
}
