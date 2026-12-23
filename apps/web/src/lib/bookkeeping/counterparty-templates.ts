import {
  type LinePatternEntry,
  TRANSACTION_FALLBACK_DESCRIPTION,
} from "@/types";
import { stripBankNoise as stripBankMethodPhrases } from "./booking-templates";
import {
  type ReverseChargeKind,
  reverseChargeKindForBasisAccount,
} from "./vat-entries";

/**
 * Browser half of Accounted's src/lib/bookkeeping/counterparty-templates.ts (bookkeeping.api.04): the display
 * formatter the settings counterparty templates panel (CounterpartyTemplatesPanel) and BookDirectlyDialog render
 * learned counterparty names with; and the normalization and the counterparty template id convention, which the
 * transactions page's suggestions (category-suggestions.ts) and TemplatePicker need (copied by banking.web.02);
 * namesCounterparty, which the block matching (lib/booking-review/match.ts) needs (bookkeeping.web.11). The
 * matcher, the MappingResult builders and the learning path read categorization_templates rows and stay the API's
 * (services/api/src/api/bookkeeping/counterparty_templates.py, which carries the same functions). The direction
 * helpers are at the f55bc8614 pin (bookkeeping.delta.19): the card ledgers settle, and a pattern's reverse-charge
 * basis pair (patternReplayPlan) carries no direction.
 */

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

/**
 * Whether a bank descriptor names a counterparty at all. Some lines carry
 * only the bank's payment-method wording and a number: Handelsbanken writes
 * "INTERNET BET 4" on every internet-bank payment, whoever was paid. Such a
 * line is neither learned as a counterparty nor matched against one: a
 * template learned from "INTERNET BET 1" sits one edit away from every other
 * internet payment, so the fuzzy tier offered its account for unrelated
 * suppliers (PostHog PH 118). The phrases are the catalog matcher's list
 * (stripBankNoise in ./booking-templates), not a second one; the persisted
 * key (normalizeCounterpartyName) is untouched.
 *
 * Nor does the title a row is stored with when the bank sent no text at all
 * (TRANSACTION_FALLBACK_DESCRIPTION, "Okänd transaktion"): every such row
 * carries it, whoever was paid, so one booking of it was proposed for all
 * of them. A template already learned under it (its key is the same text)
 * is skipped by the matcher like any other key that names no one.
 */
export function namesCounterparty(raw: string): boolean {
  if (
    raw.trim().toLowerCase() === TRANSACTION_FALLBACK_DESCRIPTION.toLowerCase()
  )
    return false;
  return /\p{L}/u.test(stripBankMethodPhrases(raw.toLowerCase()));
}

// ── Display and Counterparty Template ID Convention ──────────

export {
  COUNTERPARTY_PREFIX,
  formatCounterpartyName,
  isCounterpartyTemplateId,
  toCounterpartyTemplateId,
} from "./counterparty-template-format";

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
  /** The company's card ledgers, which settle like 2890 does. */
  moneyLedgers: readonly string[] = [],
): TemplateDirection {
  const debitSettles = isSettlementAccount(debitAccount, moneyLedgers);
  const creditSettles = isSettlementAccount(creditAccount, moneyLedgers);
  if (creditSettles && !debitSettles) return "expense";
  if (debitSettles && !creditSettles) return "income";
  return "unknown";
}

/**
 * A reverse-charge basis pair inside a learned line pattern: the basis leg
 * (4531, 4535, 4515 and so on; ruta 20-24) and its offset (4598, or a
 * company's own 4599) on opposite sides with the same ratio, beside the cost
 * lines. SIE learning keeps both legs as business lines, since the basis
 * account is what tells EU from non-EU, and drops the fiktiv moms. Shared out
 * like cost lines they shrank every real line to a fraction of the purchase
 * and left the entry unbalanced, so a replay books them apart
 * (patternReverseChargeLines).
 */
export interface PatternReverseChargePair {
  basis: LinePatternEntry;
  offset: LinePatternEntry;
  kind: ReverseChargeKind;
  rate: number;
}

