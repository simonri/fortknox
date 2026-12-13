// Fortknox: owner-value web copy of Accounted's src/lib/bookkeeping/bank-leg.ts (isCashLedger only, its TS body at
// the f55bc8614 pin), copied by bookkeeping.delta.06 for voucher-display-amount.ts; bookkeeping.api.14 owns the file.

/** A company cash ledger: the BAS 19xx accounts (kassa, plusgiro, bank). */
export function isCashLedger(
  account: string | null | undefined,
): account is string {
  return !!account && /^19\d{2}$/.test(account);
}
