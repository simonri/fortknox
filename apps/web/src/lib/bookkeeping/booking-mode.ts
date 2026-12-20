/**
 * Copy of Accounted's src/lib/bookkeeping/booking-mode.ts (bookkeeping; the server port is
 * services/api/src/api/bookkeeping/booking_mode.py), in part: booksInvoicesOnIssue, InvoiceBookingMoment and
 * invoiceBookingMoment, copied by parties.web.03 for SupplierInvoiceReviewContent; CustomerCreditNoteOriginal and
 * creditNoteNeedsJournalEntry, copied by invoicing.web.01 for the invoice detail page. The cash-partial guard is
 * server-side only.
 *
 * #967 "Registrera men bokför inte": whether issuing an invoice (registering
 * a supplier invoice, sending a customer invoice) books it inline.
 *
 * Inline booking happens only under faktureringsmetoden (accrual) with
 * defer_invoice_booking off. Kontantmetoden companies never book at issue
 * (they book at payment), and deferred companies book via the explicit
 * "Bokför" routes (POST /api/supplier-invoices/[id]/book,
 * POST /api/invoices/[id]/book) instead.
 *
 * The payment flows route on whether a live journal-entry link exists, but
 * only kontantmetoden books the whole invoice at payment. Under
 * faktureringsmetoden a payment is a clearing (2440 or 1510), so an invoice
 * still unbooked when it is settled is booked first through the Bokför step:
 * a supplier invoice's registration, a customer invoice's sale.
 */
export function booksInvoicesOnIssue(
  settings:
    | {
        accounting_method?: string | null;
        defer_invoice_booking?: boolean | null;
      }
    | null
    | undefined,
): boolean {
  // No settings row: match the historical default (accrual, book at issue).
  if (!settings) return true;
  return (
    (settings.accounting_method || "accrual") === "accrual" &&
    !settings.defer_invoice_booking
  );
}

/**
 * When an invoice's own verifikat is posted, for the surfaces that describe
 * it before the user confirms (review dialogs, ready lines). Derived from
 * booksInvoicesOnIssue so a UI never re-derives it from accounting_method:
 *
 * - 'issue': faktureringsmetoden, posted at registration (or send).
 * - 'payment': kontantmetoden, posted when the invoice is paid, as one cash
 *   entry with no 2440/1510 leg. Wins over the defer flag.
 * - 'manual': defer_invoice_booking, posted by the explicit Bokför step.
 */
export type InvoiceBookingMoment = "issue" | "payment" | "manual";

export function invoiceBookingMoment(
  settings: Parameters<typeof booksInvoicesOnIssue>[0],
): InvoiceBookingMoment {
  if (booksInvoicesOnIssue(settings)) return "issue";
  return settings?.accounting_method === "cash" ? "payment" : "manual";
}

/** The booked-ness signals on a customer invoice being credited. */
export interface CustomerCreditNoteOriginal {
  /** Set once the sale reached the ledger, at issue or at payment. */
  journal_entry_id?: string | null;
  status?: string | null;
  paid_at?: string | null;
  paid_amount?: number | null;
}

/**
 * Whether a customer credit note must post a reversing verifikat.
 *
 * The test is "did the original reach the ledger", not "which accounting
 * method is configured". Under faktureringsmetoden the sale was booked at
 * issue, so the reversal always applies. Under kontantmetoden nothing is
 * booked at issue, and skipping the credit note is correct while the invoice
 * is still unpaid: there is no entry to reverse and recognition waits for
 * cash. Once the invoice has been PAID, the payment verifikat already booked
 * the revenue and the utgående moms (26xx, rutorna 10-12). Leaving that
 * un-reversed overstates both for as long as the credit stands, and the
 * original is marked 'credited' with no accounting trace at all, so nothing
 * links a later refund back to it. ML 17 kap: the seller reduces utgående
 * moms in the credit note's period.
 *
 * createCreditNoteJournalEntry's shape works for both cases: the 1510 credit
 * leaves the refund owed to the customer on kundfordringar, which the outgoing
 * refund payment clears, exactly as the supplier side leaves a 2440 debit.
 */
export function creditNoteNeedsJournalEntry(
  accountingMethod: string,
  original: CustomerCreditNoteOriginal | null | undefined,
): boolean {
  if ((accountingMethod || "accrual") === "accrual") return true;
  if (!original) return false;
  return (
    !!original.journal_entry_id ||
    original.status === "paid" ||
    !!original.paid_at ||
    Math.round(Math.abs(original.paid_amount ?? 0) * 100) !== 0
  );
}
