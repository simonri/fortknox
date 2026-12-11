/**
 * Web copy of Accounted's src/lib/payments/paying-account-label.ts (banking.api.17), copied ahead by
 * tenancy.delta.06 for SalarySettingsContent's paying-account row (row in docs/port/manifest/stubs/tenancy.csv);
 * banking records it as `also web:`.
 */

/** lib/payments/paying-account.ts PayingAccountSummary: the account a payment file pays from. */
export interface PayingAccountSummary {
  /** cash_accounts.id; null when no cash account row answers (a company without cash accounts). */
  cash_account_id: string | null;
  name: string | null;
  ledger_account: string;
  /** The last four characters of the IBAN the file pays from; null when there is none. */
  iban_last4: string | null;
}

/** The account's name with its ledger account: "Företagskonto (1930)", or the ledger account alone. */
export function payingAccountName(
  account: Pick<PayingAccountSummary, "name" | "ledger_account">,
): string {
  return account.name
    ? `${account.name} (${account.ledger_account})`
    : account.ledger_account;
}

/** The name followed by the last four characters of the IBAN the file pays from: "Företagskonto (1930) · …7466". */
export function payingAccountDisplay(account: PayingAccountSummary): string {
  const name = payingAccountName(account);
  return account.iban_last4 ? `${name} · …${account.iban_last4}` : name;
}
