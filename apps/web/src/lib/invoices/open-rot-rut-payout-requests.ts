// Fortknox: web copy of Accounted's src/lib/invoices/open-rot-rut-payout-requests.ts (invoicing.api.25); the select is
// GET /transactions/open-rot-rut-payout-requests.

import type { RotRutPayoutRequestCandidate } from "@/lib/invoices/rot-rut-payout-matching";
import { fetchOpenRotRutPayoutRequests } from "@/lib/transactions/page-reads";

/** An open ROT/RUT begäran with the invoices it covers, so the user sees
 *  which fakturor the payout settles. */
export interface OpenRotRutPayoutRequest extends RotRutPayoutRequestCandidate {
  invoices: Array<{
    invoice_number: string | null;
    requested_amount: number | string;
  }>;
}

type OpenRequestRow = RotRutPayoutRequestCandidate & {
  items?: Array<{
    requested_amount: number | string;
    invoice?:
      | { invoice_number: string | null }
      | { invoice_number: string | null }[]
      | null;
  }> | null;
};

/**
 * The company's open begäran om utbetalning, newest first: the requests that
 * can still absorb Skatteverkets payout (an open status and no settlement
 * voucher). The one read behind the transactions list's ROT/RUT match hints
 * and the invoice picker's manual fallback, which each wrote it out before.
 * A handful of rows per company. A failed read answers no requests with the
 * error, for the caller to log: neither surface stops rendering on it.
 */
export async function loadOpenRotRutPayoutRequests(): Promise<{
  requests: OpenRotRutPayoutRequest[];
  error: { message: string } | null;
}> {
  const { data, error } = await fetchOpenRotRutPayoutRequests<OpenRequestRow>();
  if (error) return { requests: [], error };
  const requests = (data ?? []).map((req) => ({
    id: req.id,
    name: req.name,
    deduction_type: req.deduction_type,
    status: req.status,
    requested_total: req.requested_total,
    decided_total: req.decided_total,
    settlement_journal_entry_id: req.settlement_journal_entry_id,
    invoices: (req.items ?? []).map((item) => {
      const invoice = Array.isArray(item.invoice)
        ? item.invoice[0]
        : item.invoice;
      return {
        invoice_number: invoice?.invoice_number ?? null,
        requested_amount: item.requested_amount,
      };
    }),
  }));
  return { requests, error: null };
}
