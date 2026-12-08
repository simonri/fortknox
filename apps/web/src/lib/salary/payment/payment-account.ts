/**
 * Type stub of Accounted's src/lib/salary/payment/payment-account.ts (salary.api.12): the answer of GET
 * /api/salary/payment-account that usePaymentFileAccount reads (web_shell.web.06). The view's shape is the TS's own,
 * with payments' PayingAccountSummary and PayingAccountMissing and salary's SalaryInstructionBank inlined until their
 * owners port them; the loader is server code and comes with the route.
 */
export interface PaymentFileAccountView {
  account: {
    /** cash_accounts.id; null when no cash account row answers (a company without cash accounts). */
    cash_account_id: string | null;
    name: string | null;
    ledger_account: string;
    /** The last four characters of the IBAN the file pays from; null when there is none. */
    iban_last4: string | null;
  };
  /**
   * booked: the account a booked run's salary verifikat credits, fixed by the
   * verifikat; primary: the company's primary bank account, changed under
   * Inställningar → Bokföring.
   */
  basis: "booked" | "primary";
  /** What a pain.001 cannot be made without on the account, or null when it can pay. */
  missing: "iban" | "bic" | null;
  /** The bank whose upload instructions open first (instruction-bank.ts). */
  instruction_bank: "swedbank" | "seb" | "handelsbanken" | "nordea" | null;
  /** The account's bank is Swedbank (a savings bank included): its files need Swedbank's SignerID and Corporate Pay id. */
  swedbank: boolean;
  /** The account's bank is Nordea: its files need Nordea's Signer ID. */
  nordea: boolean;
}
