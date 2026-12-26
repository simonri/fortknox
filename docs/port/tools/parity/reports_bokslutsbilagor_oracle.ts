/**
 * Oracle for the bokslutsbilagor (reports.api.03, record_reports_bokslutsbilagor.py). `report` runs generateBokslutsbilagor over a
 * planted year: the reconciliation, the sign-offs and the checklist come from reports_bokslutsbilagor_stand_ins.ts through a
 * module.registerHooks resolve hook, and the clock's stamp is replaced by the case's. `renderPdf` is BokslutsbilagorPDF as base64,
 * whose text the recorder extracts with pypdfium2.
 */

import { createRequire, registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import type * as ReactPdf from "@react-pdf/renderer";

type Row = Record<string, any>;

const STAND_INS = pathToFileURL(
  resolve(__dirname, "reports_bokslutsbilagor_stand_ins.ts"),
).href;
const REPLACED = new Set([
  "@/lib/composition/closing-reconciliation",
  "@/lib/composition/reconciliation-signoffs",
  "@/lib/bokslut/checklist",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      REPLACED.has(specifier) &&
      context.parentURL?.includes("/lib/reports/bokslutsbilagor")
    ) {
      return { url: STAND_INS, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const database = (year: Row) => ({
  from(table: string) {
    const answer = {
      fiscal_periods: { data: year.period, error: null },
      companies: { data: year.company, error: null },
      account_reconciliations: year.on_day
        ? { data: year.on_day, error: null }
        : { data: null, error: { message: "on_day down" } },
    }[table];
    const chain: Row = Object.assign(Promise.resolve(answer), {
      select: () => chain,
      eq: () => chain,
      is: () => chain,
      maybeSingle: async () => answer,
    });
    return chain;
  },
});

export async function report(year: Row): Promise<unknown> {
  const { SPECIFICATION_PROVIDERS } = await import(
    "@/lib/reconciliation/manual-reconciliation"
  );
  (globalThis as Row).__bilagorOracle = {
    ...year,
    providers: SPECIFICATION_PROVIDERS,
  };
  const { generateBokslutsbilagor } = await import(
    "@/lib/reports/bokslutsbilagor"
  );
  const made = await generateBokslutsbilagor(
    database(year) as any,
    "company-1",
    "period-1",
    {
      userId: "user-1",
      appVersion: year.app_version,
      resolveUserLabels: async (ids) => {
        if (year.labels === null) throw new Error("labels down");
        return new Map(
          ids
            .filter((id) => id in year.labels)
            .map((id) => [id, year.labels[id]]),
        );
      },
    },
  );
  return made && { ...made, generated_at: year.generated_at };
}

export async function renderPdf(value: Row): Promise<string> {
  const { renderToBuffer }: typeof ReactPdf = createRequire(
    resolve(process.cwd(), "package.json"),
  )("@react-pdf/renderer");
  const { BokslutsbilagorPDF } = await import(
    "@/lib/reports/bokslutsbilagor-pdf-template"
  );
  const pdf = await renderToBuffer(
    BokslutsbilagorPDF({ report: value as any }),
  );
  return pdf.toString("base64");
}
