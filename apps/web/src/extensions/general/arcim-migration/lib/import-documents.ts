/**
 * Stub of Accounted's src/extensions/general/arcim-migration/lib/import-documents.ts (import_export.api.17): the result
 * shapes of one underlag slice that the browser reads (arcim-document-import-flow, document-import-run), copied from
 * the TS. UnresolvedRefReason is src/lib/documents/voucher-ref-resolver.ts's and ProviderRefusalReason
 * src/lib/providers/with-provider-call.ts's, spelled here as the TS spells them. The import_export module ports the
 * file and replaces this one.
 */

type ProviderRefusalReason = "license" | "permission";

/** src/lib/documents/voucher-ref-resolver.ts UnresolvedRefReason. */
type UnresolvedRefReason =
  | "no_fiscal_year"
  | "no_verifikat"
  | "only_reversed"
  | "several_posted";

export interface ImportDocumentsResult {
  provider: string;
  scanned: number;
  linked: number;
  skipped: number;
  unmatched: number;
  failed: number;
  locked: number;
  lockedPeriods: string[];
  dryRun: boolean;
  unmatchedSamples: {
    uploadId: string;
    voucher: string;
    date: string;
    reason: UnmatchedReason;
  }[];
  total: number;
  partial: boolean;
  nextCursor: string | null;
  customerInvoicePdfs?: CustomerInvoiceCopyCounts;
  unreachableSources: UnreachableAttachmentSource[];
}

/** Why an attachment was counted as unmatched. */
export type UnmatchedReason =
  | "no_voucher_ref"
  | "date_mismatch"
  | UnresolvedRefReason;

export interface CustomerInvoiceCopyCounts {
  scanned: number;
  linked: number;
  invoiceOnly: number;
  skipped: number;
  locked: number;
  failed: number;
  refused: number;
}

/** Fortnox scopes behind the document import (Fortnox's scope table). */
export type FortnoxDocumentScope =
  | "archive"
  | "connectfile"
  | "supplierinvoice"
  | "invoice";

export interface UnreachableAttachmentSource {
  source: "supplier_invoice_files" | "customer_invoice_files";
  scope: FortnoxDocumentScope;
  reason: ProviderRefusalReason | "error";
  providerMessage: string | null;
}
