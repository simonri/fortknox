import { useQuery } from "@tanstack/react-query";
import { useCallback } from "react";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { AgiSubmissionState } from "@/lib/salary/agi-submission-state";

async function fetchAgiSubmission(
  path: string,
): Promise<AgiSubmissionState | null> {
  const res = await apiFetch(path);
  if (!res.ok) throw new Error(`${path} ${res.status}`);
  return (
    ((await res.json()) as { data?: AgiSubmissionState | null } | null)?.data ??
    null
  );
}

/**
 * Fetches the Skatteverket extension's per-period AGI submission record
 * (`agi_submission_{period}`, period = YYYYMM) so the run page, progress
 * rail, and salary hero can render the real filing state machine
 * (underlag submitted / awaiting BankID signature / signed).
 *
 * Returns `submission: null` when the extension is disabled (503, e.g.
 * self-hosted), the user isn't connected, or nothing has been submitted
 * yet: callers fall back to the run row's own agi_* timestamps. Pass a
 * null period to skip fetching entirely (e.g. a run that isn't booked).
 *
 * Refetches when the tab regains focus (SWR's revalidateOnFocus): the user
 * typically signs in Skatteverket's Mina Sidor in another tab (or on their
 * phone) and comes back here expecting the state to have caught up. The key
 * carries the company so a switch never shows another company's record.
 *
 * Fortknox: useSWR([path, companyId], fetcher) is a TanStack query keyed the same way, with SWR's revalidate on
 * focus and on mount (staleTime 0) spelled out over the app's QueryClient defaults; the path is the API's (Accounted's
 * minus `/api`), fetched with the bearer token through apiFetch.
 */
export function useAgiSubmission(period: string | null): {
  submission: AgiSubmissionState | null;
  refresh: () => void;
} {
  const companyId = useCompanyOptional()?.company?.id ?? null;
  const path = period
    ? `/extensions/ext/skatteverket/agi/status?period=${period}`
    : null;
  const { data, refetch } = useQuery({
    queryKey: [path, companyId] as const,
    queryFn: () => fetchAgiSubmission(path as string),
    enabled: path !== null,
    refetchOnWindowFocus: true,
    staleTime: 0,
    // A 503 (extension off) is an answer, not a blip: no retry loop.
    retry: false,
  });
  const refresh = useCallback(() => {
    if (path) void refetch();
  }, [path, refetch]);

  return { submission: data ?? null, refresh };
}
