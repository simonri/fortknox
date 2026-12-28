import { type ClassValue, clsx } from "clsx";
// Per-function entry points: the date-fns barrel is slow to load in the test runner's lazy imports.
import { format as formatDateFns } from "date-fns/format";
import { isValid } from "date-fns/isValid";
import { parseISO } from "date-fns/parseISO";
import { extendTailwindMerge } from "tailwind-merge";
import { isLedgerCurrency } from "@/lib/bookkeeping/currency-utils";
import { roundOre } from "@/lib/money";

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

type FractionDigitOptions = {
  minimumFractionDigits?: number;
  maximumFractionDigits?: number;
};

/**
 * Öre are shown as two digits or not at all: `174.5` -> `174,50 kr`, `1000` ->
 * `1 000 kr`. A caller that passes `minimumFractionDigits` gets exactly what it
 * asked for; one that passes only a maximum below 2 gets that maximum as the
 * minimum too (min above max throws).
 */
// trailingZeroDisplay is ES2023 Intl; the web app compiles against the ES2022 lib.
type CurrencyDigits = Intl.NumberFormatOptions & {
  trailingZeroDisplay?: "auto" | "stripIfInteger";
};

function currencyFractionDigits(
  options?: FractionDigitOptions,
): CurrencyDigits {
  if (options?.minimumFractionDigits !== undefined) {
    return {
      minimumFractionDigits: options.minimumFractionDigits,
      maximumFractionDigits: options.maximumFractionDigits ?? 2,
    };
  }
  const max = options?.maximumFractionDigits ?? 2;
  return {
    minimumFractionDigits: Math.min(2, max),
    maximumFractionDigits: max,
    trailingZeroDisplay: "stripIfInteger",
  };
}

/**
 * formatCurrency of Accounted's src/lib/utils.ts (platform, platform.api.06), copied for the web copy of
 * getErrorMessage (lib/errors/get-error-message.ts). Pass the record's own currency: a single-argument call
 * labels the amount SEK.
 */
export function formatCurrency(
  amount: number,
  currency?: string | null,
  options?: FractionDigitOptions,
): string {
  // A `= 'SEK'` default only covers undefined. `transactions.currency` is a
  // nullable column whose NULL is legacy for the 'SEK' default (see migration
  // 20260726100000), yet the Transaction type declares it required, so a NULL
  // reached Intl unguarded: `currency: null` throws RangeError and a single
  // legacy row blanked the whole transactions list into the error boundary.
  const code = currency || "SEK";
  const digits = currencyFractionDigits(options);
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

/**
 * formatKronor of Accounted's src/lib/utils.ts (platform), copied for lib/collections/amount-text.ts (invoicing.api.19).
 *
 * An amount in kronor with öre only when it has them: whole kronor without
 * decimals ("12 500 kr"), otherwise both öre digits ("11 250,50 kr"). The
 * collections screens and the kundförlust texts show amounts this way.
 * Pure and client-safe.
 */
export function formatKronor(amount: number): string {
  const ore = roundOre(amount);
  return Number.isInteger(ore)
    ? formatCurrency(ore, "SEK", { maximumFractionDigits: 0 })
    : formatCurrency(ore, "SEK", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });
}

/**
 * formatAmount of Accounted's src/lib/utils.ts (platform), copied for JournalEntryReviewContent (bookkeeping.web.05).
 */
export function formatAmount(amount: number): string {
  return new Intl.NumberFormat("sv-SE", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(amount);
}

/**
 * Whole-krona amount, no decimals, sv-SE grouping: `1234.56` → `1 235`. For
 * compact KPI tiles and rounded summaries.
 *
 * NOTE: not for statutory output. INK2 / NE-bilaga / SRU require *truncation*
 * (`Math.trunc`) per SFL 22:1, not rounding: use the dedicated SRU formatter
 * for those surfaces.
 */
export function formatWholeKr(amount: number): string {
  return new Intl.NumberFormat("sv-SE", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 0,
  }).format(amount);
}

/**
 * currencyFractionDigits of Accounted's src/lib/utils.ts at the pin (platform), copied with formatRowAmount: two
 * decimals when there are öre, none on a whole krona.
 */
function rowAmountFractionDigits(): Intl.NumberFormatOptions {
  return {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
    trailingZeroDisplay: "stripIfInteger",
  } as Intl.NumberFormatOptions;
}

