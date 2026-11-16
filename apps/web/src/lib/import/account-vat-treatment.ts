import { PortStub } from "@/lib/port-stub";
import type { BASAccount } from "@/lib/reference-data/hooks";
import type { AccountVatTreatment } from "@/lib/vat/account-vat-treatment";
import type { AccountMapping } from "./types";

/**
 * Stub of Accounted's src/lib/import/account-vat-treatment.ts (import_export.api.06): the four functions the
 * migration wizard (ArcimMigrationWorkspace, integrations_core.web.02) applies to the /sie-data mappings. The
 * import_export module ports the file.
 */
export function enrichAccountMappingsWithVat(
  _mappings: AccountMapping[],
  _existingAccounts: BASAccount[],
): AccountMapping[] {
  throw new PortStub(
    "src/lib/import/account-vat-treatment.ts:enrichAccountMappingsWithVat",
  );
}

export function applyVatTreatmentReview(
  _mappings: AccountMapping[],
  _sourceAccount: string,
  _treatment: AccountVatTreatment | null,
  _rate: number | null,
): AccountMapping[] {
  throw new PortStub(
    "src/lib/import/account-vat-treatment.ts:applyVatTreatmentReview",
  );
}

export function enrichChangedAccountMappingWithVat(
  _mappings: AccountMapping[],
  _sourceAccount: string,
  _existingAccounts: BASAccount[],
): AccountMapping[] {
  throw new PortStub(
    "src/lib/import/account-vat-treatment.ts:enrichChangedAccountMappingWithVat",
  );
}

export function applyVatTreatmentReviewAll(
  _mappings: AccountMapping[],
): AccountMapping[] {
  throw new PortStub(
    "src/lib/import/account-vat-treatment.ts:applyVatTreatmentReviewAll",
  );
}
