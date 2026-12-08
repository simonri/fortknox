/**
 * Owner-module values of Accounted's src/lib/inkorg/flag.ts (documents.api.06), copied as typed stub values
 * (RULINGS 1) because the command palette (web_shell.delta.01) names the inbox by them. Pinned by
 * lib/inkorg/flag.test.ts.
 */

/** Where the inbox lives without the flag: the workspace of the invoice-inbox extension. */
export const LEGACY_INBOX_HREF = "/e/general/invoice-inbox";

/** The new page. */
export const INKORG_HREF = "/inkorg";

/**
 * The words the command palette finds the inbox by, under either name.
 * An utlägg starts here (the receipt, then "Vem betalade?"), and the
 * Utlägg menu row stays hidden until the first claim exists, so "utlägg"
 * and "kvitto" must land on the inbox rather than on nothing (PH 201).
 * The menu calls the inbox Inkommande, and people ask for "inkorgen": a
 * typed word must be found whole, so the definite form is a word of its own.
 * Swedish in every locale: it is what people type, not text on screen.
 */
export const INBOX_SEARCH_KEYWORDS =
  "inkorg inkorgen dokumentinkorg dokumentinkorgen underlag kvitto kvitton utlägg eget utlägg privat betalat fakturor saknar underlag inbox receipt expense";
