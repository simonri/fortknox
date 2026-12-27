/**
 * What the uppskjuten skatt reads through services with parity of their own, answered from the case
 * closing_deferred_tax_oracle.ts has set: the trial balance, the year's framework and the buildings on their tax plan.
 */

/* eslint-disable @typescript-eslint/no-explicit-any */
const given = () => (globalThis as any).__deferredTax;

export const generateTrialBalance = async () => ({
  rows: given().trial_balance,
});
export const frameworkForYear = async () => given().framework;
export const loadBuildingTemporaryDifferences = async () => given().buildings;
