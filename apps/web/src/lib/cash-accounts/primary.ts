import { isLedgerCurrency } from "@/lib/bookkeeping/currency-utils";
import { isBankCashAccount } from "@/lib/cash-accounts/invoice-payee";
import type { CashAccount } from "@/types";

/**
 * Web copy of the browser half of Accounted's src/lib/cash-accounts/primary.ts (banking.api.05; the server port is
 * api.cash_accounts.primary): primaryIneligibleReason, which the voucher series per cash account form
 * (VoucherSeriesPerCashAccountForm) calls per account, and paymentBankRow (usePaymentBankLedger). makePrimary is the server's (POST /cash-accounts/{id}/primary).
 */

/**
 * Why an account cannot be made the company's primary by hand, in the order
 * the checks run. 'not_found' covers another company's id as well;
 * 'forbidden' is the database's own owner/admin check.
 */
export type PrimaryIneligibleReason =
  | "not_found"
  | "forbidden"
  | "disabled"
  | "not_sek"
  | "not_bank_account";

/**
 * The UI-side mirror of the rule make_cash_account_primary enforces, so the
 * settings row never offers a button the database refuses. The database is the
 * authority; this only decides what to show.
 */
export function primaryIneligibleReason(
  account: Pick<CashAccount, "enabled" | "currency" | "ledger_account">,
): Exclude<PrimaryIneligibleReason, "not_found" | "forbidden"> | null {
  if (!account.enabled) return "disabled";
  if ((account.currency ?? "").toUpperCase() !== "SEK") return "not_sek";
  if (!isBankCashAccount(account)) return "not_bank_account";
  return null;
}

/** What paymentBankRow reads off a cash account. */
export type PaymentBankCandidate = Pick<
  CashAccount,
  "ledger_account" | "enabled" | "currency" | "is_primary"
> &
  Partial<Pick<CashAccount, "kind">>;

/**
 * The UI-side mirror of the server's payment settlement account (api.bookkeeping
 * settlement_account), for a dialog that names an account before the booking
 * and holds the company's cash accounts: the primary when it could be made
 * primary today, else the only enabled SEK bank account, else none.
 */
export function paymentBankRow<T extends PaymentBankCandidate>(
  rows: readonly T[],
): T | null {
  const primary = rows.find((row) => row.is_primary);
  if (primary && primaryIneligibleReason(primary) === null) return primary;
  const banks = rows.filter(
    (row) =>
      row.enabled &&
      (row.kind ?? "bank") === "bank" &&
      isLedgerCurrency(row.currency),
  );
  return banks.length === 1 ? banks[0] : null;
}
