/**
 * Type-only web copy of Accounted's src/lib/tax/ku-signal.ts (tax.api.04) KuSignalTrigger, the shape GET
 * /settings/ku-signal answers with (api.companies.settings_endpoints), read by TaxSettingsForm (tenancy.delta.05).
 * Row: docs/port/manifest/stubs/tenancy.csv.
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
