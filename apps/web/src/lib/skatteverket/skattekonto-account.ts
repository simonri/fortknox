// Web copy of Accounted's src/lib/skatteverket/skattekonto-account.ts (skatteverket.api.07): the accounts and their guard, the parts the browser reads. The owner ports the resolvers on the API.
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
