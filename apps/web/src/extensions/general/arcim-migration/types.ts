/**
 * Stub of Accounted's src/extensions/general/arcim-migration/types.ts (import_export.api.05): the migration result
 * contract the wizard (ArcimMigrationWorkspace, integrations_core.web.02) imports type-only, copied from the TS.
 * HydrationReport is src/lib/providers/provider-data-fetcher.ts's. The import_export module ports the file (the DTO
 * re-exports, ARCIM_PROVIDERS, the consent types) and keeps these shapes.
 */

/** src/lib/providers/provider-data-fetcher.ts HydrationReport. */
export interface HydrationReport {
  needed: number;
  hydrated: number;
  failed: number;
  skippedForBudget: number;
  abortedBy?: "auth" | "budget";
}

export interface SkipReasons {
  duplicate?: number;
  inactive?: number;
  failed?: number;
  noMatch?: number;
  /** Invoices both issued and settled before the fiscal years the SIE import covers. */
  outsideFiscalYears?: number;
  /** Supplier invoices the provider returned with no amount and no line items. */
  zeroTotal?: number;
}

/** Asset-step skip reasons: `unsupported` counts source assets the mapping cannot represent. */
export interface AssetSkipReasons extends SkipReasons {
  unsupported?: number;
}

/** A migration step that failed against the provider API; `message` is the user-facing Swedish text. */
export interface MigrationStepError {
  step:
    | "companyInfo"
    | "customers"
    | "suppliers"
    | "salesInvoices"
    | "supplierInvoices"
    | "assets"
    | "registrationLinks"
    | "reconciliation";
  /** Structured code when the failure classifies (e.g. PROVIDER_API_MODULE_INACTIVE), else null. */
  code: string | null;
  message: string;
}

/** Per-step outcome for the two invoice registers. */
export interface InvoiceStepResult {
  total: number;
  imported: number;
  skipped: number;
  skipReasons?: SkipReasons;
  fxUnresolved?: number;
  vatUnresolved?: number;
  rowsMismatch?: number;
  rowsUnaccounted?: number;
  creditNotesUnlinked?: number;
  creditNotesLinked?: number;
  hydration?: HydrationReport;
  errorSample?: string;
}

export interface MigrationResults {
  companyInfo?: { imported: boolean };
  customers?: {
    total: number;
    imported: number;
    updated?: number;
    skipped: number;
    skipReasons?: SkipReasons;
    errorSample?: string;
  };
  suppliers?: {
    total: number;
    imported: number;
    skipped: number;
    skipReasons?: SkipReasons;
    errorSample?: string;
  };
  salesInvoices?: InvoiceStepResult;
  supplierInvoices?: InvoiceStepResult;
  assets?: {
    total: number;
    imported: number;
    skipped: number;
    skipReasons?: AssetSkipReasons;
    errorSample?: string;
    scopesMissing?: boolean;
  };
  registrationLinks?: {
    scanned: number;
    linked: number;
    noRef: number;
    refNotFetched: number;
    unresolved: number;
    ambiguous: number;
    amountMismatch: number;
    alreadyLinked: number;
  };
  reconciliation?: {
    scanned: number;
    autoLinked: number;
    ambiguous: number;
    unmatched: number;
  };
  stepErrors?: MigrationStepError[];
}
