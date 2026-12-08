"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback } from "react";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { PaymentFileAccountView } from "@/lib/salary/payment/payment-account";

async function fetchPaymentFileAccount(
  url: string,
): Promise<PaymentFileAccountView> {
  const res = await apiFetch(url);
  if (!res.ok) throw new Error(`${url} ${res.status}`);
  return ((await res.json()) as { data: PaymentFileAccountView }).data;
}

/**
 * The bank account the payment files pay from (GET /api/salary/payment-account,
 * the resolution the files run): for a salary run, the account its file pays
 * from (a booked run's verifikat account, else the primary); without one, the
 * primary bank account, which the supplier and tax files pay from.
 *
 * `account` is undefined while unknown (loading, or a failed read): callers
 * then show no warning, as the download itself says what is missing. Pass
 * enabled false to skip the read. The key carries the company so a switch
 * never shows another company's account, and the run's status, since booking
 * fixes the run's account to its verifikat's.
 *
 * Fortknox: SWR becomes TanStack Query under the same key ([url, companyId, runStatus]); shouldRetryOnError false
 * is retry false, and mutate is refetch. SWR's defaults are spelled out over the app's QueryClient ones: staleTime 0
 * and refetchOnWindowFocus true re-read the account on every mount and window focus. A null SWR key is
 * enabled false, and like it neither answers (no cached account from a reader that may read it) nor refreshes. The route is salary's GET /salary/payment-account (salary.api.12,
 * stubs/web_shell.csv): until it lands the read fails and `account` stays undefined.
 */
export function usePaymentFileAccount(
  salaryRunId: string | null,
  {
    enabled = true,
    runStatus = null,
  }: { enabled?: boolean; runStatus?: string | null } = {},
): { account: PaymentFileAccountView | undefined; refresh: () => void } {
  const companyId = useCompanyOptional()?.company?.id ?? null;
  const url = salaryRunId
    ? `/salary/payment-account?run_id=${encodeURIComponent(salaryRunId)}`
    : "/salary/payment-account";
  const { data, refetch } = useQuery({
    queryKey: [url, companyId, runStatus] as const,
    queryFn: () => fetchPaymentFileAccount(url),
    enabled,
    retry: false,
    staleTime: 0,
    refetchOnWindowFocus: true,
  });
  const refresh = useCallback(() => {
    if (enabled) void refetch();
  }, [enabled, refetch]);
  return { account: enabled ? data : undefined, refresh };
}
