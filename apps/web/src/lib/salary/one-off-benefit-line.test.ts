/**
 * The payslip-form half of src/lib/salary/__tests__/one-off-benefit-line.test.ts (crm#1349):
 * the rows "Lägg till rad" builds for a one-off förmån. What the engine and the AGI make of
 * those rows is services/api/src/api/tests/salary/test_one_off_benefit_line.py.
 */
import { describe, expect, it } from "vitest";
import {
  buildManualPayslipLine,
  type ManualLineBody,
  mealBenefitSchablonFromRunParams,
} from "@/lib/salary/manual-payslip-lines";

// Skatteverket's 2026 kostförmån as the calculation freezes the payroll config on the run
// (salary_runs.calculation_params); the API test reads the same values from the config row.
const RUN_PARAMS_2026 = {
  configYear: 2026,
  kostformanHeldag: 310,
  kostformanLunch: 124,
  kostformanFrukost: 62,
};

function built(r: ReturnType<typeof buildManualPayslipLine>): ManualLineBody {
  if (!r.ok) throw new Error(`expected ok, got ${r.reason}`);
  return r.body;
}

describe("a one-off kostförmån on the payslip (crm#1349)", () => {
  it("prices nine dinners at the year schablon the calculation froze on the run", () => {
    const schablon = mealBenefitSchablonFromRunParams(RUN_PARAMS_2026);
    expect(schablon).toEqual({
      year: 2026,
      perKind: { lunch_middag: 124, frukost: 62, heldag: 310 },
    });

    const row = built(
      buildManualPayslipLine({
        item_type: "benefit_meals",
        meal_kind: "lunch_middag",
        quantity: 9,
        unit_price: schablon.perKind.lunch_middag,
      }),
    );
    expect(row).toMatchObject({
      item_type: "benefit_meals",
      description: "Kostförmån, lunch eller middag",
      quantity: 9,
      unit_price: 124,
      amount: 1116,
    });
  });

  it("builds the breakfast and övrig förmån rows the API test calculates with", () => {
    expect(
      built(
        buildManualPayslipLine({
          item_type: "benefit_meals",
          meal_kind: "frukost",
          quantity: 5,
          unit_price: 62,
        }),
      ),
    ).toMatchObject({ item_type: "benefit_meals", amount: 310 });
    expect(
      built(
        buildManualPayslipLine({ item_type: "benefit_other", amount: 2500 }),
      ),
    ).toMatchObject({ item_type: "benefit_other", amount: 2500 });
  });
});
