import { type ClassValue, clsx } from "clsx";
import { extendTailwindMerge } from "tailwind-merge";

// The app defines custom pixel-precise text sizes (text-9..text-13, text-15 —
// see globals.css) via Tailwind's `@utility`. twMerge doesn't know about them,
// so without this it lumps bare "text-11" etc. in with the text-COLOR group
// (both start with "text-") and silently drops whichever one came first —
// e.g. cn("text-11 text-white/60") merges down to just "text-white/60",
// leaving the element with no font-size utility at all.
const twMergeCustom = extendTailwindMerge({
  extend: {
    classGroups: {
      "font-size": [{ text: ["9", "10", "11", "12", "13", "15"] }],
    },
  },
});

export function cn(...inputs: ClassValue[]) {
  return twMergeCustom(clsx(inputs));
}

/**
 * formatCurrency of Accounted's src/lib/utils.ts (platform, platform.api.06), copied for the web copy of
 * getErrorMessage (lib/errors/get-error-message.ts). Pass the record's own currency: a single-argument call
 * labels the amount SEK.
 */
export function formatCurrency(
  amount: number,
  currency?: string | null,
  options?: { minimumFractionDigits?: number; maximumFractionDigits?: number },
): string {
  // A `= 'SEK'` default only covers undefined. `transactions.currency` is a
  // nullable column whose NULL is legacy for the 'SEK' default (see migration
  // 20260726100000), yet the Transaction type declares it required, so a NULL
  // reached Intl unguarded: `currency: null` throws RangeError and a single
  // legacy row blanked the whole transactions list into the error boundary.
  const code = currency || "SEK";
  const digits = {
    minimumFractionDigits: options?.minimumFractionDigits ?? 0,
    maximumFractionDigits: options?.maximumFractionDigits ?? 2,
  };
  try {
    return new Intl.NumberFormat("sv-SE", {
      style: "currency",
      currency: code,
      ...digits,
    }).format(amount);
  } catch {
    // A value that is not a currency code (a webshop plugin wrote the
    // HTML-encoded symbol "&#107;&#114;" into an order's currency) makes Intl
    // throw RangeError, and one such row took the whole Orders page into the
    // error boundary. Formatting is display: show the number and the raw
    // value, never crash the page.
    return `${new Intl.NumberFormat("sv-SE", digits).format(amount)} ${code}`;
  }
}
