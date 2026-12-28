import type { AccountVatTreatment } from "@/lib/vat/account-vat-treatment";

/**
 * Stub of Accounted's src/lib/import/types.ts (import_export.api.12): the shapes the migration wizard
 * (ArcimMigrationWorkspace, integrations_core.web.02) reads, copied from the TS. ParsedSIEFile is opaque here: the
 * wizard only hands it to buildTheaterModel. ImportNotice (src/lib/import/notices.ts) is typed loosely. The
 * import_export module ports the file and keeps these shapes.
 */

export type AccountMatchType =
  | "exact"
  | "name"
  | "class"
  | "manual"
  | "bas_range";

/** Opaque until import_export ports the parser's types. */
export type ParsedSIEFile = Record<string, unknown>;

/** src/lib/import/notices.ts ImportNotice, loosely. */
export type ImportNotice = Record<string, unknown>;

/** One set of basis legs a file's vouchers book beside a cost account. */
export interface RcBasisPairShape {
  /** The basis legs, ascending: 44xx/45xx accounts opposite the offset. */
  legs: string[];
  /** The offsets they balance, ascending: 4598, or a chart's own 4599. */
  offsets: string[];
  /** How many vouchers book the account beside these legs. */
  vouchers: number;
  /** The latest of those vouchers' dates, in epoch milliseconds. */
  lastAt: number;
  /**
   * The latest date among those that also book reverse-charge output VAT
   * (2614/2624/2634), absent when none does. Where the legs report nothing in
   * ruta 20-24, such a purchase is reported by the account's momskod alone.
   */
  lastSelfAssessedAt?: number;
}

/**
 * How a file's vouchers book the reverse-charge basis beside one cost account,
 * read by rcBasisPairsByAccount (rc-basis-pairs.ts). Raw: whether a pair
 * reports ruta 20-24 at all depends on the momskod its legs get, which only
 * the mapping set knows (rcBasisPairFinding). See AccountMapping.rcBasisPair.
 */
export interface RcBasisPairEvidence {
  pairs: RcBasisPairShape[];
  /**
   * The latest date of a voucher that reports the basis on the account itself
   * (reverse-charge output VAT, no pair at all), in epoch milliseconds; absent
   * when none does.
   */
  ownBasisLastAt?: number;
}

export interface AccountMapping {
  sourceAccount: string;
  sourceName: string;
  targetAccount: string;
  targetName: string;
  confidence: number; // 0-1
  matchType: AccountMatchType;
  isOverride: boolean; // User manually set this
  defaultVatTreatment?: AccountVatTreatment | null;
  defaultVatRate?: number | null;
  vatTreatmentSuggested?: boolean;
  vatTreatmentReviewed?: boolean;
  requiresVatTreatmentReview?: boolean;
  /**
   * The source system's own momskod for this account, verbatim (e.g. "MP1"),
   * shown in the mapping step so the user can check the translation against
   * the chart they know. Set whenever the provider reported one, translated
   * or not.
   */
  providerVatCode?: string | null;
  /**
   * providerVatCode translated to a treatment, or null when the code has no
   * equivalent. A fact about the source account, not the row's current
   * value: enrichAccountMappingsWithVat derives the suggestion from it every
   * time the row returns to an identity mapping, so a remap and back does
   * not lose it.
   */
  providerVatTreatment?: AccountVatTreatment | null;
  /**
   * The file's vouchers book this account beside a separate basis pair (a
   * 44xx/45xx basis leg and its 4598/4599 offset). Where the legs report ruta
   * 20-24, a reverse-charge momskod on this account would report those
   * purchases a second time (crm#1096). A fact about the source account, set
   * by prepareSIEPreviewMappings from the file and absent when there is none.
   */
  rcBasisPair?: RcBasisPairEvidence;
}

export interface ImportResultDetails {
  /** Fiscal year this import covers */
  fiscalYear?: { start: string; end: string };

  /** Breakdown of skipped vouchers by reason */
  skippedVouchers?: {
    unbalanced: number;
    unmapped: number;
    singleLine: number;
    empty: number;
    total: number;
    /**
     * The source accounts behind `unmapped`, with how many vouchers each one
     * excluded. Absent when `unmapped` is 0 and on results recorded before
     * this field existed.
     */
    unmappedAccounts?: Array<{ account: string; vouchers: number }>;
  };

  /** Opening balance imbalance info */
  openingBalance?: {
    /** SEK amount of the imbalance (0 if balanced) */
    imbalance: number;
    /** Why the imbalance exists */
    explanation: "unallocated_result" | "excluded_accounts" | "rounding" | null;
    /** Account the difference was booked to */
    bookedToAccount: string | null;
  };

  /** Migration adjustment entry info */
  migrationAdjustment?: {
    created: boolean;
    accountsAdjusted: number;
  };

  /** Why the file's #IB was not booked as its own IB voucher. */
  openingBalanceSkipped?: "prior_activity";

  /**
   * Non-latest fiscal years whose P&L doesn't net to zero: their result was
   * never transferred to equity.
   */
  untransferredResults?: Array<{
    fiscal_period_id: string;
    period_name: string;
    /** Class 3-8 net (credit-positive = profit), rounded to öre. */
    pl_net: number;
  }>;

  /** Number of batches that needed retries (0 = clean run) */
  retriedBatches: number;

  /** Number of batches that still failed after all retries */
  failedBatches: number;
}

export interface ImportResult {
  success: boolean;

  // What was created
  importId: string | null;
  fiscalPeriodId: string | null;
  openingBalanceEntryId: string | null;
  journalEntriesCreated: number;
  journalEntryIds: string[];
  journalEntryIdsTruncated?: boolean;

  accountsCreated?: number;
  accountsRenamed?: number;

  // Issues
  errors: string[];
  warnings: string[];
  notices?: ImportNotice[];

  // Structured details for UI (populated alongside warnings for backwards compat)
  details?: ImportResultDetails;

  replacedPriorImport?: { importId: string; deletedEntries: number } | null;

  nextPeriodIBResync?: {
    nextPeriodId: string;
    nextPeriodName: string;
    stornoEntryId: string;
    newOpeningBalanceEntryId: string;
  } | null;

  nextPeriodIBResyncSkipped?: { reason: string; nextPeriodName: string } | null;
  nextPeriodOpeningBalanceReview?: {
    nextPeriodId: string;
    nextPeriodName: string;
    openingBalanceEntryId: string;
    importId: string;
    reviewToken: string;
    reason: "import" | "undo";
  } | null;

  dimensionsImported?: {
    dimensions: number;
    values: number;
    taggedLines: number;
    toggleEnabled: boolean;
  } | null;
}
