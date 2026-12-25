/**
 * Oracle for tax.api.01 part 2 (record_tax_ink2.py): lib/reports/ink2. `declaration` runs generateINK2Declaration over
 * planted books (the trial balance, the tax adjustments, the building tax plan and the previous year come from
 * tax_ink2_stand_ins.ts through a module.registerHooks resolve hook) and generateSRUSubmission over its answer, the
 * clock's stamps replaced by X.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

type Row = Record<string, any>;

const STAND_INS = pathToFileURL(
  resolve(__dirname, "tax_ink2_stand_ins.ts"),
).href;
const REPLACED = new Set([
  "@/lib/reports/trial-balance",
  "@/lib/bokslut/tax-provision/tax-adjustment-service",
  "@/lib/core/bookkeeping/period-service",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      REPLACED.has(specifier) &&
      context.parentURL?.includes("/lib/reports/ink2/")
    ) {
      return { url: STAND_INS, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

/** The rows a table answers: `.single()` picks the one whose id was asked for. */
function database(input: Row) {
  return {
    from(table: string) {
      let id: string | null = null;
      const rows = (): Row[] => {
        if (table === "fiscal_periods")
          return Object.values(input.books as Row)
            .map((book: Row) => book.period)
            .concat(input.other_years);
        if (table === "company_settings") return [input.settings];
        if (table === "chart_of_accounts")
          return Object.entries(input.sru_codes).map(
            ([account_number, sru_code]) => ({ account_number, sru_code }),
          );
        throw new Error(`unexpected table ${table}`);
      };
      const answer = Promise.resolve({ data: rows(), error: null });
      const chain: Row = Object.assign(answer, {
        select: () => chain,
        order: () => chain,
        eq: (column: string, value: string) => {
          if (column === "id") id = value;
          return chain;
        },
        range: async () => ({ data: rows(), error: null }),
        single: async () => ({
          data: rows().find((row) => id === null || row.id === id) ?? null,
          error: null,
        }),
      });
      return chain;
    },
  };
}

export async function declaration(input: Row): Promise<unknown> {
  (globalThis as Row).__ink2Oracle = { books: input.books };
  const { generateINK2Declaration } = await import(
    "@/lib/reports/ink2/ink2-engine"
  );
  const { generateSRUSubmission, getZipFilename } = await import(
    "@/lib/reports/ink2/sru-generator"
  );
  const answer = await generateINK2Declaration(
    database(input) as never,
    "company",
    input.period_id,
  );
  const submission = generateSRUSubmission({ ...answer, sruBlockers: [] });
  const stamped = (text: string) =>
    text.replace(/^(#SKAPAD|#IDENTITET \d{12}) \d{8} \d{6}\r$/gm, "$1 X\r");
  return {
    declaration: answer,
    info: stamped(submission.infoSru),
    blanketter: stamped(submission.blanketterSru),
    zip: getZipFilename(answer),
  };
}

/** The tables of the form. */
export async function tables(): Promise<unknown> {
  const { INK2R_ACCOUNT_MAPPINGS } = await import(
    "@/lib/reports/ink2/account-mappings"
  );
  const types = await import("@/lib/reports/ink2/types");
  const { SIGN_RECLASSIFICATION_RULES } = await import(
    "@/lib/reports/sign-reclassification"
  );
  const { getSchablonintaktRate } = await import(
    "@/lib/bokslut/reserves/periodiseringsfond-service"
  );
  const rates: Record<string, number | null> = {};
  for (let year = 2015; year <= 2035; year++) {
    try {
      rates[year] = getSchablonintaktRate(year);
    } catch {
      rates[year] = null;
    }
  }
  return {
    mappings: INK2R_ACCOUNT_MAPPINGS.map((m) => [
      m.sruCode,
      m.description,
      m.section,
      m.normalBalance,
      m.accountRanges.map((r) => [r.start, r.end, r.exclude ?? []]),
    ]),
    assets: types.INK2R_ASSET_CODES,
    equity_liabilities: types.INK2R_EQUITY_LIABILITY_CODES,
    income: types.INK2R_INCOME_CODES,
    twins: types.INK2R_SIGN_TWINS,
    labels: types.INK2R_RUTA_LABELS,
    rules: SIGN_RECLASSIFICATION_RULES.map((r) => [
      r.id,
      r.balance,
      r.ranges.map((range) => [range.start, range.end]),
      r.mode,
      r.warning,
    ]),
    rates,
  };
}

/** The display rows of a form whose fields hold these amounts. */
export async function displayRows(ink2: Row, ink2s: Row): Promise<unknown> {
  const types = await import("@/lib/reports/ink2/types");
  return [
    types.ink2sBuildingRows(ink2s as never),
    types.ink2sSchablonintaktRows(ink2s as never),
    types.ink2sSplitAdjustmentRows(ink2s as never),
    types.ink2PensionTaxRows(ink2 as never),
  ];
}

/** The SRU stamps and the blankett type of an instant. */
export async function sruStamps(
  instant: string,
  amount: number,
): Promise<unknown> {
  const format = await import("@/lib/reports/sru/format");
  const { sruBlankettType } = await import("@/lib/reports/sru/envelope");
  const at = new Date(instant);
  return [
    format.sruDate(at),
    format.sruTime(at),
    format.sruAmount(amount),
    sruBlankettType("INK2R", instant.slice(0, 10)),
  ];
}
