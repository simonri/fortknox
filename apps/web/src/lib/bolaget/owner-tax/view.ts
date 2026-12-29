// The shapes GET /bolaget/owner-tax answers, as far as the page reads them (Accounted's K10YearView, OwnerLoansView, SpecialListRow, Ku20Status and BoardLoansNote of src/lib/bolaget/owner-tax/{k10,loans-view,ku20,arl-note}.ts; built by services/api's api/corporate/owner_tax).

import type {
  LoanDirection,
  LoanException,
  LoanKind,
  LoanRelation,
  LoanStatus,
} from "./types";

interface Notice {
  code: string;
  message_sv: string;
}

export interface K10OwnerView {
  party_id: string;
  name: string;
  shares_at_start: number;
  inputs: {
    saved_dividend_space: number;
    cost_basis_override: number | null;
    payroll_base_override: number | null;
    own_pay_override: number | null;
    uses_basic_amount: boolean;
    note: string | null;
  };
  result: {
    lines: Array<{
      key: string;
      label_sv: string;
      /** Kronor to the öre, or percent for ownership_share and interest_rate. */
      amount: number;
      unit: "sek" | "percent";
      detail_sv: string;
    }>;
    total_limit: number;
    dividend: number;
    saved_space_carried_forward: number;
  };
  warnings: Notice[];
}

export interface K10YearView {
  income_year: number;
  supported: boolean;
  supported_years: number[];
  /** Why there is no underlag for the year (unsupported), in Swedish. */
  unsupported_reason_sv: string | null;
  famansforetag: { value: boolean; confirmed: boolean };
  payroll: { year: number; total: number; runs: number };
  owners: K10OwnerView[];
  /** Company holders at the start of the year: no K10 for them. */
  company_holders: Array<{ party_id: string; name: string; shares: number }>;
}

export interface OwnerLoanView {
  owner_loan_id: string;
  party: { party_id: string; name: string };
  kind: LoanKind;
  direction: LoanDirection;
  relation: LoanRelation;
  account: string | null;
  principal: number;
  outstanding: number;
  interest_rate: number | null;
  start_date: string;
  terms: string | null;
  exception: LoanException;
  exception_note: string | null;
  status: LoanStatus;
  repaid_on: string | null;
  loan_ban: {
    status: "not_applicable" | "outside_circle" | "exception" | "prohibited";
    /** Goes on the 21:10 special list. */
    special_list: boolean;
  };
  interest: Array<{
    income_year: number;
    interest_amount: number;
    tax_withheld: number;
  }>;
}

export interface OwnerLoansView {
  as_of: string;
  loans: OwnerLoanView[];
  reconciliation: Array<{
    account: string;
    register_amount: number;
    /** Null when the ledger could not be read. */
    ledger_amount: number | null;
    difference: number | null;
    matches: boolean | null;
  }>;
  /** Active loans the check flags (no exception clears them). */
  flagged: number;
}

export interface SpecialListRow {
  owner_loan_id: string;
}

export interface Ku20Status {
  income_year: number;
  recipients: Array<{
    party_id: string;
    name: string;
    /** Masked personnummer; never the full one. */
    identity: string | null;
    tax_withheld: number;
    /** Fields 503 and 001: whole kronor, öre dropped. */
    reported_interest: number;
    reported_tax: number;
    /** Field 061: a delägare in a fåmansföretag, or a närstående. */
    delagare: boolean;
    /** 30 % of the interest when the company is a fåmansföretag and the recipient a delägare; null otherwise. */
    expected_tax: number | null;
  }>;
  blockers: Array<Notice & { party_id?: string }>;
  warnings: Array<Notice & { party_id?: string }>;
  ready: boolean;
}

/** The ÅRL 5:18 note on loans to the board and the VD. */
export interface BoardLoansNote {
  balance_date: string;
  /** False when the company has no such loan or security: no note is needed. */
  applicable: boolean;
  heading_sv: string;
  text_sv: string | null;
}
