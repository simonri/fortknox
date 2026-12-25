/**
 * KuSignalTrigger of Accounted's src/lib/tax/ku-signal.ts: the shape GET /settings/ku-signal answers with. The rule
 * itself runs in the API (api.tax.ku_signal).
 */

/** Outtagen vinstutdelning. */
type DividendAccount = "2898";

export type KuSignalTrigger =
  | {
      kind: "owner_loan_interest";
      year: number;
      amount: number;
      interest_accounts: string[];
      loan_accounts: string[];
    }
  | { kind: "dividend"; account_number: DividendAccount; amount: number };
