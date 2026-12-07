"use client";

import { useQuery } from "@tanstack/react-query";
import { useCallback } from "react";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { PayingAccountSummary } from "@/lib/payments/paying-account-label";

/**
 * Accounted's src/lib/hooks/use-payment-file-account.ts (web_shell.web.06), copied ahead by tenancy.delta.06 for
 * SalarySettingsContent (row in docs/port/manifest/stubs/tenancy.csv). TanStack Query in place of SWR, keyed the same
 * way (path, company, run status), over GET /salary/payment-account; until salary serves the route the read fails
 * and the account stays undefined, which the callers show as still loading.
 */

/** lib/salary/payment/payment-account.ts PaymentFileAccountView: the fields the callers read. */
export interface PaymentFileAccountView {
  account: PayingAccountSummary;
  /**
   * booked: the account a booked run's salary verifikat credits, fixed by the
   * verifikat; primary: the company's primary bank account, changed under
   * Inställningar → Bokföring.
   */
  basis: "booked" | "primary";
  /** What a pain.001 cannot be made without on the account, or null when it can pay. */
  missing: "iban" | "bic" | null;
  /** The bank whose upload instructions open first (instruction-bank.ts). */
  instruction_bank: string | null;
  /** The account's bank is Swedbank (a savings bank included): its files need Swedbank's SignerID and Corporate Pay id. */
  swedbank: boolean;
  /** The account's bank is Nordea: its files need Nordea's Signer ID. */
  nordea: boolean;
}

/**
 * The account a salary payment file pays from: for a run, the one its booked
 * verifikat credits, else the company's primary bank account.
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
    queryKey: [url, companyId, runStatus],
    queryFn: async () => {
      const res = await apiFetch(url);
      if (!res.ok) throw new Error(`${url} ${res.status}`);
      return ((await res.json()) as { data: PaymentFileAccountView }).data;
    },
    enabled,
    retry: false,
  });
  const refresh = useCallback(() => {
    void refetch();
  }, [refetch]);
  return { account: data, refresh };
}
