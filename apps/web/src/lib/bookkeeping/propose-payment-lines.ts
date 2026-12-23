/**
 * Web copy, in part, of Accounted's src/lib/bookkeeping/propose-payment-lines.ts (bookkeeping; the API's port is
 * services/api/src/api/bookkeeping/propose_payment_lines.py), copied by invoicing.web.05 for PaymentBookingDialog.
 * ProposePaymentLinesInput and resolveInvoicePaymentSourceType are verbatim. proposePaymentLines runs in the API,
 * POST /invoices/payment-proposal (api.invoices.editor_reads), instead of a browser copy of the kontantmetoden line
 * builder (lib/bookkeeping/invoice-lines.ts and its helpers): it answers a promise of the same rows, and a
 * foreign-currency invoice with no rate rejects with an Error carrying INVOICE_FX_RATE_MISSING, as the TS threw
 * InvoiceFxRateMissingError (DECISIONS invoicing.web.05).
 */
import type { FormLine } from "@/components/bookkeeping/JournalEntryForm";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { EntityType, InvoiceItem, VatTreatment } from "@/types";

export interface ProposePaymentLinesInput {
  invoice: {
    id: string;
    invoice_number: string | null;
    /** The customer's name, for the payment line text as the other doors book it. */
    customer_name?: string | null;
    total: number;
    total_sek?: number | null;
    subtotal: number;
    subtotal_sek?: number | null;
    vat_amount: number;
    vat_amount_sek?: number | null;
    currency: string;
    exchange_rate?: number | null;
    vat_treatment: VatTreatment;
    /** #2906: goods delivered abroad preview on 3105 / 3108, as they book. */
    delivery_country?: string | null;
    items?: InvoiceItem[];
    /** Per-invoice öresavrundning override; null = inherit the company setting. */
    ore_rounding?: boolean | null;
    /**
     * ROT/RUT-avdrag (fakturamodellen), invoice currency. The customer pays
     * total minus this; the rest is a receivable on Skatteverket (1513) that
     * was debited at issue (accrual) or is debited at payment (cash method).
     * The proposal must therefore never expect the deduction on the bank leg:
     * doing so is what made every ROT/RUT invoice fail the overpayment guard.
     */
    deduction_total?: number | null;
    /**
     * The part of the deduction Skatteverket refused and that a
     * rot_rut_reclaim voucher moved back onto the customer (debit 1510).
     * When set, the invoice's remaining is a plain 1510 fordran again and the
     * remaining-aware proposal applies to it.
     */
    deduction_reclaimed_total?: number | null;
    /**
     * Dimensions PR7: the invoice's default bag. The payment dialog always
     * submits its (editable) lines, so the preview IS the booked entry and
     * must carry the tag like the generator path does: stamped on every
     * clearing line; on the kontantmetoden entry each line carries the bag
     * buildInvoiceCashLines gives it (an item's own tag merged over this one).
     */
    default_dimensions?: Record<string, string> | null;
    /**
     * Prior-payment state (#1717). When a partial payment exists the proposal
     * must clear what actually remains, not the full total: a full-total
     * proposal is rejected server-side with MATCH_AMOUNT_EXCEEDS_REMAINING,
     * which left invoices stuck in partially_paid with an öre remaining.
     * Absent or fully-unpaid values keep the proposal identical to before.
     */
    paid_amount?: number | null;
    remaining_amount?: number | null;
    /**
     * What 1510 carries (carriedSekOf): for a foreign invoice, and for a SEK
     * invoice whose issue verifikat booked the öresavrundning. The proposal
     * clears exactly that, so nothing is stranded on a paid invoice and the öre
     * are not booked twice.
     */
    carried_sek?: number | null;
  };
  accountingMethod: "accrual" | "cash";
  entityType: EntityType;
  /**
   * The account the money landed on. Required at f55bc8614; the API books 1930
   * without one until invoicing brings PaymentBookingDialog there.
   */
  paymentAccount?: string;
  exchangeRateDifference?: number;
  /**
   * company_settings.ore_rounding. Combined with the per-invoice override via
   * getDisplayTotal (SEK only, default-on) to decide whether the proposal
   * expects the customer to pay the rounded "Att betala" from the PDF: then
   * the bank leg is the rounded amount and 3740 carries the residual.
   */
  companyOreRounding?: boolean;
}

/**
 * Resolve the journal_entries.source_type used when booking an invoice payment.
 *
 * Mirrors the branching in app/api/invoices/[id]/mark-paid/route.ts: revenue is
 * only recognised at payment (kontantmetoden / invoice_cash_payment) when the
 * invoice has no prior issuance verifikat AND the company is on the cash method.
 * Otherwise the payment clears the receivable (invoice_paid).
 *
 * Shared so the dialog's voucher preview and the route's actual booking always
 * resolve the same series: they must not drift.
 */
export function resolveInvoicePaymentSourceType(opts: {
  invoiceAlreadyBooked: boolean;
  accountingMethod: "accrual" | "cash";
}): "invoice_cash_payment" | "invoice_paid" {
  const useCashEntry =
    !opts.invoiceAlreadyBooked && opts.accountingMethod === "cash";
  return useCashEntry ? "invoice_cash_payment" : "invoice_paid";
}

/**
 * Propose journal entry lines for an invoice payment.
 *
 * Accrual: Debit paymentAccount, Credit 1510, optional exchange rate diff.
 * Cash: the kontantmetoden entry of buildInvoiceCashLines.
 */
export async function proposePaymentLines(
  input: ProposePaymentLinesInput,
): Promise<FormLine[]> {
  const response = await apiFetch("/invoices/payment-proposal", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  const payload = (await response.json().catch(() => null)) as {
    data?: FormLine[];
    error?: { code?: string; message?: string; message_en?: string } | string;
  } | null;
  if (!response.ok || !payload?.data) {
    const error = payload?.error;
    if (error && typeof error === "object" && error.code) {
      throw Object.assign(new Error(error.message_en ?? error.message ?? ""), {
        code: error.code,
      });
    }
    throw new Error(typeof error === "string" ? error : "");
  }
  return payload.data;
}
