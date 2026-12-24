/**
 * generateAvgifterBasis reads its roster through fetchAllRows. The oracle answers that read with the case's rows, so the
 * recorded result is the report Accounted computes over them.
 * Python: api.salary.avgifter_basis.build_avgifter_basis.
 */
import type { SupabaseClient } from "@supabase/supabase-js";
import { generateAvgifterBasis } from "@/lib/salary/avgifter-basis";

export function avgifterBasis(rows: unknown[], year: number) {
  const query: Record<string, unknown> = {};
  for (const method of ["from", "select", "eq", "order"])
    query[method] = () => query;
  query.range = async (from: number, to: number) => ({
    data: rows.slice(from, to + 1),
    error: null,
  });
  return generateAvgifterBasis(query as unknown as SupabaseClient, "c", year);
}
