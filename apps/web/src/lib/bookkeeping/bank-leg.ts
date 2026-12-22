/**
 * Owner-module values of Accounted's src/lib/bookkeeping/bank-leg.ts (bookkeeping.api.14), isCashLedger copied
 * verbatim as a typed stub value (RULINGS 1): the web copy of lib/inkorg/owner-paid.ts (documents.api.07) reads it to
 * keep a private or balance-sheet template off a cost line. Pinned by owner-paid.test.ts (templateCostAccount); its
 * row in docs/port/manifest/stubs/documents.csv is closed by bookkeeping, which replaces this file with the port.
 * bankNetAccountTest came with BulkBookDialog (banking.delta.04, stubs/banking.csv), pinned by bulk-book-delta04.test.tsx.
 */

/** A company cash ledger: the BAS 19xx accounts (kassa, plusgiro, bank). */
export function isCashLedger(
  account: string | null | undefined,
): account is string {
  return !!account && /^19\d{2}$/.test(account);
}

/**
 * Which lines of a verifikat are the bank side of a batch of bank rows, given
 * the ledgers those rows settle on: the rule bulk_book_transactions measures
 * its bank net with (migration 20261010200000), here for the dialog that
 * previews it. A line counts when its account is one of those ledgers, or,
 * when any of them is a 19xx cash ledger, anywhere in 1900-1999.
 *
 * So rows on 19xx accounts keep the rule they always had (the whole range
 * must move by their sum), and a cash account kept elsewhere, such as a
 * payment provider's balance on 1686, is measured on its own ledger alone: a
 * payout from it debits 1930, which is the other end of the transfer and not
 * that row's bank side.
 */
export function bankNetAccountTest(
  settlementLedgers: readonly string[],
): (account: string) => boolean {
  const ledgers = new Set(settlementLedgers);
  const anyCashLedger = settlementLedgers.some(isCashLedger);
  return (account) =>
    ledgers.has(account) || (anyCashLedger && isCashLedger(account));
}
