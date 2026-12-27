// BatchItem of Accounted's src/lib/collections/batch.ts (invoicing.api.16; there inferred from batchItemSchema), copied
// ahead for the Att göra row (reports.web.01). Invoicing takes the file over.

export interface BatchItem {
  kind: "open" | "start" | "approve_step";
  invoice_id: string;
  /** The open case for start and approve_step; null for open (its case id is derived at commit). */
  case_id: string | null;
  invoice_number: string | null;
  customer_name: string | null;
  due_date: string;
  /** What is still owed (the customer's share) when the batch was staged; a change skips the item. */
  remaining_amount: number;
  /** Where the provider begins (open, start); null for approve_step. */
  start_step: "reminder" | "collection" | null;
  /** The decision an approve_step item answers. */
  decision_kind: "approve_reminder" | "approve_collection_notice" | null;
  /** A reminder fee agreed for this invoice; null where it does not apply (approve_step). */
  reminder_fee_agreed: boolean | null;
  /** Only items whose bank check passed are staged. */
  bank_check: "pass";
}
