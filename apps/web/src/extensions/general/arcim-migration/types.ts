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
  /**
   * Invoices outside the fiscal years the SIE import covers: issued and
   * settled before them, or issued after them (crm#1660). Never fetched in
   * detail, never inserted: their ledger is not here.
   */
  outsideFiscalYears?: number;
  /** Supplier invoices the provider returned with no amount and no line items. */
  zeroTotal?: number;
  /**
   * Skipped records whose reason the result does not carry. The provider
   * migration job reports state 'skipped' per resource without grouping it by
   * the chunk's receipt reason (provider_migration_counts), so the wizard can
   * count them but not say which reason each had (agent feedback seq 939430).
   */
  reasonUnknown?: number;
}

/** Asset-step skip reasons: `unsupported` counts source assets the mapping cannot represent. */
export interface AssetSkipReasons extends SkipReasons {
  unsupported?: number;
  /**
   * Assets imported on their category default accounts because the source
   * type could not be resolved, or resolved ambiguously. Not a skip: the
   * asset is in the register, but on accounts the source did not confirm, so
   * the register may not tie to the ledger until someone looks.
   */
  typeUnresolved?: number;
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
  /**
   * The run listed Fortnox's paid supplier invoices too, on the member's
   * request, so the "unpaid only" note does not apply (crm#1114).
   */
  paidIncluded?: boolean;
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
