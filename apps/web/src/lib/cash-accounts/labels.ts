/**
 * Port of Accounted's src/lib/cash-accounts/labels.ts (banking.api.05): which bank a cash account belongs to, for
 * the Konto cell on /transactions and the brand marks on the agents pages.
 *
 * The bank is the connection's bank_name (what the person picked in the
 * connect flow), read through cash_accounts.bank_connection_id; an account
 * without a connection (bank-file import, manual) falls back to its own name.
 *
 * Never the payee columns. cash_accounts.bank_name and account_number are
 * what the company PRINTS on customer invoices (CashAccountPayeeFields); the
 * 20260904010000 backfill, and an admin in settings, may put those details on
 * any bank account of the company.
 *
 * Pure: no API client, no logger, safe in the client bundle.
 */

import { bankLogoUrl } from "@/lib/reconciliation/bank-logos";
import type { CashAccount } from "@/types";

/**
 * A cash_accounts row with its connection's bank name and status embedded
 * (GET /cash-accounts embeds `bank_connection: {bank_name, status}`). The
 * status tells a live claim from one left on a revoked connection.
 */
export type CashAccountWithBank = CashAccount & {
  bank_connection: { bank_name: string | null; status?: string | null } | null;
};

/** The bank the account belongs to, or null when nothing names it. */
export function cashAccountBankName(
  account: CashAccountWithBank,
): string | null {
  return account.bank_connection?.bank_name || account.name || null;
}

/**
 * Konto cell text: the bank plus the account's last digits (from its bank
 * IBAN, the identity every sync writes), or its ledger account when the
 * account has no IBAN. A company card shows its card's last four digits.
 */
export function cashAccountKontoLabel(account: CashAccountWithBank): string {
  const bank = cashAccountBankName(account) ?? "";
  // A company card has no IBAN: its last four digits name it ("Eurocard
  // ••3667"), its ledger account when none was given.
  if (account.kind === "card") {
    const last4 = account.card_last4?.[0];
    return `${bank} ${last4 ? `••${last4}` : account.ledger_account}`.trim();
  }
  const iban = account.iban?.replace(/\s/g, "") ?? "";
  const tail = iban ? `••${iban.slice(-4)}` : account.ledger_account;
  return `${bank} ${tail}`.trim();
}

/**
 * The brand mark for the account: matched on the connection's bank name
 * first, then the account's own name (a Sparbank connects through Swedbank
 * and may only be recognisable by its account name).
 */
export function cashAccountLogoUrl(
  account: CashAccountWithBank,
): string | null {
  return bankLogoUrl(account.bank_connection?.bank_name, account.name);
}
