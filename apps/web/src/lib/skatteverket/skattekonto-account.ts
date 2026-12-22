/**
 * The skattekonto's ledger account for one company (PH 175): the constants of
 * Accounted's src/lib/skatteverket/skattekonto-account.ts, which explains the
 * two practices (1630, or 2012 for an enskild firma that runs it in eget
 * kapital).
 *
 * Fortknox: the browser's copy, first needed by reconciliation.delta.01's
 * AccountOverview; the resolver and the rest are skatteverket.api.07's.
 */

/** The default, and the only account outside an enskild firma. */
export const SKATTEKONTO_ACCOUNT_DEFAULT = "1630";

/** An enskild firma's alternative, in eget kapital (BAS K1 chart). */
export const SKATTEKONTO_ACCOUNT_EQUITY = "2012";

export const SKATTEKONTO_LEDGER_ACCOUNTS = [
  SKATTEKONTO_ACCOUNT_DEFAULT,
  SKATTEKONTO_ACCOUNT_EQUITY,
] as const;
export type SkattekontoLedgerAccount =
  (typeof SKATTEKONTO_LEDGER_ACCOUNTS)[number];

export function isSkattekontoLedgerAccount(
  value: unknown,
): value is SkattekontoLedgerAccount {
  return (
    value === SKATTEKONTO_ACCOUNT_DEFAULT ||
    value === SKATTEKONTO_ACCOUNT_EQUITY
  );
}
