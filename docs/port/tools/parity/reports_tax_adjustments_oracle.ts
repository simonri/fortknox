// What reports.api.14's Python port of tax-adjustments.ts is compared with (record_reports_tax_adjustments.py).

import {
  buildTaxAdjustmentItems,
  detectedTaxAdjustmentAccounts,
  type PersistedAdjustmentRow,
  summarizeTaxAdjustments,
} from "@/lib/reports/tax-adjustments";
import type { EntityType } from "@/types";

type Balance = {
  account_number: string;
  closing_debit: number;
  closing_credit: number;
};

export function accounts(form: EntityType | null) {
  return detectedTaxAdjustmentAccounts(form);
}

export function adjustments(
  form: EntityType | null,
  balances: Balance[],
  persisted: PersistedAdjustmentRow[],
  register: number | null,
) {
  const { items, deficitOverridden } = buildTaxAdjustmentItems(
    form,
    balances,
    persisted,
    register,
  );
  return { ...summarizeTaxAdjustments(items), deficitOverridden };
}
