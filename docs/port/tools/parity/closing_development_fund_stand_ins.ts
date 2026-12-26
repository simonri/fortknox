/**
 * What the fond för utvecklingsutgifter reads through services with parity of their own, answered from the case
 * closing_value_adjustments_oracle.ts has set: the trial balance, the year's framework, the proposed depreciation and the
 * register's carrying amounts at a day.
 */

/* eslint-disable @typescript-eslint/no-explicit-any */
const given = () => (globalThis as any).__developmentFund;

export const generateTrialBalance = async () => ({
  rows: given().trial_balance,
});
export const frameworkForYear = async () => given().framework;
export const proposeAnnualPostings = async () => ({ items: given().due });
export const loadCarryingAmountsAt = async (
  _supabase: any,
  _companyId: string,
  assets: any[],
  day: string,
) =>
  new Map(
    assets.map((asset) => [asset.id, given().carrying[day][asset.id] ?? 0]),
  );
