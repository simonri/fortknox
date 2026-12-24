/**
 * The web half of Accounted's src/lib/salary/payment/payable.ts: the OverpaidEmployee shape the bank list and the
 * payment previews name. The payable rule itself is the server's (api.salary.payment.payable).
 */

/** An employee a correction overpaid: left out of the payment, named so the person handles it. */
export interface OverpaidEmployee {
  employee_id: string;
  name: string;
  /** Positive: how much more the chain paid than the corrected net. */
  amount: number;
}
