/**
 * The SWR read of a transaction's underlag that Accounted's QuickReviewDialog and TransactionDrawer shared
 * (`useSWR('/api/transactions/<id>/underlag', fetchUnderlag)`), and the page's `mutate(key)` that told both to
 * re-read it after an attach or a detach (banking.web.02).
 *
 * Fortknox: a TanStack query keyed by the same path minus `/api`, with SWR's defaults spelled out (revalidate on
 * focus and on every mount, one cache entry per key shared by every reader); `mutate(key)` is invalidateQueries.
 */
import {
  type QueryClient,
  type UseQueryResult,
  useQuery,
} from "@tanstack/react-query";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { TransactionUnderlag } from "@/lib/transactions/underlag-read";

export function underlagPath(transactionId: string): string {
  return `/transactions/${transactionId}/underlag`;
}

export async function fetchUnderlag(url: string): Promise<TransactionUnderlag> {
  const res = await apiFetch(url);
  if (!res.ok) throw new Error(`${url} ${res.status}`);
  return ((await res.json()) as { data: TransactionUnderlag }).data;
}

/** `useSWR(key, fetchUnderlag)`; a null id is SWR's null key (no request). */
export function useTransactionUnderlag(
  transactionId: string | null | undefined,
): UseQueryResult<TransactionUnderlag> {
  const path = transactionId ? underlagPath(transactionId) : null;
  return useQuery({
    queryKey: [path],
    queryFn: () => fetchUnderlag(path as string),
    enabled: path !== null,
    refetchOnWindowFocus: true,
    staleTime: 0,
  });
}

/** The page's `globalMutate('/api/transactions/<id>/underlag')`. */
export function revalidateUnderlagQuery(
  queryClient: QueryClient,
  transactionId: string,
): Promise<unknown> {
  return queryClient.invalidateQueries({
    queryKey: [underlagPath(transactionId)],
  });
}
