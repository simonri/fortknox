/**
 * Oracle for closing.api.11 (part 1): what the replacement of a K3 component books, and the accounts of a nedskrivning.
 * Recorded by docs/port/tools/parity/record_closing_api11_components.py.
 */
import { previewComponentReplacement } from "@/lib/bokslut/assets/component-service";
import {
  impairmentAccountsFor,
  isGoodwill,
} from "@/lib/bokslut/assets/impairment-accounts";

/* eslint-disable @typescript-eslint/no-explicit-any */
/** The rows of each table, whatever is asked of them; `.in()` alone filters. */
function reader(tables: Record<string, any[]>): any {
  const query = (rows: any[]): any =>
    new Proxy(
      {},
      {
        get: (_, method) => {
          if (method === "then")
            return (done: any) => done({ data: rows, error: null });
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

export async function replacementPlan(given: any) {
  const supabase = reader({
    assets: [given.asset],
    fiscal_periods: given.periods,
    depreciation_schedules: given.schedules,
    depreciation_schedule_components: given.splits,
  });
  try {
    const { fiscalPeriod, plan } = await previewComponentReplacement(
      supabase,
      "company",
      given.asset.id,
      given.component_id,
      given.input,
    );
    return { fiscalPeriod, plan };
  } catch (error: any) {
    return { refused: error.issues ?? error.errors ?? error.message };
  }
}

export const impairmentAccounts = (asset: any) => ({
  ...impairmentAccountsFor(asset),
  goodwill: isGoodwill(asset),
});
