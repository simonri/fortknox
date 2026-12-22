/**
 * Copy of Accounted's src/lib/invoices/quote-status.ts (invoicing.api.06): only dashboard pages and components import it.
 */
import type { QuoteStatus } from "@/types";

/** What the UI and API report for a quote: the stored decision, or expired. */
export type EffectiveQuoteStatus = QuoteStatus | "expired";

/**
 * "Expired" is derived, never stored: an open quote whose valid_until has
 * passed. Extending valid_until therefore un-expires it with no cron and no
 * status write. Accepted and declined quotes never expire.
 */
export function isQuoteExpired(
  quote: { quote_status?: string | null; valid_until?: string | null },
  today: string = new Date().toISOString().split("T")[0],
): boolean {
  return (
    quote.quote_status === "open" &&
    !!quote.valid_until &&
    quote.valid_until < today
  );
}

export function effectiveQuoteStatus(
  quote: { quote_status?: string | null; valid_until?: string | null },
  today?: string,
): EffectiveQuoteStatus | null {
  if (!quote.quote_status) return null;
  if (isQuoteExpired(quote, today)) return "expired";
  return quote.quote_status as QuoteStatus;
}

/** Quote numbers are allocated at insert; this mirrors generate_quote_number's format for previews. */
export function formatQuoteNumber(n: number): string {
  return `OF-${String(n).padStart(3, "0")}`;
}

// Fortknox: isUnsentQuote and quoteDisplayStatus copied early by parties.delta.01 for lib/invoices/status-display.ts.
/**
 * A quote that has not reached the customer: still status 'draft'. A quote
 * has two separate axes, delivery (status: draft, sent, cancelled) and the
 * customer's decision (quote_status), and only the delivery axis says whether
 * the customer has seen it. Accepting or converting such a quote is allowed
 * (a yes given by phone, or a PDF mailed by hand), but it is never the next
 * step the page offers first: sending is (crm#1202).
 */
export function isUnsentQuote(quote: {
  document_type?: string | null;
  status?: string | null;
  quote_status?: string | null;
}): boolean {
  return (
    quote.document_type === "quote" &&
    quote.status === "draft" &&
    !!quote.quote_status
  );
}

/**
 * What a quote's status line says: the decision or the derived expiry, and
 * "unsent" for an open quote that never left (otherwise it reads "Öppen", as
 * if the customer were already weighing it). Expiry outranks unsent: an
 * expired offer needs a new valid_until before it is worth sending.
 */
export type QuoteDisplayStatus = EffectiveQuoteStatus | "unsent";

export function quoteDisplayStatus(
  quote: {
    document_type?: string | null;
    status?: string | null;
    quote_status?: string | null;
    valid_until?: string | null;
  },
  today?: string,
): QuoteDisplayStatus | null {
  const effective = effectiveQuoteStatus(quote, today);
  if (effective === "open" && isUnsentQuote(quote)) return "unsent";
  return effective;
}
