// Types of the förenklat årsbokslut's response, for ForenklatArsbokslutView (closing.web.02): copied from Accounted's
// src/lib/bokslut/forenklat-arsbokslut/{types,service}.ts. The API's are api/closing/forenklat_arsbokslut/.

import type { LegalFormProfile } from "@/lib/company/forms";

/** An account behind a post, for the JSON and the screen. The PDF never shows accounts. */
export interface K1PostAccount {
  account_number: string;
  account_name: string;
  current: number;
  previous: number | null;
}

export interface K1StatementRow {
  kind: "rubrik" | "post" | "summa";
  key: string;
  label: string;
  /** Null on a rubrik. */
  current: number | null;
  /** Null on a rubrik, and on every row when there is no comparison year. */
  previous: number | null;
  /** Posts only. */
  accounts?: K1PostAccount[];
}

export type K1CheckCode =
  // Blockers: the PDF is refused while any of these holds.
  | "YEAR_NOT_CLOSED"
  | "ACCOUNT_OUTSIDE_LAYOUT"
  | "AVSATTNING_BOOKED"
  | "BALANCE_SHEET_UNBALANCED"
  | "RESULT_DIFFERS_FROM_CLOSING_ACCOUNT"
  | "ELIGIBILITY_NOT_CONFIRMED"
  // Warnings: the document can be made, but something needs a look.
  | "PREPAID_MEMBER_FEES"
  | "MEMBER_FEE_RECEIVABLES"
  | "NETTOOMSATTNING_ABOVE_LIMIT"
  | "COMPARATIVE_YEAR_UNAVAILABLE"
  | "COMPARATIVE_YEAR_DERIVED"
  | "COMPARATIVE_YEAR_UNBALANCED";

export interface K1Check {
  code: K1CheckCode;
  message: string;
}

export interface K1Amounts {
  current: number;
  previous: number | null;
}

export interface ForenklatArsbokslutSignatory {
  name: string;
  /** Ordförande, kassör, ledamot: printed under the name; null prints none. */
  role: string | null;
}

export interface ForenklatArsbokslutPeriod {
  fiscal_period_id: string;
  name: string;
  period_start: string;
  period_end: string;
}

export interface ForenklatArsbokslut {
  regelverk: NonNullable<LegalFormProfile["filings"]["forenklatArsbokslut"]>;
  company: { name: string; org_number: string | null };
  fiscal_period: ForenklatArsbokslutPeriod & { is_closed: boolean };
  /** The comparison year, or null in the first year (or when it could not be read: see warnings). */
  previous_period: ForenklatArsbokslutPeriod | null;
  resultatrakning: K1StatementRow[];
  balansrakning: K1StatementRow[];
  totals: {
    aretsOverUnderskott: K1Amounts;
    summaTillgangar: K1Amounts;
    summaEgetKapitalOchSkulder: K1Amounts;
    nettoomsattning: K1Amounts;
  };
  eligibility: { confirmed: boolean; confirmed_at: string | null };
  notes: string | null;
  signatories: ForenklatArsbokslutSignatory[];
  /** Why the PDF is refused; empty when it can be made. */
  blockers: K1Check[];
  warnings: K1Check[];
}
