import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/extensions/general/arcim-migration/lib/mapping-step.ts (import_export.api.03): whether the
 * migration wizard (ArcimMigrationWorkspace, integrations_core.web.02) may skip its account mapping page. The
 * import_export module ports the file (with src/lib/import/sie-preview-mappings.ts obsAccountsOf).
 */

/** The fields of a /sie-data mapping row, after the wizard's VAT enrichment, that this reads. */
export interface MappingStepRow {
  sourceAccount: string;
  targetAccount: string;
  matchType: string;
  requiresVatTreatmentReview?: boolean;
  vatTreatmentReviewed?: boolean;
}

export function canSkipMappingStep(
  _rows: readonly MappingStepRow[],
  _counts: { unmapped: number; allImported?: boolean },
): boolean {
  throw new PortStub(
    "src/extensions/general/arcim-migration/lib/mapping-step.ts:canSkipMappingStep",
  );
}
