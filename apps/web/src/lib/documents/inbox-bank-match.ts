/**
 * The proposal shape of Accounted's src/lib/documents/inbox-bank-match.ts (documents.api.04, whose server port is
 * services/api/src/api/documents/inbox_bank_match.py), copied to the web by documents.api.06 for the Inkorg's
 * items.ts: the browser reads the proposal off GET /items and never searches bank rows itself. RULE_LINK_BASES is
 * spelled here as lib/links/link-basis.ts spells it (bookkeeping), the one value the proposal reads from there.
 */

/** How far a proposal can be trusted: never a score, always what agreed. */
export const BANK_MATCH_EVIDENCE_LEVELS = ["exakt", "stark", "trolig"] as const;
export type BankMatchEvidenceLevel =
  (typeof BANK_MATCH_EVIDENCE_LEVELS)[number];

/** What paired the proposal, in the link-basis vocabulary (lib/links/link-basis.ts). */
export const BANK_MATCH_BASES = [
  "rule_ocr_reference",
  "rule_amount_date",
  "rule_counterparty",
] as const;
export type BankMatchBasis = (typeof BANK_MATCH_BASES)[number];

export function isBankMatchEvidenceLevel(
  value: unknown,
): value is BankMatchEvidenceLevel {
  return (
    typeof value === "string" &&
    (BANK_MATCH_EVIDENCE_LEVELS as readonly string[]).includes(value)
  );
}

export function isBankMatchBasis(value: unknown): value is BankMatchBasis {
  return (
    typeof value === "string" &&
    (BANK_MATCH_BASES as readonly string[]).includes(value)
  );
}

/** The proposal as every read answers it. */
export interface BankMatch {
  transaction_id: string;
  date: string;
  /** As the bank row carries it: signed, in `currency`. */
  amount: number;
  currency: string;
  /** What the bank row says about the other party (merchant name, else its text). */
  counterparty: string | null;
  basis: BankMatchBasis;
  evidence_level: BankMatchEvidenceLevel;
}
