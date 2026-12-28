/**
 * The web's part of Accounted's src/lib/import/account-mapper.ts: what the
 * mapping step shows of a mapping and does to it. The suggestions themselves
 * are made on the server (api.sie.account_mapper).
 */

import type { AccountMapping } from "./types";

/**
 * Check if an account number is in the valid BAS range (1000-8999).
 * Standard Swedish BAS accounts are 4-digit numbers in classes 1-8.
 *
 * This is the auto-create boundary: a source account in this range can
 * always be carried into the chart under its own number (the importer derives
 * class and type from the number), so it never needs a manual target. Outside
 * it (class 9, 5-digit numbers) the user must pick a target.
 */
export function isValidBASRange(accountNumber: string): boolean {
  if (!/^\d{4}$/.test(accountNumber)) return false;
  const num = Number.parseInt(accountNumber, 10);
  return num >= 1000 && num <= 8999;
}

/**
 * What the mapper did with an account, as the mapping step names it. Null
 * only when there is no target at all, a state the unmapped filter owns.
 *
 * Read from matchType, isOverride and whether source and target are the same
 * number, never from a threshold on `confidence`: the mapper attaches one
 * fixed value per case (1 exact, 0.7 bas_range), so grading the number named
 * an identity mapping "likely".
 *
 * `from_file` is deliberately not "the company's own account": bas_range
 * covers both a source system's invention (a Fortnox 4599) and a standard
 * sub-account the BAS reference does not carry (1241 Personbilar), and
 * nothing here can tell them apart.
 *
 * `uncertain` is the one suggestion the mapper itself marks for review: a
 * class 9 account carrying amounts, placed on 2999 OBS-konto with matchType
 * 'class' (prepareSIEPreviewMappings).
 */
export type AccountMatchKind =
  | "bas"
  | "from_file"
  | "redirected"
  | "uncertain"
  | "manual";

export function resolveAccountMatch(
  mapping: AccountMapping,
): AccountMatchKind | null {
  if (!mapping.targetAccount) return null;
  // Before the identity check: remapping an account to itself is still a choice.
  if (mapping.isOverride) return "manual";
  if (mapping.matchType === "class") return "uncertain";
  if (mapping.targetAccount !== mapping.sourceAccount) return "redirected";
  if (mapping.matchType === "bas_range") return "from_file";
  return "bas";
}

/**
 * A mapped row the import asks a person to look at: the "osäkra" count on the
 * preview and mapping steps, the mapping step's filter and the import's
 * statistics. One threshold, so the steps agree (#2539): the mapping step
 * counted below 0.7 and the statistics below 0.5, which split on the 2999
 * OBS suggestion for a used class 9 account (0.5, prepareSIEPreviewMappings).
 */
export function isLowConfidenceMapping(
  mapping: Pick<AccountMapping, "targetAccount" | "confidence">,
): boolean {
  return !!mapping.targetAccount && mapping.confidence < 0.7;
}

/**
 * Get mapping statistics
 */
export function getMappingStats(mappings: AccountMapping[]): {
  total: number;
  mapped: number;
  unmapped: number;
  exact: number;
  basRange: number;
  name: number;
  class: number;
  manual: number;
  lowConfidence: number;
  averageConfidence: number;
} {
  const total = mappings.length;
  const mapped = mappings.filter((m) => m.targetAccount).length;
  const unmapped = total - mapped;

  const exact = mappings.filter((m) => m.matchType === "exact").length;
  const basRange = mappings.filter((m) => m.matchType === "bas_range").length;
  const name = mappings.filter((m) => m.matchType === "name").length;
  const classMatch = mappings.filter((m) => m.matchType === "class").length;
  const manual = mappings.filter((m) => m.matchType === "manual").length;

  const lowConfidence = mappings.filter(isLowConfidenceMapping).length;

  const confidenceSum = mappings
    .filter((m) => m.targetAccount)
    .reduce((sum, m) => sum + m.confidence, 0);
  const averageConfidence = mapped > 0 ? confidenceSum / mapped : 0;

  return {
    total,
    mapped,
    unmapped,
    exact,
    basRange,
    name,
    class: classMatch,
    manual,
    lowConfidence,
    averageConfidence,
  };
}

/**
 * Apply a user override to the mappings
 */
export function applyMappingOverride(
  mappings: AccountMapping[],
  sourceAccount: string,
  targetAccount: string,
  targetName: string,
): AccountMapping[] {
  return mappings.map((m) => {
    if (m.sourceAccount === sourceAccount) {
      return {
        ...m,
        targetAccount,
        targetName,
        confidence: 1.0,
        matchType: "manual",
        isOverride: true,
      };
    }
    return m;
  });
}
