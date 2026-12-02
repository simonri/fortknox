/**
 * Stub of CARD_LEDGER_PATTERN and isCardLedgerAccount from Accounted's src/lib/cash-accounts/card-ledger.ts
 * (banking.api.13), with their TS bodies, for BookDirectlyDialog's counterparty-template prefill. The rest of the
 * file reads the card fields of CashAccount (kind, ledger_account) that banking has not ported; banking replaces
 * this file with the port.
 */

/** The ledgers a card may book on; mirrors the cash_accounts_card_shape CHECK. */
export const CARD_LEDGER_PATTERN = /^(248\d|289[0469])$/;

/** A ledger a company card may book on (a string, never a number). */
export function isCardLedgerAccount(
  account: string | null | undefined,
): account is string {
  return !!account && CARD_LEDGER_PATTERN.test(account);
}
