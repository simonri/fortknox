/**
 * Stands in for @/lib/reports/vacation-liability and @/lib/reports/trial-balance in closing_accruals_oracle.ts: each
 * answers what the case gives, as Accounted's accrual-detector.test.ts vi.mocks them.
 */

type Given = { report: unknown; trialBalance: unknown };
const given = (globalThis as unknown as { __closingAccruals: Given })
  .__closingAccruals;

export async function generateVacationLiability(): Promise<unknown> {
  return given.report;
}

export async function generateTrialBalance(): Promise<unknown> {
  return given.trialBalance;
}
