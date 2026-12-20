/**
 * Owner-module value of Accounted's src/lib/bookkeeping/bank-leg.ts (bookkeeping.api.14), isCashLedger copied
 * verbatim as a typed stub value (RULINGS 1): the web copy of lib/inkorg/owner-paid.ts (documents.api.07) reads it to
 * keep a private or balance-sheet template off a cost line. Pinned by owner-paid.test.ts (templateCostAccount); its
 * row in docs/port/manifest/stubs/documents.csv is closed by bookkeeping, which replaces this file with the port.
 */

/** A company cash ledger: the BAS 19xx accounts (kassa, plusgiro, bank). */
export function isCashLedger(
  account: string | null | undefined,
): account is string {
  return !!account && /^19\d{2}$/.test(account);
}
