"use client";

import type { TheaterModel } from "@/lib/import/theater-model";
import type { AccountMapping, ImportPreview } from "@/lib/import/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/ImportReviewStep.tsx (import_export.web.03)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
export interface ImportExecuteOptions {
  createFiscalPeriod: boolean;
  importOpeningBalances: boolean;
  importTransactions: boolean;
  updateAccountNames: boolean;
  voucherSeries: string;
  /** Series for the Ingående balanser voucher. Defaults to one the file's
   *  own vouchers do not use, so their numbering is never shifted (#1882). */
  openingBalanceSeries: string;
  markImportedNoDocRequired: boolean;
  /** The file's #ORGNR is not the company's and the user confirmed it.
   *  The server refuses such a file without it (submitSIEJob). */
  confirmOrgNumberMismatch?: boolean;
}

interface ImportReviewStepProps {
  preview: ImportPreview;
  mappings: AccountMapping[];
  onExecute: (options: ImportExecuteOptions) => Promise<void>;
  onBack: () => void;
  isLoading: boolean;
  /** Client-parsed graph model for the import theater; null falls back to
   *  the plain spinner takeover (parse failed, oversized file, or pending). */
  theaterModel?: TheaterModel | null;
  /** Why the execute request was refused (closed admission, validation).
   *  Rendered beside the action row: the wizard stays on this step after a
   *  rejection, so a message anywhere else is never seen. */
  error?: string | null;
  /** The preview step's "only the accounts the file uses" switch is on (#63). */
  onlyUsedAccounts?: boolean;
  /** An append whose plan refuses it, or is still being read (issue #108): nothing to submit. */
  blocked?: boolean;
  /** The import this one replaces ("Ersätt tidigare import"): its IB
   *  voucher is stornoed before this import books, so it does not count. */
  replacingImportId?: string | null;
}

export default function ImportReviewStep(_props: ImportReviewStepProps): never {
  throw new PortStub("src/components/import/ImportReviewStep.tsx:default");
}