/**
 * formatRowAmount of Accounted's src/lib/utils.ts (platform), copied for MigratedDeductionCard
 * (integrations_core.web.06).
 *
 * An amount in a list or table row (Stil v3 polish P7: no "kr" in rows; it
 * stays on headlines, totals and dialogs). A SEK amount shows as the bare
 * number, with formatCurrency's digits; any other currency keeps its code, so a EUR
 * invoice in a krona list is never read as kronor. A NULL currency is the
 * legacy SEK default, as in `formatCurrency`.
 */
export function formatRowAmount(
  amount: number,
  currency?: string | null,
): string {
  if (!isLedgerCurrency(currency)) return formatCurrency(amount, currency);
  // The same digits as formatCurrency (decimals only when there are öre),
  // without the unit: dropping "kr" must not change how a number reads.
  return new Intl.NumberFormat("sv-SE", rowAmountFractionDigits()).format(
    amount,
  );
}

/**
 * Shown by the date formatters when handed an Invalid Date. We fail closed:
 * render a neutral placeholder rather than the raw malformed string: so a
 * corrupted value is never surfaced to the UI, and never throws either. After
 * the server validation + DB CHECK landed, a bad date shouldn't reach here at
 * all; this is the last-resort guard.
 */
const INVALID_DATE_PLACEHOLDER = "-";

/**
 * formatDate of Accounted's src/lib/utils.ts (platform), copied for ReportDateRange (web_shell.web.02).
 */
export function formatDate(date: Date | string): string {
  // parseISO interprets bare 'yyyy-MM-dd' as local midnight, not UTC midnight.
  // Using new Date() would shift the displayed day by one in timezones west of
  // UTC for bare date strings: that's an off-by-one we don't want for
  // accounting data.
  const d = typeof date === "string" ? parseISO(date) : date;
  // A malformed value (e.g. a 6-digit year fat-fingered into a native
  // <input type="date">, stored by Postgres as year 202403) yields an Invalid
  // Date, and date-fns `format` THROWS a RangeError on that. One bad row must
  // never crash an entire route via the error boundary: degrade to the raw
  // input instead.
  if (!isValid(d)) return INVALID_DATE_PLACEHOLDER;
  return formatDateFns(d, "yyyy-MM-dd");
}

/**
 * formatDateTime of Accounted's src/lib/utils.ts (platform), copied for the invoice inbox's received-mail list
 * (InvoiceInboxWorkspace, integrations_core.web.04).
 */
export function formatDateTime(date: Date | string): string {
  const d = typeof date === "string" ? parseISO(date) : date;
  if (!isValid(d)) return INVALID_DATE_PLACEHOLDER;
  return formatDateFns(d, "yyyy-MM-dd HH:mm");
}

/**
 * formatDateLong of Accounted's src/lib/utils.ts (platform), copied for useFormat (web_shell.web.03).
 *
 * Long-form date for metadata/audit contexts (e.g. "9 maj 2026" / "May 9, 2026").
 * Use formatDate for transaction/voucher/invoice dates that need to align in tables.
 *
 * The locale arg is the UI language ('sv' | 'en'); default 'sv' keeps existing
 * server-side callers (logs, audit) Swedish without churn. For client UI use
 * the useFormat() hook which pulls the active locale from use-intl.
 */
export function formatDateLong(date: Date | string, locale = "sv"): string {
  const d = typeof date === "string" ? parseISO(date) : date;
  if (!isValid(d)) return INVALID_DATE_PLACEHOLDER;
  const intlLocale = locale === "en" ? "en-US" : "sv-SE";
  return d.toLocaleDateString(intlLocale, {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

/**
 * formatOrgNumber of Accounted's src/lib/utils.ts (platform), copied for the parties pages and components
 * (parties.web.01).
 */
export function formatOrgNumber(orgNumber: string): string {
  // Format Swedish org number: XXXXXX-XXXX
  const cleaned = orgNumber.replace(/\D/g, "");
  if (cleaned.length === 10) {
    return `${cleaned.slice(0, 6)}-${cleaned.slice(6)}`;
  }
  return orgNumber;
}

// Copied by banking.web.02 from Accounted's src/lib/utils.ts (platform.api.06) for the transactions page's dialogs.
export { isSaneDateString } from "@/lib/invariants/iso-date";

export function isValidExchangeRate(
  rate: number | null | undefined,
): rate is number {
  return rate != null && rate > 0 && rate < 100000;
}

/** Resolve after `ms` milliseconds (setTimeout as a promise). */
export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** Split `items` into consecutive slices of at most `size` elements. */
export function chunk<T>(items: readonly T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < items.length; i += size)
    out.push(items.slice(i, i + size));
  return out;
}
