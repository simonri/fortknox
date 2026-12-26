/**
 * Oracle for closing.api.11 (part 2): what a nedskrivning or its reversal books, the split of a plain asset at the
 * transition to K3, the fond för utvecklingsutgifter and the bostadsrättsförening's chapter 38 facts and key ratios.
 * Recorded by docs/port/tools/parity/record_closing_api11_adjustments.py.
 */
import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

/* eslint-disable @typescript-eslint/no-explicit-any */
const STAND_INS = pathToFileURL(
  resolve(__dirname, "closing_development_fund_stand_ins.ts"),
).href;
const REPLACED = new Set([
  "@/lib/reports/trial-balance",
  "@/lib/bokslut/framework-for-year",
  "./assets/depreciation-engine",
  "./assets/register-carrying-amounts",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      REPLACED.has(specifier) &&
      context.parentURL?.endsWith("/development-fund.ts")
    ) {
      return { url: STAND_INS, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

/** The rows of each table, whatever is asked of them; `.in()` alone filters. */
function reader(tables: Record<string, any[]>): any {
  const query = (rows: any[]): any =>
    new Proxy(
      {},
      {
        get: (_, method) => {
          if (method === "then")
            return (done: any, failed: any) =>
              Promise.resolve({ data: rows, error: null }).then(done, failed);
          if (method === "maybeSingle")
            return async () => ({ data: rows[0] ?? null, error: null });
          if (method === "in")
            return (column: string, values: any[]) =>
              query(rows.filter((row) => values.includes(row[column])));
          return () => query(rows);
        },
      },
    );
  return { from: (table: string) => query(tables[table]) };
}

export async function valueAdjustmentPlan(given: any) {
  const { previewValueAdjustment } = await import(
    "@/lib/bokslut/assets/value-adjustment-service"
  );
  const supabase = reader({
    assets: [given.asset],
    fiscal_periods: given.periods,
    depreciation_schedules: given.schedules,
    depreciation_schedule_components: given.splits,
  });
  try {
    const { asset: _asset, ...plan } = await previewValueAdjustment(
      supabase,
      "company",
      given.asset.id,
      given.input,
    );
    return plan;
  } catch (error: any) {
    return { refused: error.reason ?? error.message };
  }
}

export async function transitionSplit(figures: any, components: any) {
  const { transitionSplitRows } = await import(
    "@/lib/bokslut/assets/transition-split"
  );
  return transitionSplitRows(figures, components);
}

export async function developmentFund(given: any) {
  const { buildDevelopmentFundProposal } = await import(
    "@/lib/bokslut/development-fund"
  );
  (globalThis as any).__developmentFund = given;
  const supabase = reader({
    companies: [{ development_expenditure_model: given.model }],
    fiscal_periods: [given.period],
    assets: given.assets,
  });
  const built = await buildDevelopmentFundProposal(
    supabase,
    "company",
    given.period.id,
    given.form,
  );
  return built && { ...built, warning: built.warning ?? null };
}

export async function brfKeyRatios(years: any, rows: any, mapping: any) {
  const { buildBrfKeyRatioTable, ledgerFactsForKeyRatios } = await import(
    "@/lib/bokslut/brf/key-ratios"
  );
  return {
    table: buildBrfKeyRatioTable(years),
    ledger: ledgerFactsForKeyRatios(rows, mapping),
  };
}

export async function brfFacts(input: any, context: any) {
  const { BRF_DISCLOSURE_REQUIREMENTS, buildBrfForvaltningsberattelseFacts } =
    await import("@/lib/bokslut/brf/chapter-38-disclosures");
  const { energyExclusions, issues } = buildBrfForvaltningsberattelseFacts(
    input,
    { years: [], issues: [] },
    context,
  );
  return {
    energyExclusions,
    issues,
    requirements: BRF_DISCLOSURE_REQUIREMENTS,
  };
}
