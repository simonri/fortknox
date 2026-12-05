import type { BookingTemplate } from "@/lib/bookkeeping/booking-templates";
import type { VatTreatment } from "@/types";

/**
 * Type stub of Accounted's src/lib/bookkeeping/proposal-preview.ts (bookkeeping.api.15): the body of POST
 * /api/bookkeeping/proposal-preview that useProposalPreview sends (web_shell.web.06). The request union is the TS's
 * own; the categorize body (transactions' CategorizeInput) is opaque until its owner ports it. The preview itself is
 * server code and comes with the route.
 */

/** One debit/credit pair booked as money out: an utlägg's cost against its liability. */
export interface ProposalPreviewPair {
  debit_account: string;
  credit_account: string;
  vat_treatment: VatTreatment | null;
  reverse_charge_supplier_type?: BookingTemplate["reverse_charge_supplier_type"];
}

export type ProposalPreviewRequest =
  | { transaction_id: string; booking: Record<string, unknown> }
  | { amount: number; template_id: string }
  | { amount: number; pair: ProposalPreviewPair };
