// Port of Accounted's src/lib/bokslut/pagaende-arbeten/types.ts for the browser, with the result types of its
// calculator.ts that the shapes name; the calculation itself runs in the API (api.closing.contract_revenue_calculator).

import type { AccountingFramework } from "@/types";

export type ContractRevenueMethod = "successiv" | "fardigstallande";

export interface ContractPosition {
  id: string;
  name: string;
  /** Färdigställandegrad in percent (fast pris under successiv vinstavräkning), else null. */
  fardigstallandegrad_procent: number | null;
  /** Income recognised to date, cumulative. */
  upparbetad_intakt: number;
  /** Upparbetad intäkt less fakturerat: positive an asset, negative a liability. */
  netto: number;
  /** Provision for the expected loss not yet in the recognised result. */
  befarad_forlust: number;
  /** Färdigställandemetoden: capitalised costs and invoiced amounts of an unfinished contract. */
  balanserade_utgifter: number;
  fakturerat_skuld: number;
}

export type ContractRevenueIssueCode =
  | "CONTRACT_GRADE_MISSING"
  | "CONTRACT_ESTIMATE_BELOW_INCURRED"
  | "CONTRACT_LOPANDE_VALUE_MISSING";

export interface ContractRevenueIssue {
  code: ContractRevenueIssueCode;
  contractId: string;
}

export interface ContractRevenueLine {
  account_number: string;
  debit_amount: number;
  credit_amount: number;
  line_description: string;
}

export interface ContractRevenueResult {
  method: ContractRevenueMethod;
  positions: ContractPosition[];
  /** Target balances (debit positive) of the position accounts after the adjustment. */
  targets: Record<string, number>;
  /** The adjustment's journal lines, balanced; empty when the ledger already holds the positions. */
  lines: ContractRevenueLine[];
  issues: ContractRevenueIssue[];
}

/**
 * The stored shapes of pågående arbeten (contract_revenue_settings,
 * contract_revenue_contracts) and the year's preview, shared by the service
 * (register.ts) and the page. Pure types: safe in a client component.
 */

export interface ContractRevenueSettings {
  method: ContractRevenueMethod;
  revenue_account: string;
}

export interface ContractRow {
  id: string;
  company_id: string;
  name: string;
  kind: "fast_pris" | "lopande_rakning";
  /** The balansdag the figures below are stated for. */
  figures_as_of: string;
  contract_value: number | string;
  expected_total_cost: number | string;
  costs_to_date: number | string;
  billed_to_date: number | string;
  retained_amounts: number | string;
  reliable_outcome: boolean;
  grade_method: "utgifter" | "undersokning" | "fysisk";
  stated_grade: number | string | null;
  reimbursable_costs: number | string | null;
  value_worked: number | string | null;
  substantially_complete: boolean;
  created_at?: string;
}

export type ContractRowInput = Omit<
  ContractRow,
  "id" | "company_id" | "created_at"
>;

export interface ContractRevenueYearPreview {
  method: ContractRevenueMethod;
  balansdag: string;
  /** The year's framework: the year is booked only under K3 (kapitel 23). */
  framework: AccountingFramework;
  revenue_account: string;
  positions: ContractRevenueResult["positions"];
  lines: ContractRevenueResult["lines"];
  issues: Array<{ code: string; contract: string }>;
  /** Uppdrag whose figures are stated for another day than balansdagen. */
  stated_on_other_day: string[];
  /**
   * What the position accounts hold beyond the register's own verifikat on
   * balansdagen (debit positive): left as it is by the booking.
   */
  unregistered: Array<{ account: string; amount: number }>;
}
