/**
 * Oracle for tax.api.02 (record_tax_ne.py): lib/reports/ne-bilaga. `declaration` runs generateNEDeclaration over planted
 * books (the trial balance comes from tax_ink2_stand_ins.ts through a module.registerHooks resolve hook) and
 * generateNESRUSubmission over its answer, the clock's stamps replaced by X. The tax adjustments are Accounted's own
 * (loadBookedTaxAdjustments over the case's saved rows), returned with the answer so the Python side can be given them.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

type Row = Record<string, any>;

const STAND_INS = pathToFileURL(
  resolve(__dirname, "tax_ink2_stand_ins.ts"),
).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      specifier === "@/lib/reports/trial-balance" &&
      context.parentURL?.includes("/lib/reports/")
    ) {
      return { url: STAND_INS, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

function database(input: Row) {
  const tables: Row = {
    fiscal_periods: [input.period],
    company_settings: [input.settings],
    fiscal_period_tax_adjustments: input.saved_adjustments,
  };
  return {
    from(table: string) {
      const rows = tables[table];
      if (!rows) throw new Error(`unexpected table ${table}`);
      const answer = Promise.resolve({ data: rows, error: null });
      const chain: Row = Object.assign(answer, {
        select: () => chain,
        eq: () => chain,
        single: async () => ({ data: rows[0], error: null }),
      });
      return chain;
    },
  };
}

export async function declaration(input: Row): Promise<unknown> {
  (globalThis as Row).__ink2Oracle = {
    books: { now: { pre_closing: input.rows, closed: [] } },
  };
  const { generateNEDeclaration } = await import(
    "@/lib/reports/ne-bilaga/ne-engine"
  );
  const { generateNESRUSubmission, getZipFilename } = await import(
    "@/lib/reports/ne-bilaga/sru-generator"
  );
  const { loadBookedTaxAdjustments } = await import(
    "@/lib/reports/tax-adjustments"
  );
  const db = database(input) as never;
  const answer = await generateNEDeclaration(db, "company", "now");
  const submission = generateNESRUSubmission({ ...answer, sruBlockers: [] });
  const stamped = (text: string) =>
    text.replace(/^(#SKAPAD|#IDENTITET \d{12}) \d{8} \d{6}\r$/gm, "$1 X\r");
  return {
    adjustments: await loadBookedTaxAdjustments(
      db,
      "company",
      "now",
      "enskild_firma",
      input.rows,
    ),
    declaration: answer,
    info: stamped(submission.infoSru),
    blanketter: stamped(submission.blanketterSru),
    zip: getZipFilename(answer),
  };
}

/** The ranges, labels and field codes of the form. */
export async function tables(): Promise<unknown> {
  const engine = await import("@/lib/reports/ne-bilaga/ne-engine");
  const types = await import("@/lib/reports/ne-bilaga/types");
  const sru = await import("@/lib/reports/ne-bilaga/sru-generator");
  return {
    ranges: engine.NE_ACCOUNT_RANGES.map((r) => [
      r.start,
      r.end,
      r.income,
      r.cost,
    ]),
    balance_ranges: engine.NE_BALANCE_RANGES.map((r) => [
      r.start,
      r.end,
      r.ruta,
    ]),
    assets: types.NE_ASSET_RUTOR,
    liabilities: types.NE_LIABILITY_RUTOR,
    balans_labels: types.NE_BALANS_LABELS,
    sida2_labels: types.NE_SIDA2_LABELS,
    balans_codes: sru.NE_BALANS_FIELD_CODES,
    codes: sru.NE_SRU_FIELD_CODES,
    sida2_codes: [
      sru.R12_FIELD_CODE,
      sru.R13_FIELD_CODE,
      sru.R14_FIELD_CODE,
    ],
  };
}

/** The Latin-1 bytes of a text. */
export async function encoded(text: string): Promise<number[]> {
  const { encodeISO88591 } = await import("@/lib/reports/sru-encoding");
  return Array.from(encodeISO88591(text));
}
