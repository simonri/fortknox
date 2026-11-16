import { PortStub } from "@/lib/port-stub";
import type { MigrationResults } from "../types";

/**
 * Stub of Accounted's src/extensions/general/arcim-migration/lib/migrate-plan.ts (import_export.api.03): the
 * migration wizard (ArcimMigrationWorkspace, integrations_core.web.02) splits a run into one /migrate request per
 * step and folds the results. The import_export module ports the file and keeps these shapes.
 */
export type MigrateStepKey =
  | "importCompanyInfo"
  | "importCustomers"
  | "importSuppliers"
  | "importSalesInvoices"
  | "importSupplierInvoices"
  | "importAssets";

export interface MigrateRequestBody extends Record<MigrateStepKey, boolean> {
  consentId: string;
  reconcileVouchers: boolean;
  suggestParties: boolean;
}

export interface MigrateRequest {
  step: MigrateStepKey;
  label: string;
  body: MigrateRequestBody;
}

export function buildMigrateRequests(
  _consentId: string,
  _selected: Partial<Record<MigrateStepKey, boolean>>,
): MigrateRequest[] {
  throw new PortStub(
    "src/extensions/general/arcim-migration/lib/migrate-plan.ts:buildMigrateRequests",
  );
}

export function mergeMigrationResults(
  _into: MigrationResults,
  _next: MigrationResults | null | undefined,
): MigrationResults {
  throw new PortStub(
    "src/extensions/general/arcim-migration/lib/migrate-plan.ts:mergeMigrationResults",
  );
}
