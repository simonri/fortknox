/**
 * Web copy, in part, of Accounted's src/lib/bookkeeping/invoice-payment-lines.ts (bookkeeping): the structured code
 * the invoice match dialog's FX guard (components/transactions/invoice-match-fx.ts) reports, copied by banking.web.02.
 * The clearing-line builders run on the API.
 */

/**
 * Structured code for "the foreign-currency invoice carries no usable booking
 * rate". Registered in lib/errors/structured-errors.ts, so errorResponse()
 * turns a throw into the canonical 400 envelope and getErrorMessage() resolves
 * the Swedish sentence. Mirrors the honest BATCH_FX_RATE_MISSING guard in the
 * match_batch_allocate RPC, which refuses the same situation server-side.
 */
export const MATCH_INVOICE_BOOKING_RATE_MISSING =
  "MATCH_INVOICE_BOOKING_RATE_MISSING" as const;
