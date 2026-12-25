/**
 * Oracle for closing.api.05 (part 1): NE-bilaga sida 2 of an enskild firma, the disposition functions the preview and the
 * commit share, and the whole bokslutsdispositioner proposal. Recorded by docs/port/tools/parity/record_closing_api05.py.
 *
 * Accounted adds kronor in doubles and leaves some sums unrounded; the port adds the same öre exactly. `settled` drops that
 * drift (under a millionth of a krona) and nothing else.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

/* eslint-disable @typescript-eslint/no-explicit-any */
const STAND_INS = pathToFileURL(
  resolve(__dirname, "closing_dispositions_stand_ins.ts"),
).href;
const REPLACED = new Set([
  "@/lib/bookkeeping/entry-lines",
  "@/lib/reports/trial-balance",
  "@/lib/reports/income-statement",
  "@/lib/reports/ink2/ink2-engine",
  "@/lib/reports/ink2/prior-year-deficit",
  "./tax-provision/tax-adjustment-service",
  "./reserves/overavskrivningar-calculator",
  "./tax-provision/deferred-tax-service",
  "./development-fund",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      REPLACED.has(specifier) &&
      context.parentURL?.includes("/lib/bokslut/")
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

export async function figures(
  surplus: number,
  period: any,
  inputs: any,
  adjustments: any,
) {
  const { buildEfDeclarationFigures } = await import(
    "@/lib/bokslut/enskild-firma/ef-declaration-preview"
  );
  return settled(
    buildEfDeclarationFigures(surplus, period, inputs, adjustments),
  );
}

export async function voluntary(
  fonder: any[],
  year: number,
  voluntaryAmount: number,
) {
  const { proposeEfPfondAteforing } = await import(
    "@/lib/bokslut/enskild-firma/periodiseringsfond-ef"
  );
  return settled(
    proposeEfPfondAteforing({
      existingFonder: fonder,
      closingYear: year,
      voluntaryAmount,
    }),
  );
}

/** The state after the commit's choices: which fonder return, at which rate, and the amount set aside. */
export async function dispositions(state: any, options: any, pending: number) {
  const builder = await import("@/lib/bokslut/dispositions-proposal-builder");
  const ateforing = builder.ateforingDispositions(state, options);
  const carried = {
    pendingResultEffect: pending,
    schablonintaktAmount: ateforing.schablonintaktAmount,
    uppraekningAmount: ateforing.uppraekning.amount,
  };
  return settled({
    ateforing,
    uppraekning: builder.fondUppraekning(state),
    already: builder.alreadyProvisionedAvsattning(state),
    avsattning: builder.avsattningDisposition(state, {
      ...carried,
      desiredAmount: options.desiredAmount,
    }),
    tax: builder.bolagsskattDisposition(state, carried),
  });
}

function database(books: any): any {
  const rows: Record<string, any[]> = {
    fiscal_periods: books.fiscal_periods,
    company_settings: [{ entity_type: books.entity_type }],
    companies: [{ id: "co", entity_type: books.entity_type }],
  };
  return {
    from(table: string) {
      let found = rows[table]!;
      const chain: any = {
        select: () => chain,
        eq: (column: string, value: any) => {
          if (column === "id") found = found.filter((row) => row.id === value);
          return chain;
        },
        single: async () => ({ data: found[0] ?? null, error: null }),
        maybeSingle: async () => ({ data: found[0] ?? null, error: null }),
        then: (done: any) => done({ data: found, error: null }),
      };
      return chain;
    },
  };
}

export async function proposal(books: any) {
  (globalThis as any).__closingDispositions = books;
  const builder = await import("@/lib/bokslut/dispositions-proposal-builder");
  const client = database(books);
  const period = books.fiscal_periods.at(-1).id;
  const built = await builder.buildDispositionsProposal(client, "co", period);
  const corporate = built.taxBasis !== undefined;
  return settled({
    built,
    on_ledger: corporate
      ? await builder.bolagsskattOnLedger(client, "co", period)
      : null,
    correction: await builder.bookedTaxCorrection(client, "co", period),
  });
}
