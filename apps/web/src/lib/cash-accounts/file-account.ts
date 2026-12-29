/**
 * What the import wizard reads of Accounted's src/lib/cash-accounts/file-account.ts (import_export.web.01): the match
 * the parse route answers with and the file's account as text. The matching rule is
 * api.cash_accounts.file_account.
 */

import type { BankFileAccountIdentity } from "@/lib/import/bank-file/types";

export interface FileAccountMatch {
  /** Where the import settles: the bank-fed, enabled row first when several match. */
  ledger_account: string;
  /** Every ledger whose cash account is the file's bank account (twins after a reconnect). */
  ledger_accounts: string[];
}

/** The file's account as the bank prints it, for the wizard. */
export function fileAccountLabel(identity: BankFileAccountIdentity): string {
  if (identity.iban) return identity.iban.replace(/(.{4})(?=.)/g, "$1 ");
  return [identity.clearing, identity.account_number]
    .filter(Boolean)
    .join(", ");
}
