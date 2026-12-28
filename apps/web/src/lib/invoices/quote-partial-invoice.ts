// Web copy of resolveQuotePart from Accounted's src/lib/invoices/quote-partial-invoice.ts, for QuotePartDialog
// (invoicing.web.09). The part invoice's lines, totals and note are the API's (api/invoices/quote_partial_invoice.py).

import {
  type QuoteConversionRow,
  type QuoteInvoicingProgress,
  quoteInvoicingProgress,
} from "@/lib/invoices/quote-status";
import { ORE_TOLERANCE, roundOre } from "@/lib/money";

/** Which part of a quote to invoice: a percent of its net, or a net amount. */
export type QuoteInvoicePart =
  | { percent: number; amount?: undefined }
  | { amount: number; percent?: undefined };

export type ResolvedQuotePart =
  /** `rest`: the part is everything not yet invoiced. */
  | {
      ok: true;
      amount: number;
      rest: boolean;
      progress: QuoteInvoicingProgress;
    }
  | {
      ok: false;
      code: "INVOICE_QUOTE_ALREADY_INVOICED";
      progress: QuoteInvoicingProgress;
    }
  | {
      ok: false;
      code: "INVOICE_QUOTE_PART_OUT_OF_RANGE";
      progress: QuoteInvoicingProgress;
      requested: number;
    };

/**
 * The net amount the next invoice from a quote bills.
 *
 * No part: everything not yet invoiced (the whole quote the first time).
 * A percent is of the quote's net, not of what remains: "50 %" twice
 * invoices the quote once. A request within rounding of what remains is the
 * remainder: each earlier part rounded to the öre, so 30 % + 30 % + 40 % of
 * 100,01 is 30,00 + 30,00 + 40,01, never a 0,01 left over. Half an öre per
 * invoice is the most that rounding can have moved it, so the band cannot
 * swallow a real difference.
 */
export function resolveQuotePart(
  quote: { subtotal?: number | string | null },
  conversions: ReadonlyArray<QuoteConversionRow> | null | undefined,
  part?: QuoteInvoicePart | null,
): ResolvedQuotePart {
  const progress = quoteInvoicingProgress(quote, conversions);
  if (progress.fullyInvoiced)
    return { ok: false, code: "INVOICE_QUOTE_ALREADY_INVOICED", progress };
  if (!part)
    return { ok: true, amount: progress.remaining, rest: true, progress };

  const requested =
    part.percent !== undefined
      ? roundOre((progress.quoteSubtotal * part.percent) / 100)
      : roundOre(part.amount);
  const slack = ORE_TOLERANCE * (progress.invoiceCount + 1) + 1e-9;
  if (
    progress.remaining > 0 &&
    Math.abs(requested - progress.remaining) <= slack
  ) {
    return { ok: true, amount: progress.remaining, rest: true, progress };
  }
  if (requested <= 0 || requested > progress.remaining) {
    return {
      ok: false,
      code: "INVOICE_QUOTE_PART_OUT_OF_RANGE",
      progress,
      requested,
    };
  }
  return { ok: true, amount: requested, rest: false, progress };
}
