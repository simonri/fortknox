/**
 * The account memory of Accounted's src/components/payments/PaymentAccountPicker.tsx (banking.web.10), copied ahead by
 * salary.web.05 for PaySalaryViaBankDialog (row in docs/port/manifest/stubs/salary.csv). The picker comes with banking.
 */

/** The account paid from last time, per browser: the one the person most likely wants again. */
const ACCOUNT_MEMORY_KEY = "accounted.bank_payments.account";

export function rememberPaymentAccount(id: string) {
  try {
    window.localStorage.setItem(ACCOUNT_MEMORY_KEY, id);
  } catch {
    // Private windows and blocked storage: the default is the first payable account.
  }
}