/** What a replay shares the payment over, and the basis pair it books apart. */
export interface PatternReplayPlan {
  /** The VAT, business and tax entries of the pattern, without the basis pair. */
  entries: LinePatternEntry[];
  /**
   * Scales each business/tax ratio so the remaining ones net to one again: 1
   * for a one-sided pattern without a pair.
   */
  ratioScale: number;
  rcPair: PatternReverseChargePair | null;
  /**
   * The side the business and tax lines net on when they sit on both sides
   * (twoSidedNet), null for a one-sided pattern.
   */
  netSide: "debit" | "credit" | null;
}

/**
 * The net of a pattern's business and tax ratios when they sit on both
 * sides. Ratios are stored normalized over every line whichever side it is on
 * (normalizeRatios), so a pattern with an offsetting pair beside its cost,
 * such as tjänstepension on 7412 with its särskild löneskatt on 7533 against
 * 2514, shared the payment over the pair too: replayed at those ratios the
 * pension took two thirds of the payment and the entry did not balance. The
 * payment is what the larger side covers beyond the other, so a replay scales
 * by that net (crm#1746). null for a one-sided pattern, which replays exactly
 * as before.
 */
function twoSidedNet(
  entries: readonly LinePatternEntry[],
): { net: number; side: "debit" | "credit" } | null {
  let debit = 0;
  let credit = 0;
  for (const e of entries) {
    if ((e.type !== "business" && e.type !== "tax") || e.ratio === undefined)
      continue;
    if (e.side === "debit") debit += e.ratio;
    else credit += e.ratio;
  }
  if (debit === 0 || credit === 0) return null;
  return debit >= credit
    ? { net: debit - credit, side: "debit" }
    : { net: credit - debit, side: "credit" };
}

export function patternReplayPlan(
  pattern: readonly LinePatternEntry[],
): PatternReplayPlan {
  for (const basis of pattern) {
    const basisRatio = basis.ratio;
    if (basis.type !== "business" || basisRatio === undefined) continue;
    const kindAndRate = reverseChargeKindForBasisAccount(basis.account);
    if (!kindAndRate) continue;
    const offset = pattern.find(
      (e) =>
        e !== basis &&
        e.type === "business" &&
        e.side !== basis.side &&
        e.ratio !== undefined &&
        Math.abs(e.ratio - basisRatio) <= 0.0002 &&
        // 4598 (BAS) or a company's own 4599; no basis account ends in 9x.
        /^4[45]9\d$/.test(e.account),
    );
    if (!offset) continue;
    const entries = pattern.filter((e) => e !== basis && e !== offset);
    const twoSided = twoSidedNet(entries);
    const shared = twoSided
      ? twoSided.net
      : entries
          .filter((e) => e.type === "business" || e.type === "tax")
          .reduce((sum, e) => sum + (e.ratio ?? 0), 0);
    // A pair with no cost line beside it has nothing to book the payment on.
    if (shared <= 0) break;
    return {
      entries,
      ratioScale: 1 / shared,
      rcPair: { basis, offset, ...kindAndRate },
      netSide: twoSided?.side ?? null,
    };
  }
  const twoSided = twoSidedNet(pattern);
  // Lines that cancel out entirely book nothing for the payment: left as stored.
  if (twoSided && twoSided.net > 0) {
    return {
      entries: [...pattern],
      ratioScale: 1 / twoSided.net,
      rcPair: null,
      netSide: twoSided.side,
    };
  }
  return { entries: [...pattern], ratioScale: 1, rcPair: null, netSide: null };
}

/** Learned direction of a multi-line pattern: read off the business sides. */
export function patternDirection(
  pattern: LinePatternEntry[],
): TemplateDirection {
  // A reverse-charge basis pair has a leg on each side; the cost lines beside
  // it carry the direction.
  const business = patternReplayPlan(pattern).entries.filter(
    (e) => e.type === "business",
  );
  if (business.length === 0) return "unknown";
  const debitCount = business.filter((b) => b.side === "debit").length;
  if (debitCount === business.length) return "expense";
  if (debitCount === 0) return "income";
  return "unknown";
}

/**
 * Settlement accounts: bank/cash (19xx), receivables (1510), payables (2440),
 * credit card (2890), and the company's own card ledgers when the caller
 * knows them (moneyLedgers: a card on 2899 or 2480 settles like 2890).
 */
export function isSettlementAccount(
  account: string,
  moneyLedgers: readonly string[] = [],
): boolean {
  return (
    account.startsWith("19") ||
    account === "1510" ||
    account === "2440" ||
    account === "2890" ||
    moneyLedgers.includes(account)
  );
}
