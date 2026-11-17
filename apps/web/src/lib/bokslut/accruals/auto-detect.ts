// Types-only stub of Accounted's src/lib/bokslut/accruals/auto-detect.ts (closing.api.01): the suggestion shape the
// periodisering page (bookkeeping.web.02) renders. Closing replaces it with its port.
// Row: docs/port/manifest/stubs/bookkeeping.csv.

import type { EntityType } from "@/types";

export type PeriodiseringSource = "invoice" | "supplier_invoice";
export type PeriodiseringConfidence = "high" | "medium" | "low";

/** The entity types the materiality wording distinguishes between. */
export type PeriodiseringEntityType = EntityType;

export interface PeriodiseringSuggestion {
  /** Underlying source invoice id (invoices.id or supplier_invoices.id). */
  source_invoice_id: string;
  source_type: PeriodiseringSource;
  /** Net amount of the invoice (subtotal: excludes VAT, since VAT is
   *  reported in its own period and not periodiserad). */
  original_amount: number;
  /** Portion of `original_amount` that falls AFTER period_end and should be
   *  reclassified to 17xx / 2970. Rounded to whole krona to match the
   *  manual prepaid/accrued helpers. */
  periodisering_amount: number;
  /** Inclusive ISO start of the parsed service window. */
  parsed_start: string;
  /** Inclusive ISO end of the parsed service window. */
  parsed_end: string;
  confidence: PeriodiseringConfidence;
  /** One-sentence Swedish explanation for the wizard card. */
  reason: string;
  /** Human-readable label of the source (supplier name / customer name +
   *  invoice number) for the wizard card. */
  source_label: string;
  /** Suggested BAS accounts. For supplier invoices: prepaid (1710) ← expense
   *  (the source line's account_number, fallback 5800). For customer
   *  invoices: deferred revenue (2970) ← revenue (3001 default). */
  suggested_prepaid_account: string | null;
  suggested_deferred_account: string | null;
}
