/**
 * Web side of Accounted's src/lib/bookkeeping/propose-send-lines.ts (bookkeeping; the API's port is
 * services/api/src/api/bookkeeping/propose_send_lines.py), added by invoicing.web.06 for SendInvoiceDialog. The TS
 * proposed the verifikat in the browser from the server's own builders (buildInvoiceRegistrationLines,
 * buildCreditNoteLines); Fortknox runs them in the API, POST /invoices/send-proposal (api.invoices.editor_reads),
 * instead of a browser copy of lib/bookkeeping/invoice-lines.ts and its helpers, so proposeSendLines answers a
 * promise of the same rows (DECISIONS invoicing.web.06). A foreign invoice with no SEK source answers [], as the TS
 * caught InvoiceFxRateMissingError.
 */
import type { FormLine } from "@/components/bookkeeping/JournalEntryForm";
import type { InvoiceWithRelations } from "@/components/invoices/types";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { EntityType } from "@/types";

export interface ProposeSendLinesInput {
  /** The invoice row with its items, as the dialog holds it. */
  invoice: InvoiceWithRelations;
  entityType: EntityType;
  /**
   * A credit note of a kontantmetod ROT/RUT invoice on the two steps: the
   * kronor of Skatteverket's share its payout booked, 0 before any
   * (getDeductionShareBookedByPayout). The credit reverses the customer's
   * share and that part, as issueCreditNote books it.
   */
  deductionBookedSek?: number | null;
}

/**
 * Propose journal entry lines for an invoice send (accrual method), or for a
 * credit note the reversal of them. A failed request rejects: the caller's
 * load fails rather than showing a verifikat that is not the one booked.
 */
export async function proposeSendLines(
  input: ProposeSendLinesInput,
): Promise<FormLine[]> {
  const response = await apiFetch("/invoices/send-proposal", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const payload = (await response.json()) as { data?: FormLine[] };
  return payload.data ?? [];
}
