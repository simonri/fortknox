/**
 * Oracle for closing.api.04 (part 3): the year's skattemässiga avskrivning, its view, preview and saved election over a
 * register, and the bokslut checklist. Recorded by docs/port/tools/parity/record_closing_api04_tax.py.
 */

import {
  computeTaxDepreciation,
  fiscalPeriodMonths,
} from "@/lib/bokslut/assets/tax-depreciation";
import {
  loadTaxDepreciationView,
  previewTaxDepreciationElection,
  saveTaxDepreciationElection,
} from "@/lib/bokslut/assets/tax-depreciation-service";
import {
  assembleChecklist,
  BOKSLUT_CHECKLIST,
  computeAutoStates,
} from "@/lib/bokslut/checklist";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Tables = Record<string, any[]>;

/** The rows of a table through the filters the reads use; every row is the company's. An update writes to them. */
function query(rows: any[], patch?: any): any {
  const where = (keep: (row: any) => boolean) =>
    query(rows.filter(keep), patch);
  const one = () => {
    if (patch && rows[0]) Object.assign(rows[0], structuredClone(patch));
    return { data: rows[0] ?? null, error: null };
  };
  return {
    select: () => query(rows, patch),
    // Awaited as it stands, or read on through range.
    order: () =>
      Object.assign(
        Promise.resolve({ data: rows, error: null }),
        query(rows, patch),
      ),
    range: async (from: number, to: number) => ({
      data: rows.slice(from, to + 1),
      error: null,
    }),
    update: (values: any) => query(rows, values),
    eq: (column: string, value: unknown) =>
      column === "company_id"
        ? query(rows, patch)
        : where((row) => row[column] === value),
    is: (column: string, value: unknown) =>
      where((row) => row[column] === value),
    lte: (column: string, value: any) => where((row) => row[column] <= value),
    single: async () => one(),
    maybeSingle: async () => one(),
  };
}

const client = (recorded: Tables): any => {
  const tables = structuredClone(recorded);
  return { from: (table: string) => query(tables[table]!) };
};

export const compute = (input: any) => computeTaxDepreciation(input);
export const months = (start: string, end: string) =>
  fiscalPeriodMonths(start, end);
export const view = (tables: Tables, periodId: string) =>
  loadTaxDepreciationView(client(tables), "co", periodId);
export const preview = (tables: Tables, periodId: string, input: any) =>
  previewTaxDepreciationElection(client(tables), "co", periodId, input);

export const save = async (tables: Tables, periodId: string, input: any) => {
  const saved = await saveTaxDepreciationElection(
    client(tables),
    "co",
    "user-1",
    periodId,
    input,
  );
  const { saved_at: _, ...calculation } = saved.snapshot!.calculation!;
  return { ...saved, snapshot: { ...saved.snapshot, calculation } };
};

export const catalogue = () => BOKSLUT_CHECKLIST;
export const checklist = (
  accounts: any,
  readiness: any,
  periodEnd: string,
  framework: any,
  rows: any,
) => {
  const states = computeAutoStates(accounts, readiness, periodEnd, framework);
  const period = {
    id: "fp",
    name: "2026",
    period_start: "2026-01-01",
    period_end: periodEnd,
  };
  const { items, summary } = assembleChecklist(period, states, rows);
  const shown = items.map(
    ({
      key,
      auto_state,
      stored_state,
      effective_state,
      note,
      done_by,
      done_at,
    }) => ({
      key,
      auto_state,
      stored_state,
      effective_state,
      note,
      done_by,
      done_at,
    }),
  );
  return { states: Object.fromEntries(states), items: shown, summary };
};
