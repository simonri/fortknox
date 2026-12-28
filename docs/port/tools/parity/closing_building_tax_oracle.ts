/**
 * Oracle for closing.api.10 (part 3): the tax plan of a building, INK2S 4.9 and the carrying amount at a day.
 * Recorded by docs/port/tools/parity/record_closing_api10_building_tax.py.
 */
import {
  buildingTaxAdjustment,
  taxDepreciationBefore,
  taxDepreciationForYear,
  taxPlanForYear,
  taxValueAt,
} from "@/lib/bokslut/assets/building-tax";
import { carryingAmountAt } from "@/lib/bokslut/assets/carrying-amount";

/* eslint-disable @typescript-eslint/no-explicit-any */
export const taxPlan = (asset: any, period: any) => {
  const plan = taxPlanForYear(asset, period.period_start);
  return (
    plan && {
      ...plan,
      before: taxDepreciationBefore(plan, period.period_start),
      year: taxDepreciationForYear(plan, period),
      value: taxValueAt(plan, period.period_end),
    }
  );
};

export const adjustment = (inputs: any, period: any) =>
  buildingTaxAdjustment(inputs, period);

export const carryingAmount = (
  asset: any,
  day: string,
  total: number,
  byComponent: Record<string, number>,
) =>
  carryingAmountAt(asset, day, {
    total,
    byComponent: new Map(Object.entries(byComponent)),
  });
