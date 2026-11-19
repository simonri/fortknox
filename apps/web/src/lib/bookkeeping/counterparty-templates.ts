import type { LinePatternEntry } from "@/types";

/**
 * Browser half of Accounted's src/lib/bookkeeping/counterparty-templates.ts (bookkeeping.api.04): the display
 * formatter the settings counterparty templates panel (CounterpartyTemplatesPanel) and BookDirectlyDialog render
 * learned counterparty names with; and the normalization and the counterparty template id convention, which the
 * transactions page's suggestions (category-suggestions.ts) and TemplatePicker need (copied by banking.web.02). The
 * matcher, the MappingResult builders and the learning path read categorization_templates rows and stay the API's
 * (services/api/src/api/bookkeeping/counterparty_templates.py, which carries the same functions).
 */

/** Swedish company suffixes that should be uppercased */
const UPPER_SUFFIXES = new Set(["ab", "hb", "kb", "ek", "ef", "uf"]);

/**
 * Capitalize a normalized counterparty name for display.
 * "telia sverige ab" → "Telia Sverige AB"
 */
export function formatCounterpartyName(name: string): string {
  return name
    .split(" ")
    .map((w) =>
      UPPER_SUFFIXES.has(w)
        ? w.toUpperCase()
        : w.charAt(0).toUpperCase() + w.slice(1),
    )
    .join(" ");
}

// Copied by banking.web.02.

/**
 * Copy of Accounted's normalizeMerchantName (src/lib/documents/core-receipt-matcher.ts), the last stage of
 * normalizeCounterpartyName, kept private here: the browser needs nothing else of the receipt matcher.
 */
function normalizeMerchantName(name: string): string {
  return name
    .toLowerCase()
    .replace(/[^\w\såäöé]/g, "") // Remove special chars except Swedish letters
    .replace(/\b(ab|hb|kb|ek|för|stiftelse)\b/g, "") // Remove company suffixes
    .replace(/\s+/g, " ")
    .trim();
}

// ── Normalization ──────────────────────────────────────────────

/**
 * Month tokens (Swedish + English, abbreviated and full) that show up as a
 * trailing period label on a bank-feed description ("Ngrok Mars", "Spotify
 * januari") rather than as part of the merchant's identity.
 */
export const TRAILING_MONTH_TOKENS = new Set([
  "jan",
  "feb",
  "mar",
  "apr",
  "maj",
  "may",
  "jun",
  "jul",
  "aug",
  "sep",
  "sept",
  "okt",
  "oct",
  "nov",
  "dec",
  "januari",
  "februari",
  "mars",
  "april",
  "juni",
  "juli",
  "augusti",
  "september",
  "oktober",
  "november",
  "december",
]);

/**
 * Strip trailing tokens that label *when/who* rather than *what merchant*:
 * a month name, or a 1-2 letter all-caps personal initial ("ngrok JW",
 * "ngrok JW", "Ngrok Mars" all describe the same merchant). Without this, one
 * merchant splinters into many un-learnable variants and counterparty matching
 * never fires (the reported ngrok bug: three prior bookings, zero matches).
 *
 * Conservative by design: only acts on a TRAILING token, only on 1-2 char
 * all-caps initials (so 3-letter brands like SEB/ICA and any lowercased word
 * survive), and always keeps at least one core token (never strips to empty).
 */
export function stripTrailingNoiseTokens(s: string): string {
  const tokens = s.trim().split(/\s+/).filter(Boolean);
  while (tokens.length > 1) {
    const last = tokens[tokens.length - 1];
    const isMonth = TRAILING_MONTH_TOKENS.has(last.toLowerCase());
    // Personal initials: 1-2 letters, all-caps in the ORIGINAL casing (run
    // before normalizeMerchantName lowercases everything).
    const isInitials = /^[A-ZÅÄÖ]{1,2}$/.test(last);
    if (!isMonth && !isInitials) break;
    tokens.pop();
  }
  return tokens.join(" ");
}

