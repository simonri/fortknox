// Web copy of Accounted's src/lib/transactions/parts-read.ts (banking.api.19): the shapes GET /transactions/{id}/parts answers with and the batch allocation's prefill. The reads are the API's.
import type { BankTransactionPart } from "@/types";

export interface TransactionPartSuggestedInvoice {
  kind: "customer_invoice" | "supplier_invoice";
  /** invoices.id or supplier_invoices.id, by `kind`. */
  invoice_id: string;
  invoice_number: string | null;
  counterparty_name: string | null;
  remaining_amount: number;
  currency: string;
}

export interface TransactionPartView {
  part_id: string;
  seq: number;
  amount: number;
  currency: string;
  counterparty_name: string | null;
  counterparty_org_number: string | null;
  counterparty_account: string | null;
  reference: string | null;
  invoice_numbers: string[];
  message: string | null;
  suggestion_reason: BankTransactionPart["suggestion_reason"];
  /** The open invoice ingest suggested; null when none, or when it is no longer open. */
  suggested_invoice: TransactionPartSuggestedInvoice | null;
}

/** One allocation of the batch allocation (MatchBatchSchema), as a split prefills it. */
export type BatchAllocationPrefill =
  | { kind: "customer_invoice"; invoice_id: string; amount: number }
  | { kind: "supplier_invoice"; supplier_invoice_id: string; amount: number };

/** What GET /api/transactions/[id]/parts answers. */
export interface TransactionPartsResponse {
  parts: TransactionPartView[];
  /**
   * The batch allocation the split asks for, when ingest marked the row a
   * complete split (potential_match_method = 'bankgiro_split') and every
   * suggested invoice is still open; null otherwise, and the person fills
   * the allocation part by part.
   */
  batch_suggestion: { allocations: BatchAllocationPrefill[] } | null;
}
