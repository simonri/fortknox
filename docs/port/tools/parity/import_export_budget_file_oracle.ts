/**
 * What Accounted reads of a budget file and makes of it in one budget, for the Python port (import_export.api.19).
 * record_import_export_deposit_and_budget_files.py records it.
 */

import { planBudgetImport } from "@/lib/import/budget/import-budget";
import {
  BudgetFileError,
  type BudgetFileRead,
  readSieBudget,
  readSpreadsheetBudget,
} from "@/lib/import/budget/read-file";

export function budgetFile(
  file: string | (string | number)[][],
  options: {
    yearMonths: string[];
    chart: { account_number: string; account_name: string }[];
    objects: string[];
    sign?: "debit_positive" | "revenue_positive";
    replace: boolean;
    existing: {
      account_number: string;
      month: string;
      dimensions: Record<string, string>;
    }[];
  },
): unknown {
  let read: BudgetFileRead;
  try {
    read =
      typeof file === "string"
        ? readSieBudget(file)
        : readSpreadsheetBudget(file);
  } catch (error) {
    if (error instanceof BudgetFileError) return { refused: error.code };
    throw error;
  }
  const plan = planBudgetImport({
    read,
    ...options,
    objects: new Set(options.objects),
  });
  return {
    read: { ...read, accountNames: Object.fromEntries(read.accountNames) },
    plan,
  };
}
