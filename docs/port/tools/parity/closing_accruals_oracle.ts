/**
 * Oracle for the two accrual detectors of closing.api.01 (part 1): assessVacationLiability
 * (src/lib/bokslut/accruals/accrual-detector.ts) and detectPeriodisering (auto-detect.ts).
 *
 * Their reads are given by the case: the two reports through closing_accruals_reports_stand_in.ts (a
 * module.registerHooks resolve hook, installed before accrual-detector.ts loads), the invoice tables through a query
 * builder that answers one table's rows. Recorded by docs/port/tools/parity/record_closing_api01.py.
 */

import { registerHooks } from "node:module";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { detectPeriodisering } from "@/lib/bokslut/accruals/auto-detect";
import { PERIODISERING_TEMPLATES } from "@/lib/bokslut/accruals/templates";

const state: { report: unknown; trialBalance: unknown } = {
  report: null,
  trialBalance: null,
};
(globalThis as Record<string, unknown>).__closingAccruals = state;

const STAND_IN = pathToFileURL(
  resolve(__dirname, "closing_accruals_reports_stand_in.ts"),
).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      /\/reports\/(vacation-liability|trial-balance)$/.test(specifier) &&
      /\/accruals\/accrual-detector\.ts$/.test(context.parentURL ?? "")
    ) {
      return { url: STAND_IN, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

// Loaded on first use, after the hook is in place (tsx compiles this file as CommonJS: no top-level await).
let detector: Promise<
  typeof import("@/lib/bokslut/accruals/accrual-detector")
> | null = null;

export async function vacation(
  report: unknown,
  trialBalance: unknown,
  closingDate: string,
  employeeDetail: boolean,
): Promise<unknown> {
  detector ??= import("@/lib/bokslut/accruals/accrual-detector");
  state.report = report;
  state.trialBalance = trialBalance;
  return (await detector).assessVacationLiability(
    {} as never,
    "company",
    "period",
    { closingDate, employeeDetail },
  );
}

/** A query builder whose every filter returns itself and whose end is the table's rows. */
function query(rows: unknown[], single: boolean): unknown {
  const answer = { data: single ? (rows[0] ?? null) : rows, error: null };
  const builder: unknown = new Proxy(
    {},
    {
      get: (_, method) => {
        if (method === "then")
          return (done: (value: unknown) => unknown) => done(answer);
        if (method === "range")
          return (from: number) =>
            Promise.resolve({ data: from === 0 ? rows : [], error: null });
        return () => builder;
      },
    },
  );
  return builder;
}

export async function periodisering(
  invoices: unknown[],
  supplierInvoices: unknown[],
  period: { period_start: string; period_end: string },
  framework: string | null,
  entityType: string | null,
): Promise<unknown> {
  const tables: Record<string, unknown> = {
    fiscal_periods: query([{ id: "period", ...period }], true),
    accrual_schedules: query([], false),
    invoices: query(invoices, false),
    supplier_invoices: query(supplierInvoices, false),
    companies: query([{ accounting_framework: framework }], true),
  };
  return detectPeriodisering(
    { from: (table: string) => tables[table] } as never,
    "company",
    "period",
    { entityType: entityType as never },
  );
}

/** The template catalogue, src/lib/bokslut/accruals/templates.ts. */
export function templates(): unknown {
  return PERIODISERING_TEMPLATES;
}
