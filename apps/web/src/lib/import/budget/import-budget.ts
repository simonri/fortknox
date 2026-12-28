/**
 * The shape POST /budgets/{id}/import and its /preview answer, for BudgetImportDialog. The import itself runs on the
 * server (src/lib/import/budget, import_export.api.19).
 */
import type { BudgetSaveCounts } from "@/components/budget/budget-api";

export type BudgetFileFormat = "sie" | "long" | "wide";
export type BudgetImportSign = "debit_positive" | "revenue_positive";

export interface BudgetFileIssue {
  line: number;
  /** What could not be read: the SIE record, the amount, the month, the dimension. */
  reason: "record" | "amount" | "month" | "dimension";
}

export interface BudgetImportSummary {
  format: BudgetFileFormat;
  /** The sign the amounts were read in. */
  sign: BudgetImportSign;
  /** What the file's class 3 rows suggest (null for SIE, or without class 3 rows). */
  detected_sign: BudgetImportSign | null;
  replace: boolean;
  rows_read: number;
  /** Non-zero cells the file gives the budget. */
  cells: number;
  accounts: number;
  /** Source accounts the mapper moved to another number. */
  mapped_accounts: { source: string; target: string }[];
  skipped: {
    /** Source accounts the kontoplan has no target for. */
    accounts_not_in_chart: string[];
    /** Balance accounts (1xxx-2xxx): a budget covers resultatkonton only. */
    balance_accounts: string[];
    /** Objects the dimension registry does not have. */
    unknown_objects: { dim_no: string; code: string }[];
    /** Rows of the skipped kinds above, together. */
    rows: number;
    /** Rows for months outside the budget's year. */
    months_outside_year: number;
    /** Rows the file has but that could not be read. */
    unreadable: BudgetFileIssue[];
    unreadable_count: number;
  };
  /** SIE: the file's years (#RAR), so the preview can say which year it read. */
  file_years: { year_index: number; start: string; end: string }[];
  /** The budget per class and the result, in the resultatrapport's sign (revenue positive). */
  class_totals: { account_class: number; amount: number }[];
  result: number;
  /** The amounts read in this sign look turned around: revenue below zero, or costs above zero. */
  sign_suspect: boolean;
}

export type BudgetImportResult = BudgetSaveCounts & BudgetImportSummary;
