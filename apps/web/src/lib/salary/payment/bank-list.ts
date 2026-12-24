/**
 * The web half of Accounted's src/lib/salary/payment/bank-list.ts: the SalaryBankList shape PaymentBankList reads
 * from GET /salary/runs/{id}/payment-file/bank-list. The builder and its error mapping are the server's
 * (api.salary.payment). The Pick over SalaryPaymentFileOk (build-payment-file.ts) is spelled out here, since the
 * builder has no web copy.
 */
import type { OverpaidEmployee } from "@/lib/salary/payment/payable";
import type { SalaryPaymentFileFormat } from "@/lib/salary/payment-format";

/**
 * One payment the file carries, in file order: the banklista line. Built from
 * the same payee array the generator wrote, so the list and the file cannot
 * disagree.
 */
export interface SalaryPaymentFilePayee {
  employeeId: string;
  name: string;
  /** Clearing number and the last four digits of the account (maskPayeeAccount). */
  maskedAccount: string;
  /** The amount in the file, rounded to öre. */
  amount: number;
  /**
   * What ties the line to its record in the file: the EndToEndId (pain.001)
   * or the utbetalningsnummer on the TK40/TK14 pair (Bankgirot LB).
   */
  reference: string;
}

/** The payer as the file names it. */
export interface SalaryPaymentFilePayer {
  name: string;
  orgNumber: string | null;
  /** The debtor IBAN (pain.001) or the sender bankgiro (LB), as written in the file. */
  account: string;
}

/** A correction run's file: what it corrects and whom it overpaid. */
export interface SalaryPaymentFileCorrection {
  correctsRunId: string;
  overpaid: OverpaidEmployee[];
}

export interface SalaryBankList {
  format: SalaryPaymentFileFormat;
  filename: string;
  paymentDate: string;
  periodLabel: string;
  /** Employees that appear in the file (positive payout). */
  employeeCount: number;
  /** Sum of `payees[].amount`: the file's control sum (pain.001 CtrlSum, LB TK29). */
  totalAmount: number;
  /** The payments the file carries, in file order (the banklista). */
  payees: SalaryPaymentFilePayee[];
  payer: SalaryPaymentFilePayer;
  /** Non-blocking Swedish annotations the caller should surface. */
  warnings: string[];
  /**
   * Set for a correction run (rättelsekörning): every amount is the
   * difference against what the corrected run already paid, and an employee
   * it overpaid is left out and named with the amount. Null for an ordinary run.
   */
  correction: SalaryPaymentFileCorrection | null;
}
