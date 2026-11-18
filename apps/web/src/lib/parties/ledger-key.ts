// The browser half of Accounted's src/lib/parties/ledger-key.ts (Python twin services/api/src/api/parties/ledger_key.py),
// copied by parties.web.01 for the dossier's "seen as" note: preClean, displayNameFromVoucherText and
// stripTrailingWhenAndWho verbatim. The keying functions (ledgerKey, coreKey, legacyLedgerKey) are the API's.
// TRAILING_MONTH_TOKENS is copied from src/lib/bookkeeping/counterparty-templates.ts, whose web half
// (apps/web/src/lib/bookkeeping/counterparty-templates.ts, bookkeeping's) carries only the display formatter.

const TRAILING_MONTH_TOKENS = new Set([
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

const BANK_METHOD =
  /(kortköp\/uttag|kortkp\/uttag|överföring via internet|bg-bet\.? via internet|pg-bet\.? via internet|bg-bet\.?|autogiro)/gi;
const GIRO_REFERENCE = /\b(bg|pg)\s*\d{5,}\b/gi;
const CARD_REFERENCE = /\bk\d{3,6}\b/gi;
const LONG_DIGITS = /\b\d{6,}\b/g;

/**
 * What our own booking flows write: "<counterpart> · <note>", bank method
 * tokens and long references. Keep the head before " · " (or, when the head
 * has no letters, the text after it up to the first comma), drop the tokens.
 * Mirrors the pre-clean in the SQL ledger_key (20260904002000).
 */
export function preClean(raw: string): string {
  let pre = raw;
  const sep = pre.indexOf(" · ");
  if (sep >= 0) {
    let head = pre.slice(0, sep);
    if (!/\p{L}/u.test(head)) head = pre.slice(sep + 3).split(",")[0] ?? "";
    pre = head;
  }
  return pre
    .replace(BANK_METHOD, " ")
    .replace(GIRO_REFERENCE, " ")
    .replace(CARD_REFERENCE, " ")
    .replace(LONG_DIGITS, " ");
}

const DISPLAY_PREFIX =
  /^(levfakt|levfkt|lev\.?fakt\.?|leverantörsfaktura från\s+\d*|leverantörsfaktura|levbet\.?|kundbet\.?|kundfaktura|kundfakt|inbetalning från|inbetalning|utbetalning till|utbetalning|betalning till|betalning|faktura från|faktura|kvitto|utgift)\s+/i;
const DISPLAY_SUFFIX = /(\s*[,(]\s*\d{1,6}\s*\)?|\s+\d{1,4})+$/;

/**
 * A display name from raw voucher text: the AP/AR prefix and the supplier
 * number go, the casing and the legal form stay. "Levfakt BEIJER
 * BYGGMATERIAL AB (2089)" reads "BEIJER BYGGMATERIAL AB"; "Kundbet Acme
 * Konsult AB" reads "Acme Konsult AB". Used only when no document carries
 * a printed name; nothing here is generated, only removed.
 */
export function displayNameFromVoucherText(raw: string): string {
  const cleaned = preClean(raw)
    .trim()
    .replace(DISPLAY_PREFIX, "")
    .replace(/^\d{6,10}[,\s]+/, "")
    .replace(DISPLAY_SUFFIX, "")
    .replace(/\s+/g, " ")
    .replace(/^[,\s]+|[,\s]+$/g, "")
    .trim();
  const named = stripTrailingWhenAndWho(cleaned);
  return named.length >= 2 ? named : cleaned.length >= 2 ? cleaned : raw.trim();
}

// Legal forms that look like initials but name the company: never stripped.
const LEGAL_FORM_TOKENS = new Set([
  "AB",
  "HB",
  "KB",
  "EF",
  "AS",
  "SA",
  "NV",
  "BV",
  "SE",
  "OY",
  "AG",
  "SL",
  "SP",
  "SRL",
  "SPA",
]);

/**
 * "KjellCo Oktober", "Resend Jul", "Supabase JW Maj", "Kontorsplatser j": a
 * trailing month or a one- or two-letter initial says when and who, not
 * which company. Same rule
 * as the bank-side key, minus the legal forms ("Visma Spcs AB" keeps its AB).
 * Always keeps at least one token.
 */
export function stripTrailingWhenAndWho(s: string): string {
  const tokens = s.trim().split(/\s+/).filter(Boolean);
  while (tokens.length > 1) {
    const last = tokens[tokens.length - 1]!;
    if (LEGAL_FORM_TOKENS.has(last.toUpperCase().replace(/\./g, ""))) break;
    const isMonth = TRAILING_MONTH_TOKENS.has(last.toLowerCase());
    const isInitials = /^[A-ZÅÄÖ]{1,2}$/.test(last) || /^[a-zåäö]$/.test(last);
    if (!isMonth && !isInitials) break;
    tokens.pop();
  }
  return tokens.join(" ");
}
