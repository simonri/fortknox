// The keyword categories and the category names of src/lib/tax/expense-warnings.ts, recorded by record_tax_expense.py.
import {
  getCategoryDisplayName,
  MEAL_PATTERN,
  suggestCategory,
} from "@/lib/tax/expense-warnings";

export const keywords = (text: string) => [
  suggestCategory(text),
  MEAL_PATTERN.test(text),
];

export const displayName = (category: string) =>
  getCategoryDisplayName(category);
