/**
 * What the överavskrivningar calculation reads, answered from the case closing_overavskrivningar_oracle.ts has set: the trial
 * balance, the asset register, the year's planenliga avskrivningar and the saved tax depreciation election.
 */

/* eslint-disable @typescript-eslint/no-explicit-any */
const books = () => (globalThis as any).__closingOveravskrivningar;

export const generateTrialBalance = async () => ({
  rows: books().trial_balance,
});
export const listAssets = async () => books().assets;
export const proposeAnnualPostings = async () => ({
  items: books().assets.map((asset: any) => ({
    asset,
    existingJournalEntryId: asset.posted ? "entry" : null,
  })),
});
export const loadTaxDepreciationView = async () => books().election;