/** Shared first stage: bank-feed noise that is never merchant identity. */
function stripBankNoise(raw: string): string {
  return (
    raw
      // Strip common bank transfer prefixes
      .replace(
        /^(BANKGIRO|SWISH|KORTKÖP|KORT\s*KÖP|PG|BG|AUTOGIRO|PLUSGIRO)\s*/i,
        "",
      )
      // Strip dates (20240615, 2024-06-15, 24-06-15)
      .replace(/\b\d{2,4}[-/]?\d{2}[-/]?\d{2}\b/g, "")
      // Strip invoice/reference numbers (F2024-001, #12345, INV-123)
      .replace(/\b[F#]?\d{4,}\S*/gi, "")
      .replace(/\bINV[-]?\d+/gi, "")
      // Strip trailing sequences of 4+ digits (card numbers, transaction refs)
      .replace(/\s+\d{4,}\s*$/g, "")
      .trim()
  );
}

/**
 * Payment processors whose card descriptors put the real merchant AFTER the
 * star ("PAYPAL *SPOTIFY", "SQ *BLUE BOTTLE"). For every other star
 * descriptor the merchant is the segment before it.
 */
const PROCESSOR_STAR_PREFIXES = new Set([
  "paypal",
  "klarna",
  "izettle",
  "zettle",
  "iz",
  "sq",
  "sp",
  "sumup",
  "google",
  "stripe",
  "payu",
  "mollie",
]);

/**
 * Reduce a card-network descriptor to its merchant segment. Card descriptors
 * embed '*' between merchant identity and a per-charge tail (product, order
 * ref, city): "ANTHROPIC* CLAUDE SUB SAN FRANCISCO" is the merchant
 * "ANTHROPIC", not five words. The tail varies between charges, so keeping it
 * splinters every recurring foreign SaaS subscription into a new counterparty
 * each month. No '*' → returned unchanged.
 *
 * Mirrored in SQL by normalize_counterparty_key(); keep the two in sync
 * (tests/pg/ledger-usage-stats-rpc.pg.test.ts asserts parity).
 */
function extractCardDescriptorCore(cleaned: string): string {
  const starIdx = cleaned.indexOf("*");
  if (starIdx === -1) return cleaned;
  const head = cleaned.slice(0, starIdx).trim();
  const tail = cleaned.slice(starIdx + 1).trim();
  const headKey = head.toLowerCase().replace(/[^a-z0-9åäöé]/g, "");
  if (PROCESSOR_STAR_PREFIXES.has(headKey) && tail) return tail;
  if (headKey.length >= 3) return head;
  return tail || head;
}

/**
 * Normalize a transaction description to a canonical counterparty name.
 *
 * Strips bank transfer prefixes, trailing dates, invoice references, trailing
 * digit sequences, card-descriptor tails, and trailing period/initials tokens,
 * then delegates to normalizeMerchantName() for Swedish company suffix removal
 * and lowercasing.
 */
export function normalizeCounterpartyName(raw: string): string {
  const cleaned = extractCardDescriptorCore(stripBankNoise(raw));

  // Drop trailing month/initials tokens before merchant-name normalization so
  // "ngrok JW" and "Ngrok Mars" collapse to the same canonical "ngrok".
  return normalizeMerchantName(stripTrailingNoiseTokens(cleaned));
}

// ── Counterparty Template ID Convention ──────────────────────

export const COUNTERPARTY_PREFIX = "counterparty:";
export function isCounterpartyTemplateId(id: string): boolean {
  return id.startsWith(COUNTERPARTY_PREFIX);
}
export function extractCounterpartyId(id: string): string {
  return id.slice(COUNTERPARTY_PREFIX.length);
}
export function toCounterpartyTemplateId(id: string): string {
  return COUNTERPARTY_PREFIX + id;
}

/** Which side of a template the money settles on. */
export type TemplateDirection = "expense" | "income" | "unknown";

/**
 * Learned direction of a legacy (single debit/credit) template: expenses
 * settle on the credit side (credit bank, debit cost), income settles on the
 * debit side. 'unknown' when neither or both accounts look like settlement.
 */
export function legacyTemplateDirection(
  debitAccount: string,
  creditAccount: string,
): TemplateDirection {
  const debitSettles = isSettlementAccount(debitAccount);
  const creditSettles = isSettlementAccount(creditAccount);
  if (creditSettles && !debitSettles) return "expense";
  if (debitSettles && !creditSettles) return "income";
  return "unknown";
}

/** Learned direction of a multi-line pattern: read off the business sides. */
export function patternDirection(
  pattern: LinePatternEntry[],
): TemplateDirection {
  const business = pattern.filter((e) => e.type === "business");
  if (business.length === 0) return "unknown";
  const debitCount = business.filter((b) => b.side === "debit").length;
  if (debitCount === business.length) return "expense";
  if (debitCount === 0) return "income";
  return "unknown";
}

/** Settlement accounts: bank/cash (19xx), receivables (1510), payables (2440), credit card (2890) */
export function isSettlementAccount(account: string): boolean {
  return (
    account.startsWith("19") ||
    account === "1510" ||
    account === "2440" ||
    account === "2890"
  );
}
