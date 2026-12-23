"use client";

import { useQuery } from "@tanstack/react-query";
import {
  readSeriesInUse,
  seriesFilterLetters,
} from "@/lib/bookkeeping/series-filter-letters";
import { REFERENCE_QUERY_OPTIONS } from "@/lib/reference-data/hooks";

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
