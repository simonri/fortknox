"use client";

import { useQuery } from "@tanstack/react-query";
import { seriesFilterLetters } from "@/lib/bookkeeping/series-filter-letters";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { REFERENCE_QUERY_OPTIONS } from "@/lib/reference-data/hooks";

/**
 * Accounted's readSeriesInUse (src/lib/bookkeeping/series-filter-letters.ts): every series the company has numbered
 * vouchers in. Fortknox reads GET /bookkeeping/voucher-sequences (the active company's voucher_sequences rows) where
 * Accounted read the table with the browser Supabase client; a failed read throws, as the Supabase error did.
 */
async function readSeriesInUse(): Promise<Array<string | null>> {
  const res = await apiFetch("/bookkeeping/voucher-sequences");
  if (!res.ok) throw new Error(`voucher-sequences ${res.status}`);
  const { data } = (await res.json()) as {
    data?: Array<{ voucher_series: string | null }>;
  };
  return (data ?? []).map((row) => row.voucher_series);
}

/**
 * The series letters the verifikat list's filter offers: the ones the
 * company has numbered vouchers in (crm#1680), cached per company like the
 * other reference data.
 *
 * Fortknox: TanStack Query with REFERENCE_QUERY_OPTIONS for useSWR with REFERENCE_SWR_OPTIONS.
 */
export function useSeriesFilterLetters(
  companyId: string | null | undefined,
  active: string,
): string[] {
  const { data, error } = useQuery({
    queryKey: ["voucher-series-in-use", companyId ?? null],
    queryFn: readSeriesInUse,
    enabled: !!companyId,
    ...REFERENCE_QUERY_OPTIONS,
  });
  return seriesFilterLetters(
    error ? null : (data ?? []),
    active === "all" ? null : active,
  );
}
