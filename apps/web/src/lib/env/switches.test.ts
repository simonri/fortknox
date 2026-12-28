import { afterEach, describe, expect, it, vi } from "vitest";
import { k3ArsredovisningEnabled } from "@/lib/bokslut/arsredovisning/k3-release";
import { contractRevenueEnabled } from "./contract-revenue-switch";
import { financeLeaseEnabled } from "./finance-lease-switch";
import { fxMonthlyRevaluationEnabled } from "./fx-monthly-revaluation-switch";

const SWITCHES = [
  ["FORTKNOX_CONTRACT_REVENUE_ENABLED", contractRevenueEnabled],
  ["FORTKNOX_FINANCE_LEASE_ENABLED", financeLeaseEnabled],
  ["FORTKNOX_FX_MONTHLY_REVALUATION_ENABLED", fxMonthlyRevaluationEnabled],
  ["FORTKNOX_K3_ARSREDOVISNING_ENABLED", k3ArsredovisningEnabled],
] as const;

afterEach(() => {
  vi.unstubAllEnvs();
});

describe.each(SWITCHES)("%s", (variable, enabled) => {
  it("is off while the variable is unset", () => {
    vi.stubEnv(variable, undefined);
    expect(enabled()).toBe(false);
  });

  it.each(["", "1", "TRUE", "yes", " true"])("is off for %j", (value) => {
    vi.stubEnv(variable, value);
    expect(enabled()).toBe(false);
  });

  it('is on only for exactly "true"', () => {
    vi.stubEnv(variable, "true");
    expect(enabled()).toBe(true);
  });
});
