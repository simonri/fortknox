/**
 * Oracle for closing.api.16 (part 2): the year's uppskjuten skatt as the wizard proposes it, and its movements for the K3 note.
 * Recorded by docs/port/tools/parity/record_closing_api16_deferred_tax.py.
 */
import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

/* eslint-disable @typescript-eslint/no-explicit-any */
const STAND_INS = pathToFileURL(
  resolve(__dirname, "closing_deferred_tax_stand_ins.ts"),
).href;
const REPLACED = new Set([
  "@/lib/reports/trial-balance",
  "@/lib/bokslut/framework-for-year",
  "@/lib/bokslut/assets/building-tax-service",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      REPLACED.has(specifier) &&
      context.parentURL?.endsWith("/deferred-tax-service.ts")
    ) {
      return { url: STAND_INS, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

/** The rows of each table, whatever is asked of them. */
function reader(tables: Record<string, any[]>): any {
  const query = (rows: any[]): any =>
    new Proxy(
      {},
      {
        get: (_, method) => {
          const answer = (data: any) => Promise.resolve({ data, error: null });
          if (method === "then")
            return (done: any, failed: any) => answer(rows).then(done, failed);
          if (method === "maybeSingle") return () => answer(rows[0] ?? null);
          return () => query(rows);
        },
      },
    );
  return { from: (table: string) => query(tables[table]) };
}

const service = () =>
  import("@/lib/bokslut/tax-provision/deferred-tax-service");

export async function deferredTaxProposal(given: any) {
  (globalThis as any).__deferredTax = given;
  const supabase = reader({
    deferred_tax_assessments: given.assessment ? [given.assessment] : [],
    fiscal_periods: [given.period],
  });
  return (await service()).buildDeferredTaxProposal(
    supabase,
    "company",
    given.period.id,
    { closingDeficit: given.closing_deficit },
  );
}

export async function deferredTaxMovements(given: any) {
  (globalThis as any).__deferredTax = given;
  const supabase = reader({
    fiscal_periods: [given.period],
    deferred_tax_items: given.items.map(({ period_end, ...item }: any) => ({
      ...item,
      fiscal_period: { period_end },
      journal_entry: { status: "posted" },
    })),
  });
  return (await service()).deferredTaxMovements(
    supabase,
    "company",
    given.period.id,
  );
}
