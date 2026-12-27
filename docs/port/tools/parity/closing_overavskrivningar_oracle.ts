/**
 * Oracle for closing.api.08 (part 2): the överavskrivningar calculation over planted books and the entry it proposes. Recorded by
 * docs/port/tools/parity/record_closing_api08_overavskrivningar.py.
 *
 * Accounted adds kronor in doubles and rounds each total to the öre; `settled` drops what drift is left (under a millionth of a
 * krona) and nothing else.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

/* eslint-disable @typescript-eslint/no-explicit-any */
const STAND_INS = pathToFileURL(
  resolve(__dirname, "closing_overavskrivningar_stand_ins.ts"),
).href;
const REPLACED = new Set([
  "@/lib/bokslut/assets/asset-service",
  "@/lib/bokslut/assets/depreciation-engine",
  "@/lib/bokslut/assets/tax-depreciation-service",
  "@/lib/reports/trial-balance",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      REPLACED.has(specifier) &&
      context.parentURL?.includes("/lib/bokslut/reserves/")
    ) {
      return { url: STAND_INS, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

function settled(value: any): any {
  if (typeof value === "number") {
    const ore = Math.round(value * 100) / 100;
    return Math.abs(ore - value) < 1e-6 ? ore : value;
  }
  if (Array.isArray(value)) return value.map(settled);
  if (value && typeof value === "object")
    return Object.fromEntries(
      Object.entries(value)
        .filter(([, item]) => item !== undefined)
        .map(([key, item]) => [key, settled(item)]),
    );
  return value;
}

/** The fiscal periods through the filters the calculator sets. */
function periods(rows: any[]): any {
  let found = [...rows];
  const query: any = {
    select: () => query,
    eq: () => query,
    lte: (column: string, value: string) => {
      found = found.filter((row) => row[column] <= value);
      return query;
    },
    order: (column: string) => {
      found.sort((a, b) => b[column].localeCompare(a[column]));
      return query;
    },
    limit: async (count: number) => ({
      data: found.slice(0, count),
      error: null,
    }),
  };
  return query;
}

export async function calculate(books: any) {
  (globalThis as any).__closingOveravskrivningar = books;
  const { calculateOveravskrivningar } = await import(
    "@/lib/bokslut/reserves/overavskrivningar-calculator"
  );
  return settled(
    await calculateOveravskrivningar({
      supabase: { from: () => periods(books.fiscal_periods) } as any,
      companyId: "co",
      fiscalPeriod: books.fiscal_period,
      entityType: books.entity_type,
    }),
  );
}

export async function propose(
  additionalAmount: number,
  category: any,
  computation: any,
) {
  const { proposeOveravskrivningar } = await import(
    "@/lib/bokslut/reserves/overavskrivningar-service"
  );
  return settled(
    proposeOveravskrivningar({
      additionalAmount,
      category: category ?? undefined,
      computation: computation ?? undefined,
    }),
  );
}
