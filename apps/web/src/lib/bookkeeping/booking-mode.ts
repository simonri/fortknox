/**
 * Copy of Accounted's src/lib/bookkeeping/booking-mode.ts (bookkeeping; the server port is
 * services/api/src/api/bookkeeping/booking_mode.py), in part: booksInvoicesOnIssue, InvoiceBookingMoment and
 * invoiceBookingMoment, copied by parties.web.03 for SupplierInvoiceReviewContent. The cash-partial guard is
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
 * The payment flows need no gate of their own: both mark-paid paths already
 * route on whether a live journal-entry link exists, so an invoice that is
 * still unbooked when paid gets the full cash-style entry at payment.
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
