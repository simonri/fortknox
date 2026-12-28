/**
 * The web's part of Accounted's src/lib/import/sie-preview-mappings.ts: the
 * mapping rules themselves run on the server (import_export.api.06).
 */

const OBS_ACCOUNT = "2999";

/**
 * The class 9 source accounts the server sent to 2999 OBS-konto. A flow with a
 * mapping page shows them there for review; a flow without one names them. A
 * 2999 target chosen by hand (matchType 'manual') is not listed.
 */
export function obsAccountsOf(
  mappings: ReadonlyArray<{
    sourceAccount: string;
    targetAccount: string;
    matchType: string;
  }>,
): string[] {
  const accounts = mappings
    .filter(
      (mapping) =>
        mapping.targetAccount === OBS_ACCOUNT &&
        mapping.matchType === "class" &&
        /^9\d{3}$/.test(mapping.sourceAccount),
    )
    .map((mapping) => mapping.sourceAccount);
  return [...new Set(accounts)].sort();
}
