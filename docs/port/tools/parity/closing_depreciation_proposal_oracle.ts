/**
 * Oracle for closing.api.04 (part 2): the year's proposed planenlig avskrivning over a register (proposeAnnualPostings).
 * Recorded by docs/port/tools/parity/record_closing_api04_proposal.py.
 */
import { proposeAnnualPostings } from "@/lib/bokslut/assets/depreciation-engine";

/* eslint-disable @typescript-eslint/no-explicit-any */
type Tables = Record<string, any[]>;

/** The rows of a table through the filters the reads use; every row is the company's and a read ends in range or single. */
function query(rows: any[]): any {
  const where = (keep: (row: any) => boolean) => query(rows.filter(keep));
  return {
    select: () => query(rows),
    order: () => query(rows),
    range: async (from: number, to: number) => ({
      data: rows.slice(from, to + 1),
      error: null,
    }),
    eq: (column: string, value: unknown) =>
      column === "company_id"
        ? query(rows)
        : where((row) => row[column] === value),
    neq: (column: string, value: unknown) =>
      where((row) => row[column] !== value),
    in: (column: string, values: unknown[]) =>
      where((row) => values.includes(row[column])),
    not: (column: string) => where((row) => row[column] !== null),
    single: async () => ({ data: rows[0] ?? null, error: null }),
  };
}

export const proposal = async (tables: Tables, periodId: string) => {
  const supabase = { from: (table: string) => query(tables[table]!) };
  const { items, totalAmount } = await proposeAnnualPostings(
    supabase as any,
    "co",
    periodId,
  );
  return {
    items: items.map(({ asset, ...item }) => ({ assetId: asset.id, ...item })),
    totalAmount,
  };
};
