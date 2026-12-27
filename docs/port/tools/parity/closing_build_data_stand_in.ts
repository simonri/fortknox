/**
 * What buildArsredovisningReport reads through services whose own ports are elsewhere, answered from the case
 * closing_build_data_oracle.ts has set: the trial balances, the kassaflödesanalys, the asset register and the texts of
 * Avtal och åtaganden.
 */

import { CashFlowTaxAllocationError } from "@/lib/reports/cash-flow-tax";

const books = () => (globalThis as Record<string, any>).__closingBuildData;

export const fetchTrialBalanceChart = async () => null;

export async function generateTrialBalance(
  _client: unknown,
  _companyId: string,
  periodId: string,
  options: { closingEntry: string },
) {
  const pair = books().trial_balances[periodId];
  if (!pair) throw new Error("no trial balance");
  return {
    rows: structuredClone(
      options.closingEntry === "include" ? pair.full : pair.pre_closing,
    ),
  };
}

export async function generateKassaflodesanalys() {
  const report = books().cash_flow;
  if (report === "tax") throw new CashFlowTaxAllocationError();
  if (!report) throw new Error("no cash flow");
  return structuredClone(report);
}

export const listAssets = async () => structuredClone(books().assets);

export const loadRegisterNoteTexts = async () =>
  structuredClone(books().register_texts);
